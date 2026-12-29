use crate::dialect::Dialect;
use crate::ir::{Directive, File, Instance, Param, Stmt, Subckt, SubcktSyntax};
use std::borrow::Cow;
use std::sync::Arc;

pub fn parse_str(input: &str, dialect: Arc<dyn Dialect>) -> File<'_> {
    parse_str_impl(input, dialect, false).0
}

/// Like `parse_str`, but also returns the physical 0-based line span
/// (`start..=end`) of every statement, in emission order: a `.subckt`
/// contributes its header span, then its body statements' spans, then the
/// `.ends` line's span. Continuation lines fold into their parent's span.
/// Used by the formatter's `fmt: off/on/skip` rewrite pass.
pub fn parse_str_spanned<'a>(
    input: &'a str,
    dialect: Arc<dyn Dialect>,
) -> (File<'a>, Vec<(usize, usize)>) {
    parse_str_impl(input, dialect, true)
}

fn parse_str_impl<'a>(
    input: &'a str,
    dialect: Arc<dyn Dialect>,
    record_spans: bool,
) -> (File<'a>, Vec<(usize, usize)>) {
    let secs = crate::segments::segments(input, dialect.kind());
    if secs.len() == 1 && secs[0].header.is_none() {
        return parse_single_section(input, dialect.as_ref(), 0, record_spans);
    }

    let mut stmts: Vec<Stmt> = Vec::new();
    let mut spans: Vec<(usize, usize)> = Vec::new();
    for sec in &secs {
        if let Some(header) = sec.header {
            let header_dialect = crate::dialect::get_dialect(sec.dialect);
            stmts.push(parse_logical_line(header, header_dialect.as_ref()));
            if record_spans {
                let line = sec.line_offset.saturating_sub(1);
                spans.push((line, line));
            }
        }
        if sec.body.is_empty() {
            continue;
        }
        let sec_dialect = crate::dialect::get_dialect(sec.dialect);
        let (mut file, mut sec_spans) = parse_single_section(
            sec.body,
            sec_dialect.as_ref(),
            sec.line_offset,
            record_spans,
        );
        stmts.append(&mut file.stmts);
        spans.append(&mut sec_spans);
    }
    (File::new(stmts), spans)
}

fn parse_single_section<'a>(
    input: &'a str,
    dialect: &dyn Dialect,
    line_offset: usize,
    record_spans: bool,
) -> (File<'a>, Vec<(usize, usize)>) {
    let logical = logical_line_spans(input, dialect);
    let mut stmts: Vec<Stmt> = Vec::with_capacity(logical.len());
    let mut spans: Vec<(usize, usize)> = Vec::new();
    let mut stack: Vec<Subckt> = Vec::new();

    for (start, end, line) in &logical {
        if record_spans {
            spans.push(if *start == usize::MAX {
                (*start, *end)
            } else {
                (*start + line_offset, *end + line_offset)
            });
        }
        // Statements borrow their token text from the input. A logical line
        // assembled from continuations is owned by the span table, so a
        // statement parsed from one must be deep-copied to outlive it —
        // cheap, since continuations are rare next to plain lines.
        let stmt = match line {
            Cow::Borrowed(s) => parse_logical_line(s, dialect),
            Cow::Owned(s) => parse_logical_line(s, dialect).into_owned(),
        };
        match stmt {
            Stmt::Subckt(s) => {
                stack.push(s);
                continue;
            }
            Stmt::Directive(d) if d.name.eq_ignore_ascii_case("ends") => {
                if let Some(mut sub) = stack.pop() {
                    // Simulators close a subckt on any `.ends`; carry a
                    // mismatching name so the formatter emits it verbatim
                    // and the linter can warn.
                    if let Some(ends_name) = d.args.first()
                        && !ends_name.is_empty()
                        && !ends_name.eq_ignore_ascii_case(&sub.name)
                    {
                        sub.ends_name = Some(ends_name.clone());
                    }
                    let stmt = Stmt::Subckt(sub);
                    if let Some(parent) = stack.last_mut() {
                        parent.body.push(stmt);
                    } else {
                        stmts.push(stmt);
                    }
                    continue;
                } else {
                    stmts.push(Stmt::Directive(d));
                    continue;
                }
            }
            stmt => {
                if let Some(top) = stack.last_mut() {
                    top.body.push(stmt);
                } else {
                    stmts.push(stmt);
                }
            }
        }
    }

    while let Some(sub) = stack.pop() {
        if let Some(parent) = stack.last_mut() {
            parent.body.push(Stmt::Subckt(sub));
        } else {
            stmts.push(Stmt::Subckt(sub));
        }
        if record_spans {
            // A subckt closed by EOF has no `.ends` line: push a sentinel
            // span so every emitted node still occupies exactly one span slot.
            spans.push((usize::MAX, usize::MAX));
        }
    }

    (File::new(stmts), spans)
}

/// Logical lines as `(start_line, end_line_inclusive, text)` spans, 0-based
/// physical line numbers. Continuation lines merge into the preceding
/// statement and extend its span: a leading `+` line attaches to its parent,
/// and a line ending in `\` joins the following physical line (Spectre's
/// continuation style). Inline comments are stripped per physical line
/// before joining, so a comment on the parent line cannot swallow continued
/// tokens; any comment is carried alongside the joined text.
///
/// Blank lines are transparent, but a comment severs attachment: commenting
/// out a statement must not silently re-attach its continuations to an
/// unrelated element above (data corruption). An unattached continuation is
/// kept verbatim — it is not a parse error and the linter flags it
/// (`orphan-continuation`).
///
/// Span text borrows from `input`; only a line that actually absorbs a
/// continuation or trailing backslash is copied (the rare case), so large
/// decks parse without a per-line `String` allocation.
pub fn logical_line_spans<'a>(
    input: &'a str,
    dialect: &dyn Dialect,
) -> Vec<(usize, usize, Cow<'a, str>)> {
    struct Entry<'a> {
        start: usize,
        end: usize,
        raw: &'a str,
        code: Cow<'a, str>,
        comment: Option<Cow<'a, str>>,
        changed: bool,
        is_comment: bool,
    }

    impl<'a> Entry<'a> {
        fn append_code(&mut self, piece: &str) {
            let mut joined = self.code.trim_end().to_string();
            let piece = piece.trim();
            if !piece.is_empty() {
                if !joined.is_empty() {
                    joined.push(' ');
                }
                joined.push_str(piece);
            }
            self.code = Cow::Owned(joined);
            self.changed = true;
        }
    }

    fn strip_trailing_backslash(code: &str) -> Option<&str> {
        let trimmed = code.trim_end();
        let without = trimmed.strip_suffix('\\')?;
        Some(without.trim_end())
    }

    let cont = dialect.continuation_char();
    let mut out: Vec<Entry<'a>> = Vec::new();
    let mut pending_backslash: Option<usize> = None;

    for (lineno, line) in physical_lines(input).enumerate() {
        let raw = line.trim_end_matches(LINE_ENDINGS);
        let trimmed = raw.trim_start();
        let comment_line = dialect.is_comment_line(trimmed);
        let (code_raw, comment): (&str, Option<Cow<'_, str>>) =
            if comment_line || trimmed.is_empty() {
                (raw, None)
            } else {
                match inline_comment_start(raw, dialect) {
                    Some(i) => (&raw[..i], Some(Cow::Borrowed(raw[i..].trim()))),
                    None => (raw, None),
                }
            };
        let code_trimmed = code_raw.trim();
        let comment_only = !comment_line && comment.is_some() && code_trimmed.is_empty();
        let is_comment = comment_line || comment_only;

        // The previous physical line ended with a backslash: append this
        // line's code (comment already stripped) to that logical line.
        if let Some(idx) = pending_backslash.take() {
            let entry = &mut out[idx];
            let piece = if is_comment {
                ""
            } else {
                code_trimmed
                    .strip_prefix(cont)
                    .map_or(code_trimmed, str::trim_start)
            };
            let (piece, continues) = match strip_trailing_backslash(piece) {
                Some(before) => (before, true),
                None => (piece, false),
            };
            entry.append_code(piece);
            entry.end = lineno;
            if entry.comment.is_none() {
                entry.comment = comment;
            }
            if continues {
                pending_backslash = Some(idx);
            }
            continue;
        }

        if is_comment {
            out.push(Entry {
                start: lineno,
                end: lineno,
                raw,
                code: Cow::Borrowed(""),
                comment: None,
                changed: false,
                is_comment: true,
            });
            continue;
        }

        if trimmed.starts_with(cont) {
            // Attachment uses the comment-stripped code of this line so a
            // `//` comment on a continuation line cannot hide its tokens.
            let rest = code_raw
                .trim_start()
                .strip_prefix(cont)
                .map_or("", str::trim_start);
            // Attach to the most recent non-blank, non-comment logical line;
            // a comment between parent and continuation breaks the chain so
            // the continuation lands as an orphan rather than merging with an
            // unrelated statement above.
            let mut target = None;
            for idx in (0..out.len()).rev() {
                let candidate = &out[idx];
                if candidate.is_comment {
                    break;
                }
                if candidate.code.trim().is_empty() && !candidate.changed {
                    continue;
                }
                target = Some(idx);
                break;
            }
            if let Some(idx) = target {
                let (piece, continues) = match strip_trailing_backslash(rest) {
                    Some(before) => (before, true),
                    None => (rest, false),
                };
                let entry = &mut out[idx];
                entry.append_code(piece);
                entry.end = lineno;
                if entry.comment.is_none() {
                    entry.comment = comment;
                }
                if continues {
                    pending_backslash = Some(idx);
                }
            } else {
                out.push(Entry {
                    start: lineno,
                    end: lineno,
                    raw,
                    code: Cow::Borrowed(code_raw),
                    comment,
                    changed: false,
                    is_comment: false,
                });
            }
            continue;
        }

        if let Some(before) = strip_trailing_backslash(code_raw) {
            out.push(Entry {
                start: lineno,
                end: lineno,
                raw,
                code: Cow::Borrowed(before),
                comment,
                changed: true,
                is_comment: false,
            });
            pending_backslash = Some(out.len() - 1);
            continue;
        }

        out.push(Entry {
            start: lineno,
            end: lineno,
            raw,
            code: Cow::Borrowed(code_raw),
            comment,
            changed: false,
            is_comment: false,
        });
    }

    out.into_iter()
        .map(|entry| {
            let text = if entry.changed {
                let mut joined = entry.code.trim_end().to_string();
                if let Some(comment) = entry.comment {
                    let comment = comment.trim();
                    if !comment.is_empty() {
                        if !joined.is_empty() {
                            joined.push(' ');
                        }
                        joined.push_str(comment);
                    }
                }
                Cow::Owned(joined)
            } else {
                Cow::Borrowed(entry.raw)
            };
            (entry.start, entry.end, text)
        })
        .collect()
}

const LINE_ENDINGS: [char; 10] = [
    '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
];

/// Physical source lines, including their original line endings. The boundaries
/// match Python's `str.splitlines(keepends=True)`.
pub fn physical_lines(mut input: &str) -> impl Iterator<Item = &str> {
    std::iter::from_fn(move || {
        if input.is_empty() {
            return None;
        }
        let end = match input.match_indices(LINE_ENDINGS).next() {
            Some((index, "\r")) if input.as_bytes().get(index + 1) == Some(&b'\n') => index + 2,
            Some((index, separator)) => index + separator.len(),
            None => input.len(),
        };
        let (line, rest) = input.split_at(end);
        input = rest;
        Some(line)
    })
}

fn strip_keyword_ci<'a>(s: &'a str, keyword: &str) -> Option<&'a str> {
    if s.len() < keyword.len()
        || !s.as_bytes()[..keyword.len()].eq_ignore_ascii_case(keyword.as_bytes())
    {
        return None;
    }
    let rest = &s[keyword.len()..];
    if rest.is_empty() || rest.chars().next().is_some_and(char::is_whitespace) {
        Some(rest.trim_start())
    } else {
        None
    }
}

/// Remainder after a `.subckt`, `subckt`, or `inline subckt` header keyword.
fn subckt_header_rest(line: &str) -> Option<&str> {
    let line = line.trim();
    if let Some(rest) = line.strip_prefix('.') {
        return strip_keyword_ci(rest, "subckt");
    }
    if let Some(after_inline) = strip_keyword_ci(line, "inline")
        && let Some(after_subckt) = strip_keyword_ci(after_inline, "subckt")
    {
        return Some(after_subckt);
    }
    strip_keyword_ci(line, "subckt")
}

/// Remainder after a `.ends` or bare `ends` keyword.
fn ends_rest(line: &str) -> Option<&str> {
    let line = line.trim();
    if let Some(rest) = line.strip_prefix('.') {
        return strip_keyword_ci(rest, "ends");
    }
    strip_keyword_ci(line, "ends")
}

/// Strip one enclosing pair of Spectre port-list parentheses:
/// `(A Y VDD VSS)` tokenizes as `(A`, `Y`, `VDD`, `VSS)`, and
/// `( A Y VDD VSS )` leaves bare `(`/`)` tokens.
fn clean_port_tokens<'a>(tokens: &[&'a str]) -> Vec<Cow<'a, str>> {
    let mut slices: Vec<&'a str> = tokens.to_vec();
    if let Some(first) = slices.iter().position(|tok| tok.starts_with('(')) {
        if let Some(stripped) = slices[first].strip_prefix('(') {
            slices[first] = stripped;
        }
        if let Some(last) = (first..slices.len()).find(|&i| slices[i].ends_with(')'))
            && let Some(stripped) = slices[last].strip_suffix(')')
        {
            slices[last] = stripped;
        }
        slices.retain(|tok| !tok.is_empty());
    }
    slices.into_iter().map(Cow::Borrowed).collect()
}

/// All `.subckt`/`subckt`/`inline subckt` definitions in the file as
/// `(name, 0-based start line)`.
pub fn subckt_definitions(input: &str, dialect: &dyn Dialect) -> Vec<(String, usize)> {
    let mut defs = Vec::new();
    for (start, _, line) in logical_line_spans(input, dialect) {
        let trimmed = line.trim();
        if trimmed.is_empty() || dialect.is_comment_line(trimmed) {
            continue;
        }
        let Some(rest) = subckt_header_rest(trimmed) else {
            continue;
        };
        let tokens = tokenize(rest);
        if let Some(name) = tokens.first() {
            defs.push((name.to_string(), start));
        }
    }
    defs
}

/// If the logical line covering 0-based `line` is a subckt instantiation
/// (SPICE X instance or Spectre device), return its master name.
pub fn subckt_ref_at_line(input: &str, line: usize, dialect: &dyn Dialect) -> Option<String> {
    let (_, _, text) = logical_line_spans(input, dialect)
        .into_iter()
        .find(|(s, e, _)| line >= *s && line <= *e)?;
    match parse_logical_line(&text, dialect) {
        Stmt::Instance(inst) if dialect.is_spectre() || inst.name.starts_with(['X', 'x']) => {
            inst.model_or_value.map(|c| c.into_owned())
        }
        _ => None,
    }
}

/// Reject ordinary device cards before tokenization. File parameters on
/// Spectre sources and named analyses still go through the full grammar.
pub fn dependency_candidate(line: &str, dialect: &dyn Dialect) -> bool {
    if line.starts_with('.') {
        return true;
    }
    if dialect.is_comment_line(line) {
        return false;
    }
    let first = line.split_ascii_whitespace().next().unwrap_or("");
    if !dialect.is_spectre() {
        let end = [first.find("//"), first.find(';')]
            .into_iter()
            .flatten()
            .min()
            .unwrap_or(first.len());
        let command = &first[..end];
        return command.eq_ignore_ascii_case("pre_osdi") || command.eq_ignore_ascii_case("endc");
    }
    crate::spectre::file_keyword(first)
        || matches!(first, "section" | "endsection")
        || (line.contains('=')
            && (line.contains("file") || line.contains("readic") || line.contains("readns")))
}

/// Netlist paths in source order. AHDL and DSPF inputs are separate
/// languages, so the subcircuit walker must not parse them as netlists.
pub fn include_paths(input: &str, dialect: &dyn Dialect) -> Vec<String> {
    logical_line_spans(input, dialect)
        .into_iter()
        .filter_map(|(_, _, line)| include_path(line.trim(), dialect))
        .collect()
}

fn include_path(line: &str, dialect: &dyn Dialect) -> Option<String> {
    let rest = line.strip_prefix(dialect.directive_prefix());
    let candidate = match rest {
        Some(body) => {
            let word = body.split_ascii_whitespace().next()?;
            ["include", "inc", "lib"]
                .iter()
                .any(|kw| word.eq_ignore_ascii_case(kw))
        }
        None => dialect.is_spectre() && line.split_ascii_whitespace().next() == Some("include"),
    };
    if candidate && let Stmt::Directive(dir) = parse_logical_line(line, dialect) {
        if dir.name.eq_ignore_ascii_case("lib") && dir.args.len() == 1 {
            return None; // Library section definition, not a path.
        }
        let path = dir.args.first()?.trim_matches(['"', '\'']);
        if !path.is_empty() {
            return Some(path.to_string());
        }
    }
    None
}

/// One pass collecting both `.subckt`/`subckt` definitions (lowercased name,
/// port count) and `.include`/`.inc`/`.lib` paths, fully parsing only
/// candidate lines. Cheaper than `subckt_definitions` + `include_paths` when
/// both are needed (the linter's include walk).
pub fn scan_subckt_defs_and_includes(
    input: &str,
    dialect: &dyn Dialect,
) -> (Vec<(String, usize)>, Vec<String>) {
    let mut defs = Vec::new();
    let mut incs = Vec::new();
    for (_, _, line) in logical_line_spans(input, dialect) {
        let trimmed = line.trim();
        if trimmed.is_empty() || dialect.is_comment_line(trimmed) {
            continue;
        }
        if subckt_header_rest(trimmed).is_some() {
            if let Stmt::Subckt(s) = parse_logical_line(trimmed, dialect)
                && !s.name.is_empty()
            {
                defs.push((s.name.to_ascii_lowercase(), s.ports.len()));
            }
            continue;
        }
        if let Some(path) = include_path(trimmed, dialect) {
            incs.push(path);
        }
    }
    (defs, incs)
}

pub fn parse_logical_line<'a>(line: &'a str, dialect: &dyn Dialect) -> Stmt<'a> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Stmt::Blank;
    }
    if dialect.is_comment_line(trimmed) {
        return Stmt::Comment(Cow::Borrowed(trimmed));
    }

    let (code, inline_comment) = match inline_comment_start(line, dialect) {
        Some(i) => (&line[..i], Some(Cow::Borrowed(line[i..].trim()))),
        None => (line, None),
    };

    let code_trim = code.trim();
    if code_trim.is_empty() {
        if let Some(c) = inline_comment {
            return Stmt::Comment(c);
        }
        return Stmt::Blank;
    }

    if subckt_header_rest(code_trim).is_some() {
        return parse_subckt(code_trim, inline_comment);
    }
    if let Some(rest) = ends_rest(code_trim) {
        let args = tokenize(rest).into_iter().map(Cow::Borrowed).collect();
        return Stmt::Directive(Directive {
            label: None,
            spectre_source: None,
            name: Cow::Borrowed("ends"),
            args,
            params: Vec::new(),
            inline_comment,
        });
    }
    if code_trim.starts_with('.') {
        return parse_directive(code_trim, inline_comment);
    }

    if dialect.is_spectre() {
        return crate::spectre::parse_statement(code_trim, inline_comment);
    }
    parse_instance(code_trim, inline_comment)
}

/// Byte offset where the inline comment starts, if the line has one.
///
/// `//` is accepted under every dialect (Spectre's comment marker, also
/// tolerated by SPICE decks that embed Spectre snippets); the dialect's own
/// delimiter keeps its existing quoting/adjacency rules.
pub fn inline_comment_start(line: &str, dialect: &dyn Dialect) -> Option<usize> {
    let delim = dialect.inline_comment_delim();
    let has_any = line.contains("//") || delim.is_some_and(|d| line.contains(d));
    if !has_any {
        return None;
    }

    let mut in_single = false;
    let mut in_double = false;
    let bytes = line.as_bytes();
    for (i, &b) in bytes.iter().enumerate() {
        let ch = b as char;
        if ch == '\'' && !in_double {
            in_single = !in_single;
        } else if ch == '"' && !in_single {
            in_double = !in_double;
        }
        if in_single || in_double {
            continue;
        }
        let prev_ok = i == 0
            || matches!(bytes[i - 1] as char, c if c.is_whitespace() || c == '=' || c == ',');
        if b == b'/' && bytes.get(i + 1) == Some(&b'/') && prev_ok {
            return Some(i);
        }
        let Some(delim) = delim else {
            continue;
        };
        if b != delim as u8 || delim == '/' {
            continue;
        }
        // `$` (HSPICE) and `;` (ngspice/LTspice) only start a comment when
        // preceded by whitespace/`=`/`,`/start-of-line or followed by
        // whitespace/end-of-line — otherwise they are inside a node name
        // like `net;1` or a value like `a;b`.
        let next_ok = i + 1 >= bytes.len() || (bytes[i + 1] as char).is_whitespace();
        if prev_ok || next_ok {
            return Some(i);
        }
    }
    None
}

fn parse_directive<'a>(line: &'a str, inline_comment: Option<Cow<'a, str>>) -> Stmt<'a> {
    let inner = line[1..].trim();
    let mut tokens = tokenize(inner);
    if tokens.is_empty() {
        return Stmt::Directive(Directive {
            label: None,
            spectre_source: None,
            name: Cow::Borrowed(""),
            args: Vec::new(),
            params: Vec::new(),
            inline_comment,
        });
    }
    let name = tokens.remove(0);
    let (args, params) = split_args_params(tokens);
    Stmt::Directive(Directive {
        label: None,
        spectre_source: None,
        name: Cow::Borrowed(name),
        args,
        params,
        inline_comment,
    })
}

fn parse_subckt<'a>(line: &'a str, inline_comment: Option<Cow<'a, str>>) -> Stmt<'a> {
    let trimmed = line.trim();
    let syntax = if trimmed.starts_with('.') {
        SubcktSyntax::Spice
    } else {
        SubcktSyntax::Spectre
    };
    let inline = syntax == SubcktSyntax::Spectre
        && strip_keyword_ci(trimmed, "inline")
            .is_some_and(|rest| strip_keyword_ci(rest, "subckt").is_some());
    let inner = subckt_header_rest(trimmed).unwrap_or(trimmed);
    let mut tokens = tokenize(inner);
    if tokens.is_empty() {
        return Stmt::Subckt(Subckt {
            name: Cow::Borrowed(""),
            ports: Vec::new(),
            params: Vec::new(),
            body: Vec::new(),
            inline_comment,
            ends_name: None,
            ends_raw: None,
            syntax,
            inline,
            parenthesized_ports: false,
        });
    }
    let name = tokens.remove(0);
    let (ports, params, parenthesized_ports) = if syntax == SubcktSyntax::Spectre {
        crate::spectre::ports_and_params(inner[name.len()..].trim_start())
    } else {
        let param_start = find_param_start(&tokens).unwrap_or(tokens.len());
        let port_tokens = &tokens[..param_start];
        let parens = port_tokens.first().is_some_and(|tok| tok.starts_with('('));
        let (_, params) = split_args_params(tokens[param_start..].to_vec());
        (clean_port_tokens(port_tokens), params, parens)
    };
    Stmt::Subckt(Subckt {
        name: Cow::Borrowed(name),
        ports,
        params,
        body: Vec::new(),
        inline_comment,
        ends_name: None,
        ends_raw: None,
        syntax,
        inline,
        parenthesized_ports,
    })
}

fn parse_instance<'a>(line: &'a str, inline_comment: Option<Cow<'a, str>>) -> Stmt<'a> {
    let tokens = tokenize(line);
    if tokens.is_empty() {
        return Stmt::Blank;
    }
    let name = tokens[0];
    let etype = name
        .chars()
        .next()
        .map(|c| c.to_ascii_uppercase())
        .unwrap_or(' ');
    let rest = &tokens[1..];
    let param_start = find_param_start(rest).unwrap_or(rest.len());
    let positional: Vec<Cow<'a, str>> = rest[..param_start]
        .iter()
        .map(|&token| Cow::Borrowed(token))
        .collect();

    if matches!(etype, 'R' | 'C' | 'L') && rest.len() >= 2 {
        let nodes = vec![Cow::Borrowed(rest[0]), Cow::Borrowed(rest[1])];
        let tail = &rest[2..];
        // Spectre writes `R1 (a b) resistor r=1k` — after tokenization the
        // paren node list lands in a single token "(a b)". Keep the model
        // name when the tail starts with a non-param token.
        let etype_str = match etype {
            'R' => "R",
            'C' => "C",
            _ => "L",
        };
        let (model_or_value, params) = parse_tail_params(tail, etype_str);
        return Stmt::Instance(Instance {
            parenthesized_nodes: false,
            name: Cow::Borrowed(name),
            positional,
            nodes,
            model_or_value,
            params,
            inline_comment,
        });
    }

    if etype == 'X' {
        let param_start = find_param_start(rest).unwrap_or(rest.len());
        let (nodes_and_model, param_part) = rest.split_at(param_start);
        let (nodes, model) = if nodes_and_model.len() >= 2 {
            let m = nodes_and_model.last().map(|&s| Cow::Borrowed(s));
            let n = nodes_and_model[..nodes_and_model.len() - 1]
                .iter()
                .map(|&s| Cow::Borrowed(s))
                .collect();
            (n, m)
        } else if nodes_and_model.len() == 1 {
            (Vec::new(), Some(Cow::Borrowed(nodes_and_model[0])))
        } else {
            (Vec::new(), None)
        };
        let (_, params) = split_args_params(param_part.to_vec());
        return Stmt::Instance(Instance {
            parenthesized_nodes: false,
            name: Cow::Borrowed(name),
            positional,
            nodes,
            model_or_value: model,
            params,
            inline_comment,
        });
    }

    if name.starts_with('.') {
        return Stmt::Instance(Instance {
            parenthesized_nodes: false,
            name: Cow::Borrowed(name),
            positional,
            nodes: Vec::new(),
            model_or_value: None,
            params: Vec::new(),
            inline_comment,
        });
    }

    let node_count = element_node_count(etype);
    let (nodes, tail): (Vec<Cow<'a, str>>, &[&'a str]) = match node_count {
        Some(n) if rest.len() > n => (
            rest[..n].iter().map(|&s| Cow::Borrowed(s)).collect(),
            &rest[n..],
        ),
        _ => {
            let param_start = find_param_start(rest).unwrap_or(rest.len());
            (
                rest[..param_start.min(rest.len())]
                    .iter()
                    .map(|&s| Cow::Borrowed(s))
                    .collect(),
                &rest[param_start.min(rest.len())..],
            )
        }
    };

    let (model_or_value, params) = if tail.is_empty() {
        (None, Vec::new())
    } else if tail[0].contains('=') || tail[0] == "=" || (tail.len() > 1 && tail[1] == "=") {
        let (_, p) = split_args_params(tail.to_vec());
        (None, p)
    } else {
        // Positional value tail (e.g. `V1 a 0 DC {vssr}`): keep every token;
        // tokens after the first become valueless params, which round-trip
        // through the formatter unchanged.
        let m = Some(Cow::Borrowed(tail[0]));
        let p = tail[1..]
            .iter()
            .map(|&t| Param {
                key: Cow::Borrowed(t),
                value: Cow::Borrowed(""),
            })
            .collect();
        (m, p)
    };

    let nodes = if !nodes.is_empty() && nodes.iter().any(|n| n.contains('=')) {
        Vec::new()
    } else {
        nodes
    };

    Stmt::Instance(Instance {
        parenthesized_nodes: false,
        name: Cow::Borrowed(name),
        positional,
        nodes,
        model_or_value,
        params,
        inline_comment,
    })
}

fn parse_tail_params<'a>(tail: &[&'a str], etype: &str) -> (Option<Cow<'a, str>>, Vec<Param<'a>>) {
    if tail.is_empty() {
        return (None, Vec::new());
    }
    // `R1 a b = 10k` / `R1 a b =` — a bare "=" tail is a value with an empty
    // key; keep it as the value rather than dropping it (or worse, dropping
    // the whole line's value). Strip leading "=" tokens and re-process so
    // `= 10k` becomes the value and `= 10k tc=1` keeps both.
    if tail[0] == "=" {
        let rest = &tail[1..];
        if rest.is_empty() {
            return (None, Vec::new());
        }
        return parse_tail_params(rest, etype);
    }
    let has_eq = tail.iter().any(|t| *t == "=" || t.contains('='));
    if has_eq {
        let is_first_val =
            !tail[0].contains('=') && tail[0] != "=" && !(tail.len() > 1 && tail[1] == "=");
        if is_first_val {
            let first = tail[0];
            if first.eq_ignore_ascii_case(etype) && tail.len() > 1 {
                let (_, params) = split_args_params(tail[1..].to_vec());
                return (Some(Cow::Borrowed(first)), params);
            }
            let has_param_eq = tail[1..].iter().any(|t| *t == "=" || t.contains('='));
            if has_param_eq {
                // The leading positional token is the model/value (`resistor`
                // in `R1 a b resistor r=1k`); keep it and treat the rest as
                // params. The special case `R1 a b r=5` (no model name, the
                // param key *is* the canonical param) has first == tail's
                // param key, handled below.
                let (_, params) = split_args_params(tail[1..].to_vec());
                return (Some(Cow::Borrowed(first)), params);
            }
        }
        let (_, params) = split_args_params(tail.to_vec());
        if params.len() == 1 && params[0].key.eq_ignore_ascii_case(etype) {
            return (Some(params[0].value.clone()), Vec::new());
        }
        if !params.is_empty() && params[0].key.eq_ignore_ascii_case(etype) {
            return (Some(params[0].value.clone()), params[1..].to_vec());
        }
        return (None, params);
    }
    if tail.len() == 1 {
        return (Some(Cow::Borrowed(tail[0])), Vec::new());
    }
    (Some(Cow::Borrowed(tail[0])), Vec::new())
}

fn split_args_params<'a>(tokens: Vec<&'a str>) -> (Vec<Cow<'a, str>>, Vec<Param<'a>>) {
    let mut args: Vec<Cow<'a, str>> = Vec::new();
    let mut params: Vec<Param<'a>> = Vec::new();
    let mut i = 0;
    while i < tokens.len() {
        let tok = tokens[i];
        if tok == "=" {
            // Standalone "=" re-attaches the previous positional arg as a
            // param key; a dangling trailing "=" yields an empty value, which
            // is still better than silently discarding the token.
            if let Some(prev) = args.pop() {
                if i + 1 < tokens.len() && tokens[i + 1] != "=" {
                    i += 1;
                    let value = tokens[i].trim();
                    params.push(Param {
                        key: prev,
                        value: Cow::Borrowed(value),
                    });
                } else {
                    params.push(Param {
                        key: prev,
                        value: Cow::Borrowed(""),
                    });
                }
            }
            i += 1;
            continue;
        }
        if tok.contains('=') {
            let (k, v) = tok.split_once('=').unwrap();
            let key = k.trim();
            let mut value = v.trim();
            if value.is_empty()
                && i + 1 < tokens.len()
                && tokens[i + 1] != "="
                && !tokens[i + 1].contains('=')
            {
                i += 1;
                value = tokens[i].trim();
            }
            if key.is_empty() {
                if let Some(prev) = args.pop() {
                    params.push(Param {
                        key: prev,
                        value: Cow::Borrowed(value),
                    });
                }
            } else {
                params.push(Param {
                    key: Cow::Borrowed(key),
                    value: Cow::Borrowed(value),
                });
            }
            i += 1;
            continue;
        }
        if !params.is_empty() {
            if i + 1 < tokens.len() && tokens[i + 1] == "=" {
                let val = if i + 2 < tokens.len() {
                    tokens[i + 2]
                } else {
                    ""
                };
                params.push(Param {
                    key: Cow::Borrowed(tok),
                    value: Cow::Borrowed(val.trim()),
                });
                i += 3;
                continue;
            }
            if i + 1 < tokens.len() && tokens[i + 1].contains('=') {
                args.push(Cow::Borrowed(tok));
                i += 1;
                continue;
            }
            params.push(Param {
                key: Cow::Borrowed(tok),
                value: Cow::Borrowed(""),
            });
            i += 1;
            continue;
        }
        if i + 1 < tokens.len() && tokens[i + 1] == "=" {
            let val = if i + 2 < tokens.len() {
                tokens[i + 2]
            } else {
                ""
            };
            params.push(Param {
                key: Cow::Borrowed(tok),
                value: Cow::Borrowed(val.trim()),
            });
            i += 3;
            continue;
        }
        args.push(Cow::Borrowed(tok));
        i += 1;
    }
    (args, params)
}

/// Whitespace-split tokens as borrowed slices; quoted spans keep whitespace
/// and their surrounding quotes intact. No per-token allocation.
pub fn tokenize(s: &str) -> Vec<&str> {
    // Fast path: ASCII-only, quote-free lines need no quote tracking —
    // `split_ascii_whitespace` is exact there (Unicode whitespace and quotes
    // are both non-ASCII-or-quote, so the checks are exhaustive).
    if s.is_ascii() && !s.contains('\'') && !s.contains('"') {
        return s.split_ascii_whitespace().collect();
    }
    let mut out = Vec::new();
    let mut start: Option<usize> = None;
    let mut in_single = false;
    let mut in_double = false;
    for (i, ch) in s.char_indices() {
        if ch == '\'' && !in_double {
            in_single = !in_single;
        } else if ch == '"' && !in_single {
            in_double = !in_double;
        } else if !in_single && !in_double && ch.is_whitespace() {
            if let Some(st) = start.take() {
                out.push(&s[st..i]);
            }
            continue;
        }
        if start.is_none() {
            start = Some(i);
        }
    }
    if let Some(st) = start {
        out.push(&s[st..]);
    }
    out
}

pub fn element_node_count(etype: char) -> Option<usize> {
    match etype {
        'M' => Some(4),
        'Q' => Some(3),
        'D' => Some(2),
        'J' => Some(3),
        'Z' => Some(3),
        'L' => Some(2),
        'V' => Some(2),
        'I' => Some(2),
        'E' => Some(4),
        'F' => Some(2),
        'G' => Some(4),
        'H' => Some(2),
        'B' => Some(2),
        'S' => Some(4),
        'W' => Some(2),
        'T' => Some(4),
        'O' => Some(4),
        'K' => Some(0),
        _ => None,
    }
}

pub fn find_param_start(tokens: &[&str]) -> Option<usize> {
    for i in 0..tokens.len() {
        let tok = tokens[i];
        if tok.contains('=') && tok != "=" {
            return Some(i);
        }
        if tok == "=" {
            return Some(i.saturating_sub(1));
        }
        if i + 1 < tokens.len() && tokens[i + 1] == "=" {
            return Some(i);
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::dialect::DialectKind;
    use crate::dialect::get_dialect;

    fn hspice() -> std::sync::Arc<dyn Dialect> {
        get_dialect(DialectKind::Hspice)
    }

    #[test]
    fn finds_subckt_definitions_with_spans() {
        let input = "* title\n.subckt inv a b\n+ w=1u\n.ends\nX1 a b inv\n.subckt buf o i\n.ends\n";
        let defs = subckt_definitions(input, hspice().as_ref());
        assert_eq!(defs, vec![("inv".to_string(), 1), ("buf".to_string(), 5)]);
    }

    #[test]
    fn finds_ref_on_instantiation_and_continuation_lines() {
        let input = ".subckt inv a b\n.ends\nX1 a b inv\n+ w=2u\n";
        let d = hspice();
        assert_eq!(
            subckt_ref_at_line(input, 2, d.as_ref()).as_deref(),
            Some("inv")
        );
        assert_eq!(
            subckt_ref_at_line(input, 3, d.as_ref()).as_deref(),
            Some("inv")
        );
    }

    #[test]
    fn no_ref_on_definition_or_element_lines() {
        let input = ".subckt inv a b\n.ends\nR1 a b 1k\n";
        let d = hspice();
        assert_eq!(subckt_ref_at_line(input, 0, d.as_ref()), None);
        assert_eq!(subckt_ref_at_line(input, 2, d.as_ref()), None);
    }

    #[test]
    fn ref_case_insensitive_match() {
        let input = ".subckt INV a b\n.ends\nx1 a b inv\n";
        let defs = subckt_definitions(input, hspice().as_ref());
        let name = subckt_ref_at_line(input, 2, hspice().as_ref()).unwrap();
        assert!(defs.iter().any(|(n, _)| n.eq_ignore_ascii_case(&name)));
    }

    #[test]
    fn spectre_paths_and_arbitrary_instance_labels() {
        let dialect = get_dialect(DialectKind::Spectre);
        let text = r#"include "core models.scs" section=tt
// include "comment.scs"
vec_include "test.vec"
ahdl_include "cell.va"
include "part.scs" // trailing
stage (in out) Driver
"#;
        let paths = include_paths(text, dialect.as_ref());
        assert_eq!(paths, ["core models.scs", "part.scs"]);
        assert_eq!(
            scan_subckt_defs_and_includes(text, dialect.as_ref()).1,
            paths
        );
        assert_eq!(
            subckt_ref_at_line(text, 5, dialect.as_ref()).as_deref(),
            Some("Driver")
        );
        assert_eq!(include_paths(text, hspice().as_ref()), Vec::<String>::new());
        assert_eq!(
            include_paths(".lib TT\n.lib 'deck' TT\n", hspice().as_ref()),
            ["deck"]
        );
    }

    #[test]
    fn extracts_include_paths() {
        let input = "\
.INCLUDE \"/abs/path/a.spice\"\n\
.inc rel/b.spice\n\
.lib 'libfile.l' section\n\
X1 a b inv\n\
.model n nmos\n\
.include \"/path with spaces/c.spice\"\n";
        let paths = include_paths(input, hspice().as_ref());
        assert_eq!(
            paths,
            vec![
                "/abs/path/a.spice".to_string(),
                "rel/b.spice".to_string(),
                "libfile.l".to_string(),
                "/path with spaces/c.spice".to_string(),
            ]
        );
    }

    #[test]
    fn ignores_directive_lookalikes() {
        let input = ".include2 x\n.incident y\n";
        assert!(include_paths(input, hspice().as_ref()).is_empty());
    }

    #[test]
    fn comment_severs_continuation_attachment() {
        let input = "Rload out gnd 10k\n* Xinv in out inv\n+ w=2u\n";
        let spans = logical_line_spans(input, hspice().as_ref());
        // Rload unchanged; the + line is orphaned, NOT merged into Rload
        assert_eq!(spans[0].2, "Rload out gnd 10k");
        assert_eq!(spans[2].2, "+ w=2u");
    }

    #[test]
    fn blank_lines_do_not_sever_continuation() {
        let input = "R1 a b 1k\n\n+ tc=1\n";
        let spans = logical_line_spans(input, hspice().as_ref());
        assert_eq!(spans[0].2, "R1 a b 1k tc=1");
    }

    #[test]
    fn adjacent_continuation_still_attaches() {
        let input = "M1 a b c d nch w=1u\n+ ad=0.5p\n";
        let spans = logical_line_spans(input, hspice().as_ref());
        assert_eq!(spans.len(), 1);
        assert!(spans[0].2.contains("ad=0.5p"));
    }

    #[test]
    fn keeps_full_positional_tokens_for_a_five_terminal_mos() {
        let input = "M1 d g s b t nch w=1u\n";
        let file = parse_str(input, hspice());
        let Stmt::Instance(inst) = &file.stmts[0] else {
            panic!("expected an instance");
        };
        assert_eq!(
            inst.positional
                .iter()
                .map(|token| token.as_ref())
                .collect::<Vec<_>>(),
            ["d", "g", "s", "b", "t", "nch"]
        );
        assert_eq!(
            inst.nodes
                .iter()
                .map(|token| token.as_ref())
                .collect::<Vec<_>>(),
            ["d", "g", "s", "b"]
        );
        assert_eq!(inst.model_or_value.as_deref(), Some("t"));
    }

    #[test]
    fn joins_spectre_subckt_with_backslash_continuation() {
        let d = get_dialect(DialectKind::Spectre);
        let input = "subckt INV A Y \\\n  VDD VSS\nends INV\n";
        let file = parse_str(input, d);
        assert_eq!(file.stmts.len(), 1);
        let Stmt::Subckt(sub) = &file.stmts[0] else {
            panic!("expected a subckt, got {:?}", file.stmts);
        };
        assert_eq!(sub.name, "INV");
        assert_eq!(
            sub.ports.iter().map(|p| p.as_ref()).collect::<Vec<_>>(),
            ["A", "Y", "VDD", "VSS"]
        );
        assert_eq!(sub.body.len(), 0);
    }

    #[test]
    fn strips_inline_comment_before_joining_continuation() {
        let d = get_dialect(DialectKind::Spectre);
        let input = "subckt INV A Y // comment\n+ VDD VSS\nends INV\n";
        let spans = logical_line_spans(input, d.as_ref());
        assert_eq!(spans.len(), 2);
        let file = parse_str(input, d);
        let Stmt::Subckt(sub) = &file.stmts[0] else {
            panic!("expected a subckt, got {:?}", file.stmts);
        };
        assert_eq!(sub.name, "INV");
        assert_eq!(
            sub.ports.iter().map(|p| p.as_ref()).collect::<Vec<_>>(),
            ["A", "Y", "VDD", "VSS"]
        );
    }

    #[test]
    fn parses_spectre_paren_ports_header_params_inline_and_mixed_sections() {
        let d = get_dialect(DialectKind::Spectre);
        let input = "inline subckt INV (A Y VDD VSS) w=1u\nends INV\n";
        let file = parse_str(input, d.clone());
        let Stmt::Subckt(sub) = &file.stmts[0] else {
            panic!("expected a subckt, got {:?}", file.stmts);
        };
        assert_eq!(sub.name, "INV");
        assert_eq!(
            sub.ports.iter().map(|p| p.as_ref()).collect::<Vec<_>>(),
            ["A", "Y", "VDD", "VSS"]
        );
        assert_eq!(
            sub.params
                .iter()
                .map(|p| (p.key.as_ref(), p.value.as_ref()))
                .collect::<Vec<_>>(),
            [("w", "1u")]
        );

        let mixed = "simulator lang=spice\n\
.subckt INV A Y\n\
+ VDD VSS\n\
.ends INV\n\
simulator lang=spectre\n\
subckt BUF A Y VDD VSS\n\
ends BUF\n";
        let file = parse_str(mixed, hspice());
        let names: Vec<_> = file
            .stmts
            .iter()
            .filter_map(|stmt| match stmt {
                Stmt::Subckt(sub) => Some(sub.name.as_ref()),
                _ => None,
            })
            .collect();
        assert_eq!(names, ["INV", "BUF"]);
    }
}

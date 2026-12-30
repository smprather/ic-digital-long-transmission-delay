//! Dialect-aware SPICE and Spectre syntax-highlighting token spans.
//!
//! Emits sorted, non-overlapping UTF-8 byte spans classified into semantic
//! token kinds, independent of any rendering format (LSP, HTML, ANSI, TUI).

use crate::detect::detect_dialect;
use crate::dialect::{Dialect, DialectKind, get_dialect};
use crate::ir::Stmt;
use crate::parser::{self, inline_comment_start, physical_lines, tokenize};
use crate::segments::segments;

/// Semantic highlight category for a source span.
///
/// Discriminants match the LSP semantic token legend order used by
/// `spice-netlist-ls` so the language server can map directly with `kind as u32`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum TokenKind {
    /// Nets and subcircuit ports.
    Variable = 0,
    /// Subcircuit names, model names, language targets, unquoted directive args.
    Type = 1,
    /// Instance names (`R1`, `XU1`) and named Spectre analysis labels.
    Function = 2,
    /// Directives and keywords (`.param`, `.subckt`, `subckt`, `ends`, `include`, `tran`, `simulator`).
    Keyword = 3,
    /// Parameter keys (`w`, `l`, `section`).
    Property = 4,
    /// Quoted strings/paths and brace expressions (`{expr}`).
    String = 5,
    /// Numeric values and suffixed quantities (`1k`, `0.1u`, `-3.3`).
    Number = 6,
    /// Full-line and inline comments.
    Comment = 7,
    /// Punctuation and operators (`=`, `(`, `)`, `+`, `\`).
    Operator = 8,
}

impl TokenKind {
    /// Stable lowercase token name for JSON/Python/CSS consumers.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Variable => "variable",
            Self::Type => "type",
            Self::Function => "function",
            Self::Keyword => "keyword",
            Self::Property => "property",
            Self::String => "string",
            Self::Number => "number",
            Self::Comment => "comment",
            Self::Operator => "operator",
        }
    }
}

/// One highlighted span in a decoded source string.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HighlightToken {
    /// 0-based inclusive UTF-8 byte offset into the input text.
    pub start: usize,
    /// 0-based exclusive UTF-8 byte offset into the input text.
    pub end: usize,
    pub kind: TokenKind,
}

const LINE_ENDINGS: [char; 10] = [
    '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
];

/// Classify `text` into sorted, strictly non-overlapping syntax-highlighting
/// spans. When `dialect` is `None`, the fallback dialect is detected via
/// [`detect_dialect`]. `simulator lang=...` headers switch dialect per section.
#[must_use]
pub fn highlight_tokens(text: &str, dialect: Option<DialectKind>) -> Vec<HighlightToken> {
    let fallback = dialect.unwrap_or_else(|| detect_dialect(text));
    let secs = segments(text, fallback);
    let mut header_lines: Vec<usize> = secs
        .iter()
        .filter(|sec| sec.header.is_some())
        .map(|sec| sec.line_offset.saturating_sub(1))
        .collect();
    header_lines.sort_unstable();

    let mut out = Vec::new();
    let mut byte_offset = 0usize;
    let mut sec_idx = 0usize;
    let mut in_control = false;

    for (line_no, phys_line) in physical_lines(text).enumerate() {
        let raw = phys_line.trim_end_matches(LINE_ENDINGS);
        if header_lines.binary_search(&line_no).is_ok() {
            highlight_header(raw, byte_offset, &mut out);
        } else {
            while sec_idx + 1 < secs.len() && line_no >= secs[sec_idx].line_end {
                sec_idx += 1;
            }
            let kind = secs
                .get(sec_idx)
                .filter(|s| line_no >= s.line_offset && line_no < s.line_end)
                .map_or(fallback, |s| s.dialect);
            let active = get_dialect(kind);
            if in_control {
                if highlight_control_line(raw, byte_offset, active.as_ref(), &mut out) {
                    in_control = false;
                }
            } else if highlight_line(raw, byte_offset, active.as_ref(), &mut out) {
                in_control = true;
            }
        }
        byte_offset += phys_line.len();
    }

    normalize_tokens(&mut out);
    out
}

fn push(
    out: &mut Vec<HighlightToken>,
    line_offset: usize,
    start_in_raw: usize,
    len: usize,
    kind: TokenKind,
) {
    if len > 0 {
        out.push(HighlightToken {
            start: line_offset + start_in_raw,
            end: line_offset + start_in_raw + len,
            kind,
        });
    }
}

fn normalize_tokens(tokens: &mut Vec<HighlightToken>) {
    tokens.sort_by_key(|t| (t.start, t.end));
    let mut last_end = 0usize;
    tokens.retain(|t| {
        if t.start < t.end && t.start >= last_end {
            last_end = t.end;
            true
        } else {
            false
        }
    });
}

fn highlight_header(raw: &str, line_offset: usize, out: &mut Vec<HighlightToken>) {
    let lower = raw.to_ascii_lowercase();
    if let Some(pos) = lower.find("simulator") {
        push(out, line_offset, pos, 9, TokenKind::Keyword);
        if let Some(lang_pos) = lower[pos..].find("lang") {
            let abs = pos + lang_pos;
            push(out, line_offset, abs, 4, TokenKind::Property);
            if let Some(eq_rel) = raw[abs..].find('=') {
                let eq_abs = abs + eq_rel;
                push(out, line_offset, eq_abs, 1, TokenKind::Operator);
                let after = &raw[eq_abs + 1..];
                let val_trim = after.trim_start();
                if !val_trim.is_empty() {
                    let word_end = val_trim
                        .bytes()
                        .position(|b| !b.is_ascii_alphanumeric())
                        .unwrap_or(val_trim.len());
                    if word_end > 0 {
                        let abs_val = eq_abs + 1 + (after.len() - val_trim.len());
                        push(out, line_offset, abs_val, word_end, TokenKind::Type);
                    }
                }
            }
        }
    } else {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let col = raw.len() - raw.trim_start().len();
            push(out, line_offset, col, trimmed.len(), TokenKind::Keyword);
        }
    }
}

/// Highlight one line inside a `.control` block. Returns `true` if this line
/// closed the block (`.endc` or bare `endc`).
fn highlight_control_line(
    raw: &str,
    line_offset: usize,
    dialect: &dyn Dialect,
    out: &mut Vec<HighlightToken>,
) -> bool {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return false;
    }
    if dialect.is_comment_line(trimmed) {
        let col = raw.len() - raw.trim_start().len();
        push(
            out,
            line_offset,
            col,
            raw.trim_start().len(),
            TokenKind::Comment,
        );
        return false;
    }

    let inline = inline_comment_start(raw, dialect);
    let code_part = inline.map_or(raw, |idx| &raw[..idx]);
    let code_trim = code_part.trim();
    let mut closed = false;

    if !code_trim.is_empty() {
        let start_in_raw = raw.len() - raw.trim_start().len();
        let tokens = tokenize(code_trim);
        if let Some((&first, rest)) = tokens.split_first() {
            let first_clean = first.split(';').next().unwrap_or(first);
            let first_clean = first_clean.split("//").next().unwrap_or(first_clean);
            let is_endc = (first_clean.eq_ignore_ascii_case(".endc")
                || first_clean.eq_ignore_ascii_case("endc"))
                && (rest.is_empty() || first_clean.len() < first.len());
            if is_endc {
                push(
                    out,
                    line_offset,
                    start_in_raw,
                    first_clean.len(),
                    TokenKind::Keyword,
                );
                if first_clean.len() < first.len() && inline.is_none() {
                    let c_start = start_in_raw + first_clean.len();
                    push(
                        out,
                        line_offset,
                        c_start,
                        raw.len() - c_start,
                        TokenKind::Comment,
                    );
                }
                closed = true;
            } else if first.eq_ignore_ascii_case("pre_osdi") {
                push(
                    out,
                    line_offset,
                    start_in_raw,
                    first.len(),
                    TokenKind::Keyword,
                );
                let mut cursor = start_in_raw + first.len();
                for &arg in rest {
                    if let Some(pos) = find_from(code_part, arg, cursor) {
                        let ty = if is_quoted(arg) {
                            TokenKind::String
                        } else {
                            TokenKind::Type
                        };
                        push(out, line_offset, pos, arg.len(), ty);
                        cursor = pos + arg.len();
                    }
                }
            } else {
                // Other control commands: highlight command verb, strings, numbers, and `=`.
                push(
                    out,
                    line_offset,
                    start_in_raw,
                    first.len(),
                    TokenKind::Keyword,
                );
                let mut cursor = start_in_raw + first.len();
                for &tok in rest {
                    if let Some(pos) = find_from(code_part, tok, cursor) {
                        if tok == "=" {
                            push(out, line_offset, pos, 1, TokenKind::Operator);
                        } else if let Some((k, v)) = tok.split_once('=') {
                            if !k.is_empty() {
                                push(out, line_offset, pos, k.len(), TokenKind::Property);
                            }
                            let eq_pos = pos + k.len();
                            push(out, line_offset, eq_pos, 1, TokenKind::Operator);
                            if !v.is_empty() {
                                push(out, line_offset, eq_pos + 1, v.len(), classify_value(v));
                            }
                        } else if is_quoted(tok) {
                            push(out, line_offset, pos, tok.len(), TokenKind::String);
                        } else if is_number_like(tok) {
                            push(out, line_offset, pos, tok.len(), TokenKind::Number);
                        }
                        cursor = pos + tok.len();
                    }
                }
            }
        }
    }

    if let Some(idx) = inline {
        push(out, line_offset, idx, raw.len() - idx, TokenKind::Comment);
    }
    closed
}

/// Highlight one normal netlist line. Returns `true` if this line opened a
/// `.control` block.
fn highlight_line(
    raw: &str,
    line_offset: usize,
    dialect: &dyn Dialect,
    out: &mut Vec<HighlightToken>,
) -> bool {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return false;
    }
    if dialect.is_comment_line(trimmed) {
        let col = raw.len() - raw.trim_start().len();
        push(
            out,
            line_offset,
            col,
            raw.trim_start().len(),
            TokenKind::Comment,
        );
        return false;
    }

    let inline = inline_comment_start(raw, dialect);
    let code_part = inline.map_or(raw, |idx| &raw[..idx]);
    let code_trim = code_part.trim();
    if code_trim.is_empty() {
        if let Some(idx) = inline {
            push(out, line_offset, idx, raw.len() - idx, TokenKind::Comment);
        }
        return false;
    }

    let cont = dialect.continuation_char();
    if code_trim.starts_with(cont) {
        let plus_idx = code_part.find(cont).unwrap();
        push(out, line_offset, plus_idx, 1, TokenKind::Operator);
        let after_plus = &code_part[plus_idx + cont.len_utf8()..];
        let rest_trim = after_plus.trim();
        let (rest_code, trailing_bs) = strip_trailing_backslash_pos(after_plus);
        if !rest_trim.is_empty() {
            let rest_trimmed = rest_code.trim();
            if !rest_trimmed.is_empty() {
                let rel = rest_code.len() - rest_code.trim_start().len();
                let start_col = plus_idx + cont.len_utf8() + rel;
                highlight_param_list(line_offset, start_col, rest_trimmed, out);
            }
        }
        if let Some(bs_rel) = trailing_bs {
            push(
                out,
                line_offset,
                plus_idx + cont.len_utf8() + bs_rel,
                1,
                TokenKind::Operator,
            );
        }
        if let Some(idx) = inline {
            push(out, line_offset, idx, raw.len() - idx, TokenKind::Comment);
        }
        return false;
    }

    let (code_no_bs, trailing_bs) = strip_trailing_backslash_pos(code_part);
    let code_for_parse = code_no_bs.trim();
    let stmt = parser::parse_logical_line(code_for_parse, dialect);
    let mut opened_control = false;

    match stmt {
        Stmt::Blank | Stmt::Verbatim(_) => {}
        Stmt::Comment(_) => {
            let col = raw.len() - raw.trim_start().len();
            push(
                out,
                line_offset,
                col,
                code_part.trim_start().len(),
                TokenKind::Comment,
            );
        }
        Stmt::Subckt(sub) => {
            let mut cursor = 0usize;
            let keyword_found = if let Some(dot) = find_case_insensitive(code_no_bs, ".subckt") {
                push(out, line_offset, dot, 7, TokenKind::Keyword);
                cursor = dot + 7;
                true
            } else if sub.inline {
                if let Some(in_pos) = find_case_insensitive(code_no_bs, "inline") {
                    push(out, line_offset, in_pos, 6, TokenKind::Keyword);
                    cursor = in_pos + 6;
                }
                if let Some(sub_pos) = find_case_insensitive_from(code_no_bs, "subckt", cursor) {
                    push(out, line_offset, sub_pos, 6, TokenKind::Keyword);
                    cursor = sub_pos + 6;
                    true
                } else {
                    false
                }
            } else if let Some(sub_pos) = find_case_insensitive(code_no_bs, "subckt") {
                push(out, line_offset, sub_pos, 6, TokenKind::Keyword);
                cursor = sub_pos + 6;
                true
            } else {
                false
            };

            if keyword_found {
                if !sub.name.is_empty()
                    && let Some(pos) = find_from(code_no_bs, &sub.name, cursor)
                {
                    push(out, line_offset, pos, sub.name.len(), TokenKind::Type);
                    cursor = pos + sub.name.len();
                }
                if sub.parenthesized_ports
                    && let Some(open) = find_from(code_no_bs, "(", cursor)
                {
                    push(out, line_offset, open, 1, TokenKind::Operator);
                    cursor = open + 1;
                }
                for p in &sub.ports {
                    if let Some(pos) = find_from(code_no_bs, p, cursor) {
                        push(out, line_offset, pos, p.len(), TokenKind::Variable);
                        cursor = pos + p.len();
                    }
                }
                if sub.parenthesized_ports
                    && let Some(close) = find_from(code_no_bs, ")", cursor)
                {
                    push(out, line_offset, close, 1, TokenKind::Operator);
                    cursor = close + 1;
                }
                highlight_params(code_no_bs, line_offset, &mut cursor, &sub.params, out);
            }
        }
        Stmt::Directive(d) => {
            if d.name.eq_ignore_ascii_case("control") {
                opened_control = true;
            }
            let mut cursor = 0usize;
            if let Some(label) = &d.label
                && let Some(pos) = find_from(code_no_bs, label, cursor)
            {
                push(out, line_offset, pos, label.len(), TokenKind::Function);
                cursor = pos + label.len();
            }

            let dot_name = format!(".{}", d.name);
            let kw_found = if d.spectre_source.is_none()
                && let Some(pos) = find_case_insensitive_from(code_no_bs, &dot_name, cursor)
            {
                push(out, line_offset, pos, dot_name.len(), TokenKind::Keyword);
                cursor = pos + dot_name.len();
                true
            } else if !d.name.is_empty()
                && let Some(pos) = find_case_insensitive_from(code_no_bs, &d.name, cursor)
            {
                push(out, line_offset, pos, d.name.len(), TokenKind::Keyword);
                cursor = pos + d.name.len();
                true
            } else {
                false
            };

            if kw_found {
                for arg in &d.args {
                    if arg.is_empty() {
                        continue;
                    }
                    // Named Spectre analyses can carry a parenthesized port list
                    // before the analysis keyword (stored in `d.args[0]`).
                    if arg.starts_with('(')
                        && arg.ends_with(')')
                        && let Some(p) = find_from(code_no_bs, arg, 0)
                    {
                        push(out, line_offset, p, 1, TokenKind::Operator);
                        let mut inner_cur = p + 1;
                        let inner = &arg[1..arg.len() - 1];
                        for node in tokenize(inner) {
                            if let Some(np) = find_from(code_no_bs, node, inner_cur) {
                                push(out, line_offset, np, node.len(), TokenKind::Variable);
                                inner_cur = np + node.len();
                            }
                        }
                        push(out, line_offset, p + arg.len() - 1, 1, TokenKind::Operator);
                        if p + arg.len() > cursor {
                            cursor = p + arg.len();
                        }
                        continue;
                    }
                    if let Some(p) = find_from(code_no_bs, arg, cursor) {
                        let ty = if is_quoted(arg) {
                            TokenKind::String
                        } else if is_number_like(arg) {
                            TokenKind::Number
                        } else {
                            TokenKind::Type
                        };
                        push(out, line_offset, p, arg.len(), ty);
                        cursor = p + arg.len();
                    }
                }
                highlight_params(code_no_bs, line_offset, &mut cursor, &d.params, out);
            }
        }
        Stmt::Instance(inst) => {
            let name = &inst.name;
            if let Some(pos) = find_from(code_no_bs, name, 0) {
                push(out, line_offset, pos, name.len(), TokenKind::Function);
                let mut cursor = pos + name.len();

                if inst.parenthesized_nodes
                    && let Some(open) = find_from(code_no_bs, "(", cursor)
                {
                    push(out, line_offset, open, 1, TokenKind::Operator);
                    cursor = open + 1;
                }

                for n in &inst.nodes {
                    let clean = n.trim_matches(|c| c == '(' || c == ')' || c == ',');
                    if clean.is_empty() {
                        continue;
                    }
                    if let Some(np) = find_from(code_no_bs, clean, cursor) {
                        push(out, line_offset, np, clean.len(), TokenKind::Variable);
                        cursor = np + clean.len();
                    }
                }

                if inst.parenthesized_nodes
                    && let Some(close) = find_from(code_no_bs, ")", cursor)
                {
                    push(out, line_offset, close, 1, TokenKind::Operator);
                    cursor = close + 1;
                }

                if let Some(mv) = &inst.model_or_value
                    && !mv.is_empty()
                {
                    let mut handled = false;
                    if let Some(idx) = mv.find('(') {
                        let prefix = mv[..idx].trim();
                        if !prefix.is_empty()
                            && let Some(p) = find_from(code_no_bs, prefix, cursor)
                        {
                            let ty = if is_quoted(prefix) {
                                TokenKind::String
                            } else {
                                TokenKind::Type
                            };
                            push(out, line_offset, p, prefix.len(), ty);
                            cursor = p + prefix.len();
                        }
                        if let Some(open_pos) = find_from(code_no_bs, "(", cursor) {
                            push(out, line_offset, open_pos, 1, TokenKind::Operator);
                            cursor = open_pos + 1;
                            let after = mv[idx + 1..].trim();
                            if !after.is_empty() {
                                let mut inner_cursor = cursor;
                                for tok in after.split([' ', '\t', ',']) {
                                    if tok.is_empty() {
                                        continue;
                                    }
                                    let has_close = tok.contains(')');
                                    let clean =
                                        tok.trim_matches(|c| c == ')' || c == '(' || c == ',');
                                    if !clean.is_empty()
                                        && let Some(tpos) =
                                            find_from(code_no_bs, clean, inner_cursor)
                                    {
                                        let ty = if is_number_like(clean) {
                                            TokenKind::Number
                                        } else {
                                            TokenKind::Type
                                        };
                                        push(out, line_offset, tpos, clean.len(), ty);
                                        inner_cursor = tpos + clean.len();
                                    }
                                    if has_close
                                        && let Some(cp) = find_from(code_no_bs, ")", inner_cursor)
                                    {
                                        push(out, line_offset, cp, 1, TokenKind::Operator);
                                        inner_cursor = cp + 1;
                                    }
                                }
                                cursor = inner_cursor;
                            }
                            handled = true;
                        }
                    }
                    if !handled && let Some(mp) = find_from(code_no_bs, mv, cursor) {
                        let ty = if is_quoted(mv) {
                            TokenKind::String
                        } else if is_number_like(mv) {
                            TokenKind::Number
                        } else {
                            TokenKind::Type
                        };
                        push(out, line_offset, mp, mv.len(), ty);
                        cursor = mp + mv.len();
                    }
                }

                highlight_instance_params(code_no_bs, line_offset, &mut cursor, &inst.params, out);
            }
        }
    }

    if let Some(bs_pos) = trailing_bs {
        push(out, line_offset, bs_pos, 1, TokenKind::Operator);
    }
    if let Some(idx) = inline {
        push(out, line_offset, idx, raw.len() - idx, TokenKind::Comment);
    }
    opened_control
}

fn strip_trailing_backslash_pos(code: &str) -> (&str, Option<usize>) {
    let trimmed = code.trim_end();
    if let Some(before) = trimmed.strip_suffix('\\') {
        (before, Some(trimmed.len() - 1))
    } else {
        (code, None)
    }
}

fn highlight_params(
    raw: &str,
    line_offset: usize,
    cursor: &mut usize,
    params: &[crate::ir::Param<'_>],
    out: &mut Vec<HighlightToken>,
) {
    for prm in params {
        if let Some(kpos) = find_from(raw, &prm.key, *cursor) {
            push(out, line_offset, kpos, prm.key.len(), TokenKind::Property);
            *cursor = kpos + prm.key.len();
            if let Some(eq) = find_from(raw, "=", *cursor) {
                if prm.value.is_empty() {
                    push(out, line_offset, eq, 1, TokenKind::Operator);
                    *cursor = eq + 1;
                    continue;
                }
                if let Some(vpos) = find_from(raw, &prm.value, eq + 1)
                    && eq < vpos
                {
                    push(out, line_offset, eq, 1, TokenKind::Operator);
                    push(
                        out,
                        line_offset,
                        vpos,
                        prm.value.len(),
                        classify_value(&prm.value),
                    );
                    *cursor = vpos + prm.value.len();
                    continue;
                }
            }
            if !prm.value.is_empty()
                && let Some(vpos) = find_from(raw, &prm.value, *cursor)
            {
                push(
                    out,
                    line_offset,
                    vpos,
                    prm.value.len(),
                    classify_value(&prm.value),
                );
                *cursor = vpos + prm.value.len();
            }
        }
    }
}

fn highlight_instance_params(
    raw: &str,
    line_offset: usize,
    cursor: &mut usize,
    params: &[crate::ir::Param<'_>],
    out: &mut Vec<HighlightToken>,
) {
    for prm in params {
        if prm.key.contains('=')
            && prm.value.is_empty()
            && let Some((k, v)) = prm.key.split_once('=')
        {
            if let Some(kpos) = find_from(raw, k, *cursor) {
                push(out, line_offset, kpos, k.len(), TokenKind::Property);
                *cursor = kpos + k.len();
                if let Some(eq) = find_from(raw, "=", *cursor) {
                    push(out, line_offset, eq, 1, TokenKind::Operator);
                    *cursor = eq + 1;
                    if !v.is_empty()
                        && let Some(vpos) = find_from(raw, v, *cursor)
                    {
                        push(out, line_offset, vpos, v.len(), classify_value(v));
                        *cursor = vpos + v.len();
                    }
                }
            }
            continue;
        }
        if prm.key.is_empty() && prm.value.is_empty() {
            continue;
        }
        if prm.key.is_empty() {
            if let Some(vpos) = find_from(raw, &prm.value, *cursor) {
                push(
                    out,
                    line_offset,
                    vpos,
                    prm.value.len(),
                    classify_value(&prm.value),
                );
                *cursor = vpos + prm.value.len();
            }
            continue;
        }
        if let Some(kpos) = find_from(raw, &prm.key, *cursor) {
            let key = &prm.key;
            if key.ends_with(')') && key.len() > 1 {
                let without = key.trim_end_matches(')');
                if !without.is_empty()
                    && let Some(tpos) = find_from(raw, without, *cursor)
                {
                    let ty = if is_number_like(without) {
                        TokenKind::Number
                    } else {
                        TokenKind::Property
                    };
                    push(out, line_offset, tpos, without.len(), ty);
                    *cursor = tpos + without.len();
                    if let Some(close_pos) = find_from(raw, ")", *cursor)
                        && close_pos <= kpos + key.len()
                    {
                        push(out, line_offset, close_pos, 1, TokenKind::Operator);
                        *cursor = close_pos + 1;
                    } else {
                        *cursor = kpos + key.len();
                    }
                    if !prm.value.is_empty() {
                        if let Some(eq) = find_from(raw, "=", *cursor)
                            && let Some(vpos) = find_from(raw, &prm.value, eq + 1)
                            && eq < vpos
                        {
                            push(out, line_offset, eq, 1, TokenKind::Operator);
                            push(
                                out,
                                line_offset,
                                vpos,
                                prm.value.len(),
                                classify_value(&prm.value),
                            );
                            *cursor = vpos + prm.value.len();
                            continue;
                        }
                        if let Some(vpos) = find_from(raw, &prm.value, *cursor) {
                            push(
                                out,
                                line_offset,
                                vpos,
                                prm.value.len(),
                                classify_value(&prm.value),
                            );
                            *cursor = vpos + prm.value.len();
                        }
                    }
                    continue;
                }
            }
            let ty = if is_number_like(key) {
                TokenKind::Number
            } else {
                TokenKind::Property
            };
            push(out, line_offset, kpos, key.len(), ty);
            *cursor = kpos + key.len();
            if let Some(eq) = find_from(raw, "=", *cursor) {
                if prm.value.is_empty() {
                    push(out, line_offset, eq, 1, TokenKind::Operator);
                    *cursor = eq + 1;
                    continue;
                }
                if let Some(vpos) = find_from(raw, &prm.value, eq + 1)
                    && eq < vpos
                {
                    push(out, line_offset, eq, 1, TokenKind::Operator);
                    push(
                        out,
                        line_offset,
                        vpos,
                        prm.value.len(),
                        classify_value(&prm.value),
                    );
                    *cursor = vpos + prm.value.len();
                    continue;
                }
            }
            if !prm.value.is_empty()
                && let Some(vpos) = find_from(raw, &prm.value, *cursor)
            {
                push(
                    out,
                    line_offset,
                    vpos,
                    prm.value.len(),
                    classify_value(&prm.value),
                );
                *cursor = vpos + prm.value.len();
            }
        } else if !prm.value.is_empty()
            && let Some(vpos) = find_from(raw, &prm.value, *cursor)
        {
            push(
                out,
                line_offset,
                vpos,
                prm.value.len(),
                classify_value(&prm.value),
            );
            *cursor = vpos + prm.value.len();
        }
    }
}

fn highlight_param_list(
    line_offset: usize,
    start_col: usize,
    rest: &str,
    out: &mut Vec<HighlightToken>,
) {
    let tokens = tokenize(rest);
    let mut cursor_in_rest = 0usize;
    for tok in tokens {
        if tok.is_empty() {
            continue;
        }
        if let Some(rel_pos) = rest[cursor_in_rest..].find(tok) {
            let tok_col = start_col + cursor_in_rest + rel_pos;
            if tok == "=" {
                push(out, line_offset, tok_col, 1, TokenKind::Operator);
            } else if let Some((k, v)) = tok.split_once('=') {
                let k_trim = k.trim();
                let v_trim = v.trim();
                if !k_trim.is_empty() {
                    let k_off = tok.find(k_trim).unwrap();
                    push(
                        out,
                        line_offset,
                        tok_col + k_off,
                        k_trim.len(),
                        TokenKind::Property,
                    );
                    let eq_off = tok.find('=').unwrap();
                    push(out, line_offset, tok_col + eq_off, 1, TokenKind::Operator);
                    if !v_trim.is_empty() {
                        let v_off = eq_off + 1 + v.find(v_trim).unwrap();
                        push(
                            out,
                            line_offset,
                            tok_col + v_off,
                            v_trim.len(),
                            classify_value(v_trim),
                        );
                    }
                } else if !v_trim.is_empty() {
                    let eq_off = tok.find('=').unwrap();
                    push(out, line_offset, tok_col + eq_off, 1, TokenKind::Operator);
                    let v_off = eq_off + 1 + v.find(v_trim).unwrap();
                    push(
                        out,
                        line_offset,
                        tok_col + v_off,
                        v_trim.len(),
                        classify_value(v_trim),
                    );
                }
            } else {
                push(out, line_offset, tok_col, tok.len(), TokenKind::Property);
            }
            cursor_in_rest += rel_pos + tok.len();
        }
    }
}

fn classify_value(v: &str) -> TokenKind {
    if is_quoted(v) || v.contains('{') || v.contains('}') {
        TokenKind::String
    } else if is_number_like(v) {
        TokenKind::Number
    } else {
        TokenKind::Type
    }
}

fn is_quoted(s: &str) -> bool {
    (s.starts_with('"') && s.ends_with('"') && s.len() >= 2)
        || (s.starts_with('\'') && s.ends_with('\'') && s.len() >= 2)
}

fn is_number_like(s: &str) -> bool {
    let t = s.trim();
    t.chars()
        .next()
        .is_some_and(|first| first.is_ascii_digit() || matches!(first, '.' | '+' | '-'))
}

fn find_from(haystack: &str, needle: &str, from: usize) -> Option<usize> {
    if needle.is_empty() || from > haystack.len() {
        return None;
    }
    haystack[from..].find(needle).map(|p| from + p)
}

fn find_case_insensitive(haystack: &str, needle: &str) -> Option<usize> {
    find_case_insensitive_from(haystack, needle, 0)
}

fn find_case_insensitive_from(haystack: &str, needle: &str, from: usize) -> Option<usize> {
    if needle.is_empty() || from > haystack.len() {
        return None;
    }
    // ASCII case-insensitive search preserving exact UTF-8 byte offsets.
    let hay = haystack.as_bytes();
    let ned = needle.as_bytes();
    if ned.len() > hay.len() - from {
        return None;
    }
    for i in from..=(hay.len() - ned.len()) {
        if hay[i..i + ned.len()].eq_ignore_ascii_case(ned) && haystack.is_char_boundary(i) {
            return Some(i);
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn slice_tokens<'a>(text: &'a str, kind: Option<DialectKind>) -> Vec<(&'a str, TokenKind)> {
        let tokens = highlight_tokens(text, kind);
        for pair in tokens.windows(2) {
            assert!(
                pair[0].end <= pair[1].start,
                "overlapping tokens: {:?} and {:?}",
                pair[0],
                pair[1]
            );
        }
        tokens
            .into_iter()
            .map(|t| (&text[t.start..t.end], t.kind))
            .collect()
    }

    #[test]
    fn spice_instance_subckt_and_comments() {
        let text =
            "* header comment\n.subckt inv a y w=1u\nM1 y a 0 0 nch w=1u l=0.1u $ inline\n.ends\n";
        let toks = slice_tokens(text, Some(DialectKind::Hspice));
        assert!(toks.contains(&("* header comment", TokenKind::Comment)));
        assert!(toks.contains(&(".subckt", TokenKind::Keyword)));
        assert!(toks.contains(&("inv", TokenKind::Type)));
        assert!(toks.contains(&("a", TokenKind::Variable)));
        assert!(toks.contains(&("y", TokenKind::Variable)));
        assert!(toks.contains(&("M1", TokenKind::Function)));
        assert!(toks.contains(&("nch", TokenKind::Type)));
        assert!(toks.contains(&("w", TokenKind::Property)));
        assert!(toks.contains(&("1u", TokenKind::Number)));
        assert!(toks.contains(&("$ inline", TokenKind::Comment)));
        assert!(toks.contains(&(".ends", TokenKind::Keyword)));
    }

    #[test]
    fn spectre_native_subckt_devices_and_analyses() {
        let text = "\
// spectre deck
include \"models.scs\" section=tt
inline subckt INV (A Y VDD VSS) w=1u
  parameters l=0.1u
  M1 (Y A VSS VSS) nch w=w l=l
ends INV
RunFast tran stop=20n
";
        let toks = slice_tokens(text, Some(DialectKind::Spectre));
        assert!(toks.contains(&("// spectre deck", TokenKind::Comment)));
        assert!(toks.contains(&("include", TokenKind::Keyword)));
        assert!(toks.contains(&("\"models.scs\"", TokenKind::String)));
        assert!(toks.contains(&("section", TokenKind::Property)));
        assert!(toks.contains(&("tt", TokenKind::Type)));
        assert!(toks.contains(&("inline", TokenKind::Keyword)));
        assert!(toks.contains(&("subckt", TokenKind::Keyword)));
        assert!(toks.contains(&("INV", TokenKind::Type)));
        assert!(toks.contains(&("A", TokenKind::Variable)));
        assert!(toks.contains(&("parameters", TokenKind::Keyword)));
        assert!(toks.contains(&("M1", TokenKind::Function)));
        assert!(toks.contains(&("ends", TokenKind::Keyword)));
        assert!(toks.contains(&("RunFast", TokenKind::Function)));
        assert!(toks.contains(&("tran", TokenKind::Keyword)));
        assert!(toks.contains(&("stop", TokenKind::Property)));
        assert!(toks.contains(&("20n", TokenKind::Number)));
    }

    #[test]
    fn ngspice_control_pre_osdi_and_bare_endc() {
        let text = ".control\npre_osdi \"models/bsim.osdi\" extra.osdi ; load\nwrdata out.dat v(out)\nendc\nR1 a b 1k\n";
        let toks = slice_tokens(text, Some(DialectKind::Ngspice));
        assert!(toks.contains(&(".control", TokenKind::Keyword)));
        assert!(toks.contains(&("pre_osdi", TokenKind::Keyword)));
        assert!(toks.contains(&("\"models/bsim.osdi\"", TokenKind::String)));
        assert!(toks.contains(&("extra.osdi", TokenKind::Type)));
        assert!(toks.contains(&("; load", TokenKind::Comment)));
        assert!(toks.contains(&("endc", TokenKind::Keyword)));
        assert!(toks.contains(&("R1", TokenKind::Function)));
        assert!(toks.contains(&("a", TokenKind::Variable)));
        assert!(toks.contains(&("1k", TokenKind::Number)));
    }

    #[test]
    fn utf8_multibyte_offsets_are_valid() {
        let text = "* café µm\n.param msg=\"αβ\" val=1u\nR1 n1 n2 10k ; µs\n";
        let toks = slice_tokens(text, Some(DialectKind::Ngspice));
        assert!(toks.contains(&("* café µm", TokenKind::Comment)));
        assert!(toks.contains(&("\"αβ\"", TokenKind::String)));
        assert!(toks.contains(&("1u", TokenKind::Number)));
        assert!(toks.contains(&("; µs", TokenKind::Comment)));
    }

    #[test]
    fn mixed_simulator_lang_sections() {
        let text =
            "simulator lang=spice\nR1 a b 1k\nsimulator lang=spectre\nM1 (d g s b) nch w=1u\n";
        let toks = slice_tokens(text, None);
        assert!(toks.contains(&("simulator", TokenKind::Keyword)));
        assert!(toks.contains(&("lang", TokenKind::Property)));
        assert!(toks.contains(&("spice", TokenKind::Type)));
        assert!(toks.contains(&("spectre", TokenKind::Type)));
        assert!(toks.contains(&("d", TokenKind::Variable)));
        assert!(toks.contains(&("nch", TokenKind::Type)));
    }
}

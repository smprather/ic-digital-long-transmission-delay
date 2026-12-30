//! Structural SPICE netlist reader: title, dialect, subcircuits, instances
//! and directives of one plain or gzipped SPICE-family file.
//!
//! This module contains no SPICE grammar. Tokenizing, continuations,
//! comments and dialect detection come from the local
//! `crates/spice-netlist-syntax` path crate (extracted from
//! `spice-netlist-ls`); this module only maps its statement tree onto
//! the owned model below. Hierarchy resolution,
//! `.include` following, expression evaluation and connectivity are
//! deliberately out of scope: values stay exactly as written.

use spice_netlist_syntax::detect::detect_dialect;
use spice_netlist_syntax::dialect::{DialectKind, dialect_from_str, get_dialect};
use spice_netlist_syntax::ir::{Directive, Instance, Param, Stmt, Subckt};
use spice_netlist_syntax::parser::{parse_str_spanned, physical_lines};
use std::io::Read;
use std::ops::Range;
use std::path::Path;
use std::sync::Arc;

use crate::Error;

mod references;
mod scan;
pub use references::{FileReference, ReferenceKind};
pub use scan::{DependencyScan, hash_bytes, hash_file, scan_dependencies};
pub use spice_netlist_syntax::highlight::{HighlightToken, TokenKind};

/// SPICE dialect of a netlist.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Dialect {
    /// HSPICE syntax (the detected default for most decks).
    Hspice,
    /// ngspice syntax.
    Ngspice,
    /// Native Spectre syntax.
    Spectre,
    /// LTspice syntax.
    Ltspice,
}

impl Dialect {
    /// Stable lowercase name: `"hspice"`, `"ngspice"`, `"spectre"`, or
    /// `"ltspice"`.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Hspice => "hspice",
            Self::Ngspice => "ngspice",
            Self::Spectre => "spectre",
            Self::Ltspice => "ltspice",
        }
    }

    /// Parse a dialect name, case-insensitively, including the shared
    /// parser's aliases (`hsp`, `ng`, `lt`, `specter`). `"auto"` is not a
    /// dialect; callers map it to `None` (detect).
    #[must_use]
    pub fn parse(value: &str) -> Option<Self> {
        dialect_from_str(value).map(Self::from_kind)
    }

    fn from_kind(kind: DialectKind) -> Self {
        match kind {
            DialectKind::Hspice => Self::Hspice,
            DialectKind::Ngspice => Self::Ngspice,
            DialectKind::Spectre => Self::Spectre,
            DialectKind::Ltspice => Self::Ltspice,
        }
    }

    fn to_kind(self) -> DialectKind {
        match self {
            Self::Hspice => DialectKind::Hspice,
            Self::Ngspice => DialectKind::Ngspice,
            Self::Spectre => DialectKind::Spectre,
            Self::Ltspice => DialectKind::Ltspice,
        }
    }
}

/// One parsed SPICE-family file: the structural placeholder model.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpiceFile {
    source: Arc<String>,
    /// BLAKE3 digest of the original input bytes, if parsed from a file.
    pub digest: Option<String>,
    /// First-line title, when the first content statement is not code.
    pub title: Option<String>,
    /// Dialect the file was parsed with (detected unless overridden).
    pub dialect: Dialect,
    /// Every `.subckt` declaration, in file order (duplicates kept).
    pub subckts: Vec<SubcktData>,
    /// Top-level instances only; subckt bodies live on [`SubcktData`].
    pub instances: Vec<InstanceData>,
    /// Top-level directives only (`.model`, `.include`, `.end`, ...).
    pub directives: Vec<DirectiveData>,
}

/// One `.subckt` declaration and its body statements.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SubcktData {
    /// Subcircuit name, as written.
    pub name: String,
    /// Port names, as written.
    pub ports: Vec<String>,
    /// Default parameters from the `.subckt` header (`name=value`).
    pub params: Vec<ParamData>,
    /// Instances directly in the body.
    pub instances: Vec<InstanceData>,
    /// Directives directly in the body (for example a nested `.model`).
    pub directives: Vec<DirectiveData>,
    /// Name carried by a mismatching `.ends <name>` line, when present.
    pub ends_name: Option<String>,
    /// 1-based first line of the closing `.ends` card, if present.
    pub ends_line: Option<usize>,
    /// 1-based line of the `.subckt` header.
    pub line: usize,
    /// 1-based final line of the block, including any `.ends` continuation.
    pub end_line: usize,
    source: SourceSlice,
}

/// One element/subcircuit instance card (`R1 ...`, `M1 ...`, `X1 ...`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InstanceData {
    /// Instance name, as written.
    pub name: String,
    /// Uppercased first letter of the name (`'?'` when not ASCII alphabetic).
    pub kind: char,
    /// Every token after the name and before the first `name=value`
    /// parameter, in order (all nodes plus the model/value token).
    pub positional: Vec<String>,
    /// Node tokens by the shared parser's per-element heuristic. Prefer
    /// [`Self::positional`] for the full card (five-terminal devices).
    pub nodes: Vec<String>,
    /// Model or value token, when the heuristic assigns one.
    pub model_or_value: Option<String>,
    /// `name=value` parameters, as written.
    pub params: Vec<ParamData>,
    /// 1-based line of the card's first physical line.
    pub line: usize,
    /// 1-based line of the card's last physical line.
    pub end_line: usize,
    source: SourceSlice,
}

/// One native Spectre statement or dot-card directive (`.model`, `.param`, `.include`, ...).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DirectiveData {
    /// Case-preserving label of a named Spectre statement (e.g. a tran analysis).
    pub label: Option<String>,
    /// Directive name without the dot, lowercased during conversion
    /// (the shared parser keeps the written case).
    pub name: String,
    /// Positional arguments, as written.
    pub args: Vec<String>,
    /// `name=value` parameters, as written.
    pub params: Vec<ParamData>,
    /// 1-based line of the directive's first physical line.
    pub line: usize,
    /// 1-based line of the directive's last physical line.
    pub end_line: usize,
    source: SourceSlice,
}

impl SpiceFile {
    /// Complete decoded input, including original line endings.
    pub fn source(&self) -> &str {
        self.source.as_str()
    }

    /// Sorted, non-overlapping syntax-highlighting spans (UTF-8 byte offsets
    /// into [`Self::source`]) using this file's resolved dialect.
    #[must_use]
    pub fn highlight_tokens(&self) -> Vec<HighlightToken> {
        highlight_tokens(self.source(), Some(self.dialect))
    }
}

/// Classify SPICE/Spectre source text into sorted, non-overlapping
/// syntax-highlighting spans (UTF-8 byte offsets into `text`).
///
/// When `dialect` is `None`, the fallback dialect is detected automatically.
/// `simulator lang=` headers switch dialect per section.
#[must_use]
pub fn highlight_tokens(text: &str, dialect: Option<Dialect>) -> Vec<HighlightToken> {
    spice_netlist_syntax::highlight::highlight_tokens(text, dialect.map(Dialect::to_kind))
}

impl SubcktData {
    /// Original subcircuit block, including any comments and line endings.
    pub fn source(&self) -> &str {
        self.source.as_str()
    }
}

impl InstanceData {
    /// Original instance card, including continuation lines and line endings.
    pub fn source(&self) -> &str {
        self.source.as_str()
    }
}

impl DirectiveData {
    /// Original directive, including continuation lines and line endings.
    pub fn source(&self) -> &str {
        self.source.as_str()
    }
}

#[derive(Clone)]
struct SourceSlice {
    text: Arc<String>,
    range: Range<usize>,
}

impl SourceSlice {
    fn as_str(&self) -> &str {
        &self.text[self.range.clone()]
    }
}

impl std::fmt::Debug for SourceSlice {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.range.fmt(f)
    }
}

impl PartialEq for SourceSlice {
    fn eq(&self, other: &Self) -> bool {
        self.as_str() == other.as_str()
    }
}

impl Eq for SourceSlice {}

/// One `name=value` parameter; both sides stay exactly as written.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParamData {
    /// Parameter name (the shared IR's `key`).
    pub name: String,
    /// Raw value text (never evaluated).
    pub value: String,
}

/// Parse one plain or gzipped SPICE-family file at `path`.
///
/// `dialect` overrides dialect detection when given. Text inputs go
/// through the shared input reader, so gzip is detected from the contents.
/// The entire text is decoded as Latin-1 if UTF-8 decoding fails.
pub fn parse(path: &Path, dialect: Option<Dialect>) -> Result<SpiceFile, Error> {
    let (mut reader, input) = crate::input::open_with_digest(path)?;
    let mut bytes = Vec::new();
    reader.read_to_end(&mut bytes)?;
    let text = String::from_utf8(bytes)
        .unwrap_or_else(|err| err.into_bytes().into_iter().map(char::from).collect());
    let dialect = path_dialect(path, dialect);
    let mut file = parse_owned(text, dialect)?;
    file.digest = Some(input.finish()?);
    Ok(file)
}

fn path_dialect(path: &Path, dialect: Option<Dialect>) -> Option<Dialect> {
    // Native .scs decks can start directly with an arbitrary instance.
    let stem = if path
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("gz"))
    {
        path.file_stem().map(Path::new).unwrap_or(path)
    } else {
        path
    };
    dialect.or_else(|| {
        stem.extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("scs"))
            .then_some(Dialect::Spectre)
    })
}

/// Parse SPICE-family text into the structural model.
///
/// Native Spectre decks can start with code. For SPICE, the first
/// content statement is treated as the title (as a simulator
/// treats line 1) unless its first physical line starts with `.`, `*`,
/// `//`, `+`, or `simulator lang`. `.control`/`.endc` and
/// `.protect`/`.unprotect` interiors are skipped (the boundary cards are
/// kept as directives), a top-level `.end` stops the file, and an
/// unterminated `.control`/`.protect` block is an error.
pub fn parse_text(text: &str, dialect: Option<Dialect>) -> Result<SpiceFile, Error> {
    parse_owned(text.to_owned(), dialect)
}

fn parse_owned(text: String, dialect: Option<Dialect>) -> Result<SpiceFile, Error> {
    let text = Arc::new(text);
    let kind = dialect.map_or_else(|| detect_dialect(&text), Dialect::to_kind);
    let (file, spans) = parse_str_spanned(&text, get_dialect(kind));
    let mut offsets = vec![0];
    for line in physical_lines(&text) {
        offsets.push(offsets.last().unwrap() + line.len());
    }
    let mut converter = Converter {
        cursor: SpanCursor {
            spans: &spans,
            pos: 0,
        },
        text: Arc::clone(&text),
        offsets,
        title_decided: dialect == Some(Dialect::Spectre),
        title: None,
    };
    let body = converter.convert_body(&file.stmts, true)?;
    Ok(SpiceFile {
        source: text,
        digest: None,
        title: converter.title,
        dialect: Dialect::from_kind(kind),
        subckts: body.subckts,
        instances: body.instances,
        directives: body.directives,
    })
}

#[derive(Default)]
struct Converted {
    subckts: Vec<SubcktData>,
    instances: Vec<InstanceData>,
    directives: Vec<DirectiveData>,
    /// Statements processed from the input slice (including skipped and
    /// title-consumed ones), for span draining after an early stop.
    consumed: usize,
}

/// Consumes 0-based physical line spans in the shared parser's emission
/// order: a subckt consumes its header span, its body spans, then its
/// `.ends` span (the `(usize::MAX, usize::MAX)` sentinel when EOF closed
/// it). Blank and comment lines occupy spans too.
struct SpanCursor<'a> {
    spans: &'a [(usize, usize)],
    pos: usize,
}

impl<'a> SpanCursor<'a> {
    fn peek(&self) -> Option<(usize, usize)> {
        self.spans.get(self.pos).copied()
    }

    fn next(&mut self) -> Option<(usize, usize)> {
        let span = self.peek();
        if span.is_some() {
            self.pos += 1;
        }
        span
    }
}

/// 1-based line for a span start; the EOF sentinel has no line.
fn span_line(span: Option<(usize, usize)>) -> usize {
    match span {
        Some((start, _)) if start != usize::MAX => start + 1,
        _ => 0,
    }
}

fn starts_with_ci(s: &str, prefix: &str) -> bool {
    s.as_bytes()
        .get(..prefix.len())
        .is_some_and(|head| head.eq_ignore_ascii_case(prefix.as_bytes()))
}

fn starts_with_keyword_ci(s: &str, keyword: &str) -> bool {
    starts_with_ci(s, keyword)
        && s[keyword.len()..]
            .chars()
            .next()
            .is_none_or(char::is_whitespace)
}

fn starts_with_inline_subckt_ci(s: &str) -> bool {
    starts_with_keyword_ci(s, "inline") && starts_with_keyword_ci(s[6..].trim_start(), "subckt")
}

/// A bare `endc` card (no positional or parameter arguments). Inline
/// comments normally stripped by the grammar are already gone; a `;` or `//`
/// attached directly to the keyword is treated as comment text too.
fn is_bare_endc_instance(inst: &Instance<'_>) -> bool {
    let name = inst.name.as_ref();
    let Some(head) = name.get(..4) else {
        return false;
    };
    if !head.eq_ignore_ascii_case("endc") {
        return false;
    }
    let rest = &name[4..];
    if rest.is_empty() {
        return inst.positional.is_empty() && inst.params.is_empty();
    }
    rest.starts_with("//") || rest.starts_with(';')
}

/// Consume the spans of a statement inside a skipped `.control` or
/// `.protect` block, recursing into subckt bodies so the cursor stays
/// aligned with the emission order.
fn skip_stmt(stmt: &Stmt<'_>, cursor: &mut SpanCursor<'_>) {
    match stmt {
        Stmt::Subckt(sub) => {
            cursor.next();
            for inner in &sub.body {
                skip_stmt(inner, cursor);
            }
            cursor.next();
        }
        _ => {
            cursor.next();
        }
    }
}

struct Converter<'a> {
    cursor: SpanCursor<'a>,
    text: Arc<String>,
    offsets: Vec<usize>,
    title_decided: bool,
    title: Option<String>,
}

impl Converter<'_> {
    fn source(&self, start: usize, end: usize) -> SourceSlice {
        SourceSlice {
            text: Arc::clone(&self.text),
            range: self.offsets[start]..self.offsets[end + 1],
        }
    }

    /// Decide the title from the first content statement. Returns `true`
    /// when that statement was consumed as the title (its span is eaten
    /// and no record is produced for it). Only meaningful at top level;
    /// blank and comment statements never reach here.
    fn try_take_title(&mut self) -> bool {
        if self.title_decided {
            return false;
        }
        self.title_decided = true;
        let Some((start, end)) = self.cursor.peek() else {
            return false;
        };
        if start == usize::MAX {
            return false;
        }
        let first = &self.text[self.offsets[start]..self.offsets[start + 1]];
        let trimmed = first.trim_start();
        let is_code = trimmed.starts_with('.')
            || trimmed.starts_with('*')
            || trimmed.starts_with("//")
            || trimmed.starts_with('+')
            || starts_with_ci(trimmed, "simulator lang")
            || starts_with_keyword_ci(trimmed, "subckt")
            || starts_with_inline_subckt_ci(trimmed)
            || starts_with_keyword_ci(trimmed, "parameters");
        if is_code {
            return false;
        }
        self.cursor.next();
        let mut parts: Vec<String> = Vec::new();
        for line in physical_lines(&self.text[self.offsets[start]..self.offsets[end + 1]]) {
            let text = line.trim();
            let text = text.strip_prefix('+').map_or(text, str::trim);
            if !text.is_empty() {
                parts.push(text.to_string());
            }
        }
        let title = parts.join(" ");
        self.title = if title.is_empty() { None } else { Some(title) };
        true
    }

    fn convert_body(&mut self, stmts: &[Stmt<'_>], top_level: bool) -> Result<Converted, Error> {
        self.convert_body_with_params(stmts, top_level, None)
    }

    fn convert_body_with_params(
        &mut self,
        stmts: &[Stmt<'_>],
        top_level: bool,
        mut body_params: Option<&mut Vec<ParamData>>,
    ) -> Result<Converted, Error> {
        let mut out = Converted::default();
        let mut skip_until: Option<&'static str> = None;
        for stmt in stmts {
            out.consumed += 1;
            if let Some(end_name) = skip_until {
                let closes =
                    matches!(stmt, Stmt::Directive(d) if d.name.eq_ignore_ascii_case(end_name));
                let closes_bare_endc = end_name == "endc"
                    && matches!(stmt, Stmt::Instance(inst) if is_bare_endc_instance(inst));
                if closes {
                    skip_until = None;
                } else if closes_bare_endc {
                    skip_until = None;
                    out.directives.push(self.take_bare_endc());
                    continue;
                } else if let Stmt::Subckt(sub) = stmt {
                    if self.skip_subckt_body(sub, end_name, top_level, &mut out)? {
                        skip_until = None;
                    }
                    continue;
                } else {
                    skip_stmt(stmt, &mut self.cursor);
                    continue;
                }
            }
            match stmt {
                Stmt::Blank | Stmt::Comment(_) | Stmt::Verbatim(_) => {
                    self.cursor.next();
                }
                Stmt::Instance(inst) => {
                    if top_level && inst.parenthesized_nodes {
                        self.title_decided = true;
                    }
                    if top_level && self.try_take_title() {
                        continue;
                    }
                    let (start, end) = self.cursor.next().unwrap();
                    if let Some(params_out) = body_params.as_deref_mut()
                        && inst.name.eq_ignore_ascii_case("parameters")
                    {
                        params_out.extend(convert_params(&inst.params));
                        continue;
                    }
                    if !is_non_record_instance(inst) {
                        out.instances.push(convert_instance(
                            inst,
                            start + 1,
                            end + 1,
                            self.source(start, end),
                        ));
                    }
                }
                Stmt::Directive(dir) => {
                    if top_level && dir.spectre_source.is_some() {
                        self.title_decided = true;
                    }
                    if top_level && self.try_take_title() {
                        continue;
                    }
                    if dir.spectre_source.is_some()
                        && dir.name == "parameters"
                        && let Some(params) = body_params.as_deref_mut()
                    {
                        params.extend(convert_params(&dir.params));
                        self.cursor.next();
                        continue;
                    }
                    out.directives.push(self.take_directive(dir));
                    if dir.name.eq_ignore_ascii_case("control") {
                        skip_until = Some("endc");
                    } else if dir.name.eq_ignore_ascii_case("protect") {
                        skip_until = Some("unprotect");
                    } else if top_level && dir.name.eq_ignore_ascii_case("end") {
                        break;
                    }
                }
                Stmt::Subckt(sub) => {
                    if top_level && self.try_take_title() {
                        continue;
                    }
                    if !top_level {
                        let line = span_line(self.cursor.peek());
                        return Err(Error::Message(format!(
                            "nested .subckt {} at line {line} is not supported by the structural SPICE reader",
                            sub.name
                        )));
                    }
                    out.subckts.push(self.convert_subckt(sub)?);
                }
            }
        }
        if let Some(end_name) = skip_until {
            let opener = if end_name == "endc" {
                "control"
            } else {
                "protect"
            };
            return Err(Error::Message(format!(
                "unterminated .{opener} block: no .{end_name} before end of input"
            )));
        }
        Ok(out)
    }

    /// Skip a subckt found inside a `.control`/`.protect` block,
    /// recovering when the block's closing card appears inside the
    /// (unterminated) subckt body: statements after the closer convert
    /// at the enclosing level, matching their source position. Returns
    /// whether the block closed. The subckt's spans (header, body,
    /// `.ends` or EOF sentinel) are consumed either way.
    fn skip_subckt_body(
        &mut self,
        sub: &Subckt<'_>,
        end_name: &str,
        top_level: bool,
        out: &mut Converted,
    ) -> Result<bool, Error> {
        self.cursor.next();
        let mut closed = false;
        let mut idx = 0;
        while idx < sub.body.len() {
            let stmt = &sub.body[idx];
            if closed {
                let rest = self.convert_body(&sub.body[idx..], top_level)?;
                let drained = idx + rest.consumed;
                out.instances.extend(rest.instances);
                out.directives.extend(rest.directives);
                out.subckts.extend(rest.subckts);
                for skipped in &sub.body[drained..] {
                    skip_stmt(skipped, &mut self.cursor);
                }
                break;
            }
            match stmt {
                Stmt::Directive(dir) if dir.name.eq_ignore_ascii_case(end_name) => {
                    out.directives.push(self.take_directive(dir));
                    closed = true;
                }
                Stmt::Instance(inst) if end_name == "endc" && is_bare_endc_instance(inst) => {
                    out.directives.push(self.take_bare_endc());
                    closed = true;
                }
                Stmt::Subckt(inner) => {
                    if self.skip_subckt_body(inner, end_name, top_level, out)? {
                        closed = true;
                    }
                }
                _ => skip_stmt(stmt, &mut self.cursor),
            }
            idx += 1;
        }
        self.cursor.next();
        Ok(closed)
    }

    fn convert_subckt(&mut self, sub: &Subckt<'_>) -> Result<SubcktData, Error> {
        let line = span_line(self.cursor.next());
        if sub.name.is_empty() {
            return Err(Error::Message(format!("empty .subckt name at line {line}")));
        }
        let mut params = convert_params(&sub.params);
        let body = self.convert_body_with_params(&sub.body, false, Some(&mut params))?;
        let (start, end) = self.cursor.next().unwrap();
        let (ends_line, end_line) = if start == usize::MAX {
            (None, self.offsets.len() - 1)
        } else {
            (Some(start + 1), end + 1)
        };
        Ok(SubcktData {
            name: sub.name.to_string(),
            ports: sub.ports.iter().map(|port| port.to_string()).collect(),
            params,
            instances: body.instances,
            directives: body.directives,
            ends_name: sub.ends_name.as_ref().map(|name| name.to_string()),
            ends_line,
            line,
            end_line,
            source: self.source(line - 1, end_line - 1),
        })
    }

    fn take_directive(&mut self, dir: &Directive<'_>) -> DirectiveData {
        let (start, end) = self.cursor.next().unwrap();
        DirectiveData {
            label: dir.label.as_deref().map(str::to_owned),
            name: dir.name.to_ascii_lowercase(),
            args: dir.args.iter().map(|arg| arg.to_string()).collect(),
            params: convert_params(&dir.params),
            line: start + 1,
            end_line: end + 1,
            source: self.source(start, end),
        }
    }

    fn take_bare_endc(&mut self) -> DirectiveData {
        let (start, end) = self.cursor.next().unwrap();
        let source = self.source(start, end);
        DirectiveData {
            label: None,
            name: "endc".to_string(),
            args: Vec::new(),
            params: Vec::new(),
            line: start + 1,
            end_line: end + 1,
            source,
        }
    }
}

/// Strip Spectre parenthesized-listing parens from a token list:
/// `(d g s b)` tokenizes as `(d`, `g`, `s`, `b)`, and `( d g s b )`
/// leaves bare `(`/`)` tokens. One leading `(` and the matching
/// trailing `)` are removed; tokens emptied that way drop out.
fn clean_paren_tokens(tokens: &[String]) -> Vec<String> {
    let mut out: Vec<String> = tokens.to_vec();
    if let Some(first) = out.iter().position(|token| token.starts_with('(')) {
        if let Some(stripped) = out[first].strip_prefix('(') {
            out[first] = stripped.to_string();
        }
        if let Some(last) = (first..out.len()).find(|&i| out[i].ends_with(')'))
            && let Some(stripped) = out[last].strip_suffix(')')
        {
            out[last] = stripped.to_string();
        }
        out.retain(|token| !token.is_empty());
    }
    out
}

fn convert_instance(
    inst: &Instance<'_>,
    line: usize,
    end_line: usize,
    source: SourceSlice,
) -> InstanceData {
    let had_paren_list = inst
        .positional
        .first()
        .is_some_and(|token| token.starts_with('('));
    InstanceData {
        name: inst.name.to_string(),
        kind: inst.name.chars().next().map_or('?', |c| {
            if c.is_ascii_alphabetic() {
                c.to_ascii_uppercase()
            } else {
                '?'
            }
        }),
        positional: clean_paren_tokens(
            &inst
                .positional
                .iter()
                .map(|token| token.to_string())
                .collect::<Vec<_>>(),
        ),
        nodes: clean_paren_tokens(
            &inst
                .nodes
                .iter()
                .map(|node| node.to_string())
                .collect::<Vec<_>>(),
        ),
        model_or_value: inst.model_or_value.as_ref().map(|model| {
            if had_paren_list {
                let stripped = model.strip_prefix('(').unwrap_or(model);
                stripped.strip_suffix(')').unwrap_or(stripped).to_string()
            } else {
                model.to_string()
            }
        }),
        params: convert_params(&inst.params),
        line,
        end_line,
        source,
    }
}

/// Normalize shared-parser params to `name=value` pairs.
///
/// Most parser paths already split on `=` (`split_args_params`), but the
/// general-device branch keeps every tail token as a valueless param
/// keyed by the whole token so its formatter round-trips. Re-tokenize
/// (valued params rejoin as `key=value`) and re-apply the parser's own
/// splitting rules, so the spaced spellings (`w = 1u`, `w= 1u`,
/// `w =1u`) merge the same way everywhere. Genuine valueless flags stay
/// valueless.
fn convert_params(params: &[Param<'_>]) -> Vec<ParamData> {
    let tokens: Vec<String> = params
        .iter()
        .map(|param| {
            if param.value.is_empty() {
                param.key.to_string()
            } else {
                format!("{}={}", param.key, param.value)
            }
        })
        .collect();
    let mut out: Vec<ParamData> = Vec::new();
    let mut i = 0;
    while i < tokens.len() {
        let tok = &tokens[i];
        if tok == "=" {
            if let Some(prev) = out.last_mut().filter(|prev| prev.value.is_empty())
                && i + 1 < tokens.len()
                && tokens[i + 1] != "="
            {
                prev.value = tokens[i + 1].clone();
                i += 2;
                continue;
            }
            i += 1;
            continue;
        }
        if let Some((name, value)) = tok.split_once('=') {
            if name.is_empty() {
                if let Some(prev) = out.last_mut().filter(|prev| prev.value.is_empty()) {
                    prev.value = value.to_string();
                } else {
                    out.push(ParamData {
                        name: String::new(),
                        value: value.to_string(),
                    });
                }
                i += 1;
                continue;
            }
            let mut value = value.to_string();
            if value.is_empty()
                && i + 1 < tokens.len()
                && tokens[i + 1] != "="
                && !tokens[i + 1].contains('=')
            {
                i += 1;
                value = tokens[i].clone();
            }
            out.push(ParamData {
                name: name.to_string(),
                value,
            });
            i += 1;
            continue;
        }
        out.push(ParamData {
            name: tok.clone(),
            value: String::new(),
        });
        i += 1;
    }
    out
}

/// Instances the shared parser produces for lines that are not netlist
/// cards in this model: `//` comment lines in dialects whose comment
/// rule is only `*`/`$`, orphan `+` continuations kept verbatim, and
/// `simulator lang=...` section headers (either spacing). Their spans
/// are consumed by the caller; they produce no record.
fn is_non_record_instance(inst: &Instance<'_>) -> bool {
    inst.name.starts_with("//")
        || inst.name == "+"
        || (inst.name.eq_ignore_ascii_case("simulator")
            && (inst
                .positional
                .first()
                .is_some_and(|token| starts_with_ci(token, "lang"))
                || inst
                    .params
                    .first()
                    .is_some_and(|param| starts_with_ci(&param.key, "lang"))))
}

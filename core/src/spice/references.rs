//! Direct file dependencies. Classification follows the referring statement,
//! independent of the filename extension or the existence of the target.
use super::{Dialect, ParamData, SpiceFile};
use spice_netlist_syntax::dialect::{Dialect as GrammarDialect, get_dialect};
use spice_netlist_syntax::ir::Stmt;
use spice_netlist_syntax::parser::{
    dependency_candidate, inline_comment_start, logical_line_spans, parse_logical_line, tokenize,
};
use spice_netlist_syntax::segments::{Section, segments};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReferenceKind {
    /// A deck or library that can contain further netlist statements.
    Netlist,
    /// Data input, such as a vector or waveform.
    Leaf,
    /// HDL can have its own preprocessor includes.
    Verilog,
    /// Directory affecting subsequent path lookup.
    Search,
}

impl ReferenceKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Netlist => "netlist",
            Self::Leaf => "leaf",
            Self::Verilog => "verilog",
            Self::Search => "search",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileReference {
    pub line: usize,
    pub kind: ReferenceKind,
    pub path: String,
    pub section: Option<String>,
}

fn unquote(value: &str) -> &str {
    for quote in ['"', '\''] {
        if let Some(inner) = value
            .strip_prefix(quote)
            .and_then(|s| s.strip_suffix(quote))
        {
            return inner;
        }
    }
    value
}

fn strip_inline_comment<'a>(code: &'a str, grammar: &dyn GrammarDialect) -> &'a str {
    inline_comment_start(code, grammar).map_or(code, |start| &code[..start])
}

/// Path arguments of a control-block `pre_osdi` command, after stripping any
/// inline comment. Returns `None` when the line is not a `pre_osdi` command.
pub(super) fn parse_control_pre_osdi(
    code: &str,
    grammar: &dyn GrammarDialect,
) -> Option<Vec<String>> {
    let code = strip_inline_comment(code, grammar);
    let tokens = tokenize(code);
    let (name, args) = tokens.split_first()?;
    let name = name.strip_prefix('.').unwrap_or(name);
    if !name.eq_ignore_ascii_case("pre_osdi") {
        return None;
    }
    Some(args.iter().map(|arg| (*arg).to_owned()).collect())
}

/// Whether the line is the bare ngspice control-block closer `endc`
/// (optionally with an inline comment), not `.endc` and not an argument card.
pub(super) fn is_bare_endc(code: &str, grammar: &dyn GrammarDialect) -> bool {
    let code = strip_inline_comment(code, grammar);
    let tokens = tokenize(code);
    let Some(first) = tokens.first() else {
        return false;
    };
    let Some(head) = first.get(..4) else {
        return false;
    };
    if !head.eq_ignore_ascii_case("endc") {
        return false;
    }
    let rest = &first[4..];
    if rest.is_empty() {
        return tokens.len() == 1;
    }
    rest.starts_with("//") || rest.starts_with(';')
}

impl SpiceFile {
    /// Collect direct references, including those inside subcircuits. Does
    /// not expand paths, choose a corner, evaluate conditions or open inputs.
    pub fn references(&self) -> Vec<FileReference> {
        let sections = segments(self.source(), self.dialect.to_kind());
        let dialect_at = |line: usize| {
            let index = sections.partition_point(|s| s.line_offset < line);
            index
                .checked_sub(1)
                .map_or(self.dialect, |i| Dialect::from_kind(sections[i].dialect))
        };
        let mut refs = Vec::new();
        for directive in self
            .directives
            .iter()
            .chain(self.subckts.iter().flat_map(|s| &s.directives))
        {
            directive_references(
                directive.line,
                dialect_at(directive.line),
                &directive.name,
                &directive.args,
                &directive.params,
                &mut refs,
            );
        }
        for instance in self
            .instances
            .iter()
            .chain(self.subckts.iter().flat_map(|s| &s.instances))
        {
            instance_references(
                instance.line,
                dialect_at(instance.line),
                instance.model_or_value.as_deref(),
                &instance.params,
                &mut refs,
            );
        }
        if self
            .directives
            .iter()
            .chain(self.subckts.iter().flat_map(|s| &s.directives))
            .any(|d| d.name == "control")
        {
            control_references(&sections, &mut refs);
        }
        refs.sort_by_key(|item| item.line);
        refs
    }
}

fn control_references(sections: &[Section<'_>], out: &mut Vec<FileReference>) {
    let mut skip: Option<&'static str> = None;
    'sections: for part in sections {
        let grammar = get_dialect(part.dialect);
        let active = Dialect::from_kind(part.dialect);
        for (start, _, code) in logical_line_spans(part.body, grammar.as_ref()) {
            let code = code.trim();
            if !dependency_candidate(code, grammar.as_ref()) {
                continue;
            }
            let line = part.line_offset + start + 1;
            if skip == Some("endc") {
                if is_bare_endc(code, grammar.as_ref()) {
                    skip = None;
                    continue;
                }
                if active == Dialect::Ngspice {
                    if let Some(args) = parse_control_pre_osdi(code, grammar.as_ref()) {
                        if !args.is_empty() {
                            directive_references(line, active, "pre_osdi", &args, &[], out);
                        }
                        continue;
                    }
                }
            }
            let Stmt::Directive(dir) = parse_logical_line(code, grammar.as_ref()) else {
                continue;
            };
            let name = dir.name.to_ascii_lowercase();
            if let Some(closer) = skip {
                if name == closer {
                    skip = None;
                }
                continue;
            }
            match name.as_str() {
                "end" => break 'sections,
                "control" => skip = Some("endc"),
                "protect" => skip = Some("unprotect"),
                _ => {}
            }
        }
    }
}

pub(super) fn directive_references(
    line: usize,
    dialect: Dialect,
    name: &str,
    args: &[String],
    params: &[ParamData],
    out: &mut Vec<FileReference>,
) {
    use ReferenceKind::*;
    let mut push = |kind, path: &str, section: Option<&String>| {
        out.push(FileReference {
            line,
            kind,
            path: unquote(path).to_owned(),
            section: section.map(|s| unquote(s).to_owned()),
        });
    };
    let first = args.first();
    match (dialect, name) {
        (Dialect::Spectre, "tran" | "dc" | "options") => {
            for param in params {
                if matches!(param.name.as_str(), "readic" | "readns") && !param.value.is_empty() {
                    push(Leaf, &param.value, None);
                }
            }
        }
        (Dialect::Spectre, "include") => {
            if let Some(path) = first {
                let section = params.iter().find(|p| p.name == "section");
                push(Netlist, path, section.map(|p| &p.value));
            }
        }
        (Dialect::Spectre, "ahdl_include" | "vlog_include") | (Dialect::Hspice, "hdl") => {
            if let Some(path) = first {
                push(Verilog, path, None);
            }
        }
        (Dialect::Spectre, "vec_include" | "dspf_include") | (Dialect::Hspice, "vec") => {
            if let Some(path) = first {
                push(Leaf, path, None);
            }
        }
        (Dialect::Ngspice, "model") => {
            // XSPICE may attach the parameter list to the type or its first
            // key. Only the documented data-source models consume these files.
            let model = args
                .get(1)
                .map(String::as_str)
                .or_else(|| params.first().map(|p| p.name.as_str()))
                .unwrap_or_default()
                .split('(')
                .next()
                .unwrap_or_default();
            let file_key = match model.to_ascii_lowercase().as_str() {
                "filesource" => "file",
                "d_source" => "input_file",
                "d_state" => "state_file",
                _ => return,
            };
            for param in params {
                let key = param.name.rsplit('(').next().unwrap_or_default();
                if key.eq_ignore_ascii_case(file_key) {
                    push(Leaf, param.value.trim_end_matches(')'), None);
                }
            }
        }
        (Dialect::Ngspice, "pre_osdi") => {
            for path in args {
                push(Leaf, path, None);
            }
        }
        (Dialect::Hspice, "option" | "options") => {
            for param in params {
                if param.name.eq_ignore_ascii_case("search") {
                    push(Search, &param.value, None);
                }
            }
        }
        (_, "inc" | "include") => {
            if let Some(path) = first {
                push(Netlist, path, None);
            }
        }
        (_, "lib") if args.len() >= 2 => push(Netlist, &args[0], args.get(1)),
        _ => {}
    }
}

pub(super) fn instance_references(
    line: usize,
    dialect: Dialect,
    master: Option<&str>,
    params: &[ParamData],
    out: &mut Vec<FileReference>,
) {
    if dialect != Dialect::Spectre || !matches!(master, Some("vsource" | "isource" | "nport")) {
        return;
    }
    for param in params {
        if param.name == "file" {
            out.push(FileReference {
                line,
                kind: ReferenceKind::Leaf,
                path: unquote(&param.value).to_owned(),
                section: None,
            });
        }
    }
}

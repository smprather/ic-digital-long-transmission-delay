//! Structural Spectre statements. Device names have no SPICE element prefix
//! semantics: the last positional field is the master, even with zero nodes.
use crate::ir::{Directive, Instance, Param, Stmt};
use std::borrow::Cow;

type Words<'a> = Vec<Cow<'a, str>>;

// Only split assignments and whitespace at the outer level. Leave quoted
// paths, vectors, calls, and parenthesized expressions intact.
fn tokens(line: &str) -> Vec<&str> {
    let mut fields = Vec::new();
    let mut start = 0;
    let mut quote = None;
    let mut depth = 0usize;
    let mut escaped = false;
    for (i, ch) in line.char_indices() {
        if escaped {
            escaped = false;
        } else if ch == '\\' {
            escaped = true;
        } else if let Some(q) = quote {
            if ch == q {
                quote = None;
            }
        } else if matches!(ch, '"' | '\'') {
            quote = Some(ch);
        } else if matches!(ch, '(' | '[') {
            // Spectre also allows a terminal list adjacent to its label.
            if ch == '(' && depth == 0 && fields.is_empty() && start < i {
                fields.push(&line[start..i]);
                start = i;
            }
            depth += 1;
        } else if matches!(ch, ')' | ']') {
            depth = depth.saturating_sub(1);
        } else if depth == 0 && (ch.is_whitespace() || ch == '=') {
            if start < i {
                fields.push(&line[start..i]);
            }
            if ch == '=' {
                fields.push("=");
            }
            start = i + ch.len_utf8();
        }
    }
    if start < line.len() {
        fields.push(&line[start..]);
    }
    fields
}

fn fields<'a>(tokens: &[&'a str]) -> (Words<'a>, Vec<Param<'a>>) {
    let mut args = Vec::new();
    let mut params = Vec::new();
    let mut rest = tokens;
    while let Some((&word, tail)) = rest.split_first() {
        if let ["=", value, more @ ..] = tail {
            params.push(Param {
                key: Cow::Borrowed(word),
                value: Cow::Borrowed(value),
            });
            rest = more;
        } else {
            args.push(Cow::Borrowed(word));
            rest = tail;
        }
    }
    (args, params)
}

fn node_list(token: &str) -> Option<Words<'_>> {
    let inner = token.strip_prefix('(')?.strip_suffix(')')?;
    Some(tokens(inner).into_iter().map(Cow::Borrowed).collect())
}

pub(super) fn ports_and_params(line: &str) -> (Words<'_>, Vec<Param<'_>>, bool) {
    let (ports, params) = fields(&tokens(line));
    if let [Cow::Borrowed(first)] = ports.as_slice()
        && let Some(nodes) = node_list(first)
    {
        return (nodes, params, true);
    }
    (ports, params, false)
}

// A named analysis/control has its keyword after the label and optional
// terminals. Check the keyword itself, never a substring of a model name.
fn named_statement(word: &str) -> bool {
    matches!(
        word,
        "ac" | "dc"
            | "tran"
            | "noise"
            | "xf"
            | "sp"
            | "stb"
            | "pz"
            | "sens"
            | "dcmatch"
            | "acmatch"
            | "pss"
            | "pac"
            | "pxf"
            | "pnoise"
            | "pstb"
            | "psp"
            | "qpss"
            | "qpac"
            | "qpnoise"
            | "qpxf"
            | "hb"
            | "hbac"
            | "hbnoise"
            | "hbxf"
            | "envlp"
            | "sweep"
            | "montecarlo"
            | "options"
            | "info"
            | "alter"
            | "altergroup"
            | "check"
            | "assert"
    )
}

/// Prefix filter for the dependency walker. Other native statement types
/// can contain file parameters on analyses and devices.
pub(crate) fn file_keyword(first: &str) -> bool {
    matches!(
        first,
        "include" | "ahdl_include" | "dspf_include" | "vlog_include" | "vec_include"
    )
}

fn statement_keyword(first: &str) -> bool {
    file_keyword(first)
        || matches!(
            first,
            "library"
                | "endlibrary"
                | "section"
                | "endsection"
                | "global"
                | "variables"
                | "parameters"
                | "model"
                | "save"
                | "ic"
                | "nodeset"
                | "statistics"
                | "process"
                | "mismatch"
                | "vary"
                | "correlate"
                | "if"
                | "else"
                | "real"
                | "return"
                | "}"
                | "{"
        )
}

pub(super) fn parse_statement<'a>(code: &'a str, inline_comment: Option<Cow<'a, str>>) -> Stmt<'a> {
    let words = tokens(code);
    let Some((&first, rest)) = words.split_first() else {
        return Stmt::Blank;
    };
    let has_ports = rest.first().is_some_and(|word| word.starts_with('('));
    let keyword = if statement_keyword(first) {
        Some(0)
    } else {
        let index = if has_ports { 2 } else { 1 };
        words
            .get(index)
            .filter(|word| named_statement(word))
            .map(|_| index)
    };
    if let Some(index) = keyword {
        let (mut args, params) = fields(&words[index + 1..]);
        if index == 2 {
            args.insert(0, Cow::Borrowed(words[1]));
        }
        return Stmt::Directive(Directive {
            name: Cow::Borrowed(words[index]),
            label: (index != 0).then_some(Cow::Borrowed(first)),
            spectre_source: Some(Cow::Borrowed(code)),
            args,
            params,
            inline_comment,
        });
    }

    let (mut positional, params) = fields(rest);
    let master = positional.pop();
    let nodes = match positional.as_slice() {
        [Cow::Borrowed(list)] => node_list(list),
        _ => None,
    };
    let parenthesized_nodes = nodes.is_some();
    let nodes = nodes.unwrap_or(positional);
    let positional = nodes.iter().chain(&master).cloned().collect();
    Stmt::Instance(Instance {
        name: Cow::Borrowed(first),
        positional,
        nodes,
        parenthesized_nodes,
        model_or_value: master,
        params,
        inline_comment,
    })
}

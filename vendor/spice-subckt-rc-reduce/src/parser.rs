use crate::value::{format_netlist_value, format_value, parse_value, uses_milli_suffix};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, BufRead, BufReader, BufWriter, Write};
use std::path::Path;

#[derive(Clone, Debug, PartialEq)]
pub struct Element {
    pub name: String,
    pub element_type: String,
    pub nodes: Vec<String>,
    pub value: Option<f64>,
    pub model: String,
    pub params: BTreeMap<String, String>,
    pub raw_line: String,
}

impl Element {
    /// True for comment and blank lines kept so the output preserves them.
    pub fn is_text_only(&self) -> bool {
        self.element_type.is_empty()
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Subcircuit {
    pub name: String,
    pub ports: Vec<String>,
    pub elements: Vec<Element>,
    pub raw_params: String,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct SpiceFile {
    pub subcircuits: Vec<Subcircuit>,
    pub header_lines: Vec<String>,
    pub trailer_lines: Vec<String>,
    /// Top-level lines between subcircuits, keyed by the number preceding them.
    pub interstitial_lines: BTreeMap<usize, Vec<String>>,
    /// Non-fatal problems found while parsing, for the caller to report.
    pub warnings: Vec<String>,
    /// Negative R/C values found in the input and rewritten. Never silent:
    /// simulators disagree on how to treat negative passives, and they are
    /// almost always an extraction artifact rather than intent.
    pub negatives: Vec<NegativeValue>,
}

impl SpiceFile {
    pub fn global_nodes(&self) -> impl Iterator<Item = &str> {
        self.header_lines
            .iter()
            .chain(self.interstitial_lines.values().flatten())
            .chain(&self.trailer_lines)
            .flat_map(|line| directive_global_nodes(line))
    }
}

/// A negative passive that was rewritten on the way in.
#[derive(Clone, Debug, PartialEq)]
pub struct NegativeValue {
    pub name: String,
    pub element_type: String,
    pub original: f64,
    pub action: NegativeAction,
}

/// What was done about a negative passive.
///
/// A negative resistance keeps its magnitude: the sign is the artifact, the
/// magnitude is the series resistance the extractor computed, and keeping the
/// element preserves the node it sits between. Shorting it out instead would
/// merge those nodes, which can silently join two device terminals.
///
/// A negative capacitance is commented out rather than given a value. These
/// come from over-subtraction when an extractor decomposes coupling, so the
/// physical value is at or near zero — but the original line stays in the file
/// as a comment, so the artifact is still visible where it occurred.
#[derive(Clone, Debug, PartialEq)]
pub enum NegativeAction {
    Magnitude(f64),
    CommentedOut,
}

impl NegativeValue {
    pub fn describe(&self) -> String {
        match self.action {
            NegativeAction::Magnitude(value) => format!(
                "{} = {} replaced with its magnitude, now {}",
                self.name,
                format_value(self.original),
                format_value(value)
            ),
            NegativeAction::CommentedOut => format!(
                "{} = {} commented out of the netlist",
                self.name,
                format_value(self.original)
            ),
        }
    }
}

/// Comments a line out, keeping the original text visible in the output.
fn comment_out(line: &str, reason: &str) -> String {
    format!("* {reason}: {line}")
}

#[derive(Clone, Debug, PartialEq)]
pub struct RcParseResult {
    pub value: f64,
    pub model: String,
    pub params: BTreeMap<String, String>,
}

pub fn join_continuation_lines(lines: &[String]) -> Vec<String> {
    join_continuations(lines.iter().cloned().map(Ok))
        .map(Result::unwrap)
        .collect()
}

/// Folds `+` continuation lines with one physical line of lookahead.
fn join_continuations(
    lines: impl Iterator<Item = io::Result<String>>,
) -> impl Iterator<Item = io::Result<String>> {
    let mut lines = lines.peekable();
    std::iter::from_fn(move || {
        let mut line = match lines.next()? {
            Ok(line) => line,
            Err(err) => return Some(Err(err)),
        };
        while let Some(Ok(next)) = lines.next_if(|line| {
            line.as_ref()
                .is_ok_and(|line| line.trim_start().starts_with('+'))
        }) {
            line.push(' ');
            line.push_str(next.trim_start()[1..].trim());
        }
        Some(Ok(line))
    })
}

pub fn extract_rc_info(etype: &str, tokens: &[String]) -> Option<RcParseResult> {
    parse_rc_info(etype, tokens.iter().skip(3).map(String::as_str)).map(|(info, _)| info)
}

fn parse_rc_info<'a>(
    etype: &str,
    tokens: impl Iterator<Item = &'a str>,
) -> Option<(RcParseResult, &'a str)> {
    let mut tokens = tokens.peekable();
    let mut model = None;
    let mut literal = None;
    let mut params = BTreeMap::new();
    while let Some(token) = tokens.next() {
        if starts_inline_comment(token) {
            break;
        }
        let (key, val) = if let Some(pair) = token.split_once('=') {
            pair
        } else if tokens.peek().is_some_and(|token| token.starts_with('=')) {
            (token, &tokens.next()?[1..])
        } else {
            if literal.is_none() && parse_value(token).is_ok() {
                literal = Some(token);
            } else if model.is_none() {
                model = Some(token);
            } else {
                return None;
            }
            continue;
        };
        let val = if val.is_empty() { tokens.next()? } else { val };
        if key.eq_ignore_ascii_case(etype) {
            literal = Some(val);
        } else {
            params.insert(key.to_string(), val.to_string());
        }
    }

    let literal = literal?;
    Some((
        RcParseResult {
            value: parse_value(literal).ok()?,
            model: model.unwrap_or_default().to_string(),
            params,
        },
        literal,
    ))
}

pub fn parse_file(path: impl AsRef<Path>) -> Result<SpiceFile, String> {
    let path = path.as_ref();
    let file = fs::File::open(path).map_err(|err| format!("{}: {err}", path.display()))?;
    let lines = join_continuations(BufReader::new(file).lines());

    let mut spice_file = SpiceFile::default();
    let mut current_subckt: Option<Subcircuit> = None;

    for line in lines {
        let line = line.map_err(|err| format!("{}: {err}", path.display()))?;
        let stripped = line.trim();

        if stripped.is_empty() || stripped.starts_with('*') {
            match current_subckt.as_mut() {
                // Comments and blank lines inside a subcircuit are carried
                // through as text-only elements so they survive rewriting.
                Some(subckt) => subckt.elements.push(text_only_element(&line)),
                None => push_outside_line(&mut spice_file, line),
            }
            continue;
        }

        let keyword = stripped.split_whitespace().next().unwrap_or_default();
        if keyword.eq_ignore_ascii_case(".SUBCKT") {
            let tokens: Vec<String> = stripped.split_whitespace().map(str::to_string).collect();
            if tokens.len() < 2 {
                spice_file
                    .warnings
                    .push(format!("ignoring malformed .SUBCKT line: {stripped}"));
                continue;
            }
            if let Some(unterminated) = current_subckt.take() {
                spice_file.warnings.push(format!(
                    "subcircuit {} has no .ENDS; closing it at the next .SUBCKT",
                    unterminated.name
                ));
                spice_file.subcircuits.push(unterminated);
            }
            let boundary = pin_list_end(tokens[2..].iter().map(String::as_str)) + 2;
            let ports = tokens[2..boundary].to_vec();
            let raw_params = tokens[boundary..].join(" ");
            current_subckt = Some(Subcircuit {
                name: tokens[1].clone(),
                ports,
                elements: Vec::new(),
                raw_params,
            });
            continue;
        }

        if keyword.eq_ignore_ascii_case(".ENDS") {
            match current_subckt.take() {
                Some(subckt) => spice_file.subcircuits.push(subckt),
                None => spice_file
                    .warnings
                    .push(format!("ignoring .ENDS outside a subcircuit: {stripped}")),
            }
            continue;
        }

        match current_subckt.as_mut() {
            Some(subckt) => {
                let (element, warning, negative) = parse_element(stripped);
                subckt.elements.push(element);
                spice_file.warnings.extend(warning);
                spice_file.negatives.extend(negative);
            }
            None => push_outside_line(&mut spice_file, line),
        }
    }

    // A subcircuit left open at EOF is kept rather than silently dropped.
    if let Some(unterminated) = current_subckt.take() {
        spice_file.warnings.push(format!(
            "subcircuit {} has no .ENDS; closing it at end of file",
            unterminated.name
        ));
        spice_file.subcircuits.push(unterminated);
    }

    spice_file.trailer_lines = spice_file
        .interstitial_lines
        .remove(&spice_file.subcircuits.len())
        .unwrap_or_default();
    Ok(spice_file)
}

fn push_outside_line(spice_file: &mut SpiceFile, line: String) {
    if spice_file.subcircuits.is_empty() {
        spice_file.header_lines.push(line);
    } else {
        spice_file
            .interstitial_lines
            .entry(spice_file.subcircuits.len())
            .or_default()
            .push(line);
    }
}

pub(crate) fn text_only_element(line: &str) -> Element {
    Element {
        name: String::new(),
        element_type: String::new(),
        nodes: Vec::new(),
        value: None,
        model: String::new(),
        params: BTreeMap::new(),
        raw_line: line.to_string(),
    }
}

/// Streams the netlist out. A large PEX file holds hundreds of thousands of
/// lines, so nothing is buffered whole a second time.
pub fn write_file(spice_file: &SpiceFile, path: impl AsRef<Path>) -> Result<(), String> {
    let path = path.as_ref();
    let file = fs::File::create(path).map_err(|err| format!("{}: {err}", path.display()))?;
    let mut out = BufWriter::new(file);

    write_to(spice_file, &mut out).map_err(|err| format!("{}: {err}", path.display()))?;
    out.flush()
        .map_err(|err| format!("{}: {err}", path.display()))
}

pub fn write_to(spice_file: &SpiceFile, out: &mut impl Write) -> io::Result<()> {
    for line in &spice_file.header_lines {
        writeln!(out, "{line}")?;
    }

    for (index, subckt) in spice_file.subcircuits.iter().enumerate() {
        if let Some(lines) = spice_file.interstitial_lines.get(&index) {
            for line in lines {
                writeln!(out, "{line}")?;
            }
        }
        write!(out, ".SUBCKT {}", subckt.name)?;
        for port in &subckt.ports {
            write!(out, " {port}")?;
        }
        if !subckt.raw_params.is_empty() {
            write!(out, " {}", subckt.raw_params)?;
        }
        writeln!(out)?;

        for elem in &subckt.elements {
            if matches!(elem.element_type.as_str(), "R" | "C")
                && let Some(value) = elem.value
            {
                if raw_rc_line_matches(elem, value) {
                    writeln!(out, "{}", elem.raw_line)?;
                    continue;
                }
                write!(out, "{} {} {}", elem.name, elem.nodes[0], elem.nodes[1])?;
                if elem.model.is_empty() {
                    write!(out, " {}", format_netlist_value(value))?;
                } else {
                    write!(
                        out,
                        " {} {}={}",
                        elem.model,
                        elem.element_type,
                        format_netlist_value(value)
                    )?;
                }
                for (key, val) in &elem.params {
                    write!(out, " {key}={val}")?;
                }
                writeln!(out)?;
            } else {
                writeln!(out, "{}", elem.raw_line)?;
            }
        }

        writeln!(out, ".ENDS {}", subckt.name)?;
    }

    for line in &spice_file.trailer_lines {
        writeln!(out, "{line}")?;
    }

    Ok(())
}

fn raw_rc_line_matches(elem: &Element, value: f64) -> bool {
    let mut tokens = elem.raw_line.split_whitespace();
    tokens.next() == Some(&elem.name)
        && elem.nodes.len() == 2
        && tokens.next() == Some(&elem.nodes[0])
        && tokens.next() == Some(&elem.nodes[1])
        && parse_rc_info(&elem.element_type, tokens).is_some_and(|(raw, literal)| {
            !uses_milli_suffix(literal)
                && raw.value == value
                && raw.model == elem.model
                && raw.params == elem.params
        })
}

/// Parses one element line, also returning a warning when an R or C looks like
/// it should have a value but none could be read. Such an element is treated as
/// a passthrough, which silently blocks reduction, so the caller must say so.
fn parse_element(line: &str) -> (Element, Option<String>, Option<NegativeValue>) {
    let stripped = line.trim();
    if stripped.is_empty() {
        return (text_only_element(line), None, None);
    }

    let tokens: Vec<String> = stripped.split_whitespace().map(str::to_string).collect();
    let name = tokens[0].clone();
    let etype = name
        .chars()
        .next()
        .map(|ch| ch.to_ascii_uppercase().to_string())
        .unwrap_or_default();

    if matches!(etype.as_str(), "R" | "C") && tokens.len() >= 4 {
        let node_a = tokens[1].clone();
        let node_b = tokens[2].clone();
        if let Some(info) = extract_rc_info(&etype, &tokens).filter(|info| info.value.is_finite()) {
            // A negative capacitance is dropped rather than valued: the line is
            // commented out so the artifact stays visible where it occurred.
            if info.value < 0.0 && etype == "C" {
                let negative = NegativeValue {
                    name,
                    element_type: etype,
                    original: info.value,
                    action: NegativeAction::CommentedOut,
                };
                let line = comment_out(stripped, "negative capacitance removed");
                return (text_only_element(&line), None, Some(negative));
            }

            let value = if info.value < 0.0 {
                info.value.abs()
            } else {
                info.value
            };
            let negative = (value != info.value).then(|| NegativeValue {
                name: name.clone(),
                element_type: etype.clone(),
                original: info.value,
                action: NegativeAction::Magnitude(value),
            });
            return (
                Element {
                    name,
                    element_type: etype,
                    nodes: vec![node_a, node_b],
                    value: Some(value),
                    model: info.model,
                    params: info.params,
                    raw_line: stripped.to_string(),
                },
                None,
                negative,
            );
        }
        let warning = format!(
            "{name}: no {etype} value found, keeping the line unchanged and protecting its nodes"
        );
        let mut nodes = vec![node_a, node_b];
        append_voltage_nodes(&mut nodes, stripped);
        return (
            Element {
                name,
                element_type: etype,
                nodes,
                value: None,
                model: String::new(),
                params: BTreeMap::new(),
                raw_line: stripped.to_string(),
            },
            Some(warning),
            None,
        );
    }

    let mut nodes = if name.starts_with('.') {
        directive_global_nodes(stripped)
            .map(str::to_string)
            .collect()
    } else if etype == "X" {
        parse_x_nodes(&tokens)
    } else if etype == "Q"
        && tokens.get(5).is_some_and(|token| {
            !starts_parameters(token)
                && !token.eq_ignore_ascii_case("off")
                && !token.starts_with([';', '$', '{', '\''])
                && !token.starts_with("//")
                && parse_value(token).is_err()
        })
    {
        // An optional fourth terminal precedes the model. The token beyond
        // it is usually the model name or, without a substrate, a parameter.
        tokens[1..=4].to_vec()
    } else {
        match element_node_count(&etype) {
            Some(count) if tokens.len() > count => tokens[1..1 + count].to_vec(),
            // Unknown or truncated element: protect every leading token that is
            // not a `key=value` param. Over-protecting costs some reduction;
            // under-protecting leaves dangling node references in the output.
            _ => leading_non_param_tokens(&tokens),
        }
    };
    append_voltage_nodes(&mut nodes, stripped);

    (
        Element {
            name,
            element_type: etype,
            nodes,
            value: None,
            model: String::new(),
            params: BTreeMap::new(),
            raw_line: stripped.to_string(),
        },
        None,
        None,
    )
}

fn directive_global_nodes(line: &str) -> impl Iterator<Item = &str> {
    let mut tokens = line.split_whitespace();
    let is_global = tokens
        .next()
        .is_some_and(|token| token.eq_ignore_ascii_case(".global"));
    tokens.take_while(move |token| is_global && !starts_inline_comment(token))
}

/// Includes voltage probes in behavioral sources and directives in node
/// protection. SPICE also uses the differential form `V(positive, negative)`.
fn append_voltage_nodes(nodes: &mut Vec<String>, line: &str) {
    for arguments in probe_arguments(line, b'v') {
        for node in arguments.split(',').map(str::trim) {
            if !node.is_empty()
                && !node.contains(['(', ')'])
                && node.split_whitespace().count() == 1
                && !nodes.iter().any(|known| known.eq_ignore_ascii_case(node))
            {
                nodes.push(node.to_string());
            }
        }
    }
}

pub(crate) fn probe_arguments(line: &str, operator: u8) -> impl Iterator<Item = &str> {
    let bytes = line.as_bytes();
    bytes.iter().enumerate().filter_map(move |(index, &byte)| {
        if !byte.eq_ignore_ascii_case(&operator)
            || index.checked_sub(1).is_some_and(|prev| {
                bytes[prev].is_ascii_alphanumeric() || matches!(bytes[prev], b'_' | b'.' | b'$')
            })
        {
            return None;
        }
        let rest = line[index + 1..].trim_start().strip_prefix('(')?;
        rest.split_once(')').map(|(arguments, _)| arguments)
    })
}

pub(crate) fn passive_probe_names(line: &str) -> impl Iterator<Item = &str> {
    probe_arguments(line, b'i')
        .map(str::trim)
        .chain(line.split('@').skip(1).filter_map(|tail| {
            let (name, _) = tail.split_once('[')?;
            (!name.is_empty() && !name.contains(char::is_whitespace)).then_some(name)
        }))
}

fn starts_parameters(token: &str) -> bool {
    token.contains('=') || token.eq_ignore_ascii_case("PARAMS:")
}

fn starts_inline_comment(token: &str) -> bool {
    token.starts_with([';', '$']) || token.starts_with("//")
}

fn pin_list_end<'a>(tokens: impl Iterator<Item = &'a str>) -> usize {
    let mut count = 0usize;
    for token in tokens {
        if token.starts_with('=') {
            return count.saturating_sub(1);
        }
        if starts_parameters(token) || starts_inline_comment(token) {
            break;
        }
        count += 1;
    }
    count
}

fn leading_non_param_tokens(tokens: &[String]) -> Vec<String> {
    let tokens = &tokens[1..];
    tokens[..pin_list_end(tokens.iter().map(String::as_str))].to_vec()
}

/// Nodes of an `X` subcircuit instance: every token before the params, minus
/// the trailing subcircuit name.
fn parse_x_nodes(tokens: &[String]) -> Vec<String> {
    let rest = &tokens[1..];
    rest[..pin_list_end(rest.iter().map(String::as_str)).saturating_sub(1)].to_vec()
}

pub(crate) fn instance_pin_count(line: &str) -> usize {
    pin_list_end(line.split_whitespace().skip(1)).saturating_sub(1)
}

pub(crate) fn element_node_count(etype: &str) -> Option<usize> {
    match etype {
        "M" => Some(4),
        "Q" => Some(3),
        "D" => Some(2),
        "J" => Some(3),
        "Z" => Some(3),
        "L" => Some(2),
        "V" => Some(2),
        "I" => Some(2),
        "E" => Some(4),
        "F" => Some(2),
        "G" => Some(4),
        "H" => Some(2),
        "B" => Some(2),
        "S" => Some(4),
        "W" => Some(2),
        "T" => Some(4),
        "O" => Some(4),
        // Mutual inductance couples two inductors by name, not by node.
        "K" => Some(0),
        _ => None,
    }
}

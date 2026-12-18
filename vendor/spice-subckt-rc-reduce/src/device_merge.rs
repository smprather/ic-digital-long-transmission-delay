use crate::parser::{Element, Subcircuit, passive_probe_names};
use crate::ports::fet_body_node;
use crate::value::{format_netlist_value, parse_value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

const JUNCTION_KEYS: [&str; 4] = ["ad", "as", "pd", "ps"];

/// Keys that retain exact meaning under a drain/source terminal swap once the
/// paired D/S parameters below are exchanged.
const SYMMETRIC_FET_PARAMS: &[&str] = &[
    "ad",
    "as",
    "pd",
    "ps",
    "nrd",
    "nrs",
    "sa",
    "sb",
    "sd",
    "sca",
    "scb",
    "scc",
    "sc",
    "w",
    "l",
    "nfin",
    "nf",
    "ng",
    "m",
    "mult",
    "xl",
    "xw",
    "ld",
    "wd",
    "rgeo",
    "geomod",
    "ngcon",
    "rgatemod",
    "rbodymod",
    "rbpb",
    "rbpd",
    "rbps",
    "rbdb",
    "rbsb",
    "nqsmod",
    "acnqsmod",
    "swgeo",
    "swgatemod",
    "swjunasy",
    "swrgeo",
    "delvto",
    "mulu0",
    "mulua",
    "dtemp",
    "temp",
    "trise",
    "dta",
];

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
enum ParamKeyValue {
    Numeric(String),
    Raw(String),
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
enum JunctionKey {
    Absent,
    PositiveNumeric,
    Exact(ParamKeyValue),
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
struct GroupKey {
    element_type: String,
    model_lower: String,
    nodes_lower: [String; 4],
    other_params: BTreeMap<String, ParamKeyValue>,
    junction_keys: [JunctionKey; 4],
}

#[derive(Clone, Debug)]
struct ParamEntry {
    key: String,
    key_lower: String,
    val: String,
}

#[derive(Clone, Debug)]
struct Candidate {
    index: usize,
    nodes: [String; 4],
    model: String,
    params: Vec<ParamEntry>,
    m: f64,
    pos_junctions: [Option<f64>; 4],
    key: GroupKey,
}

/// Merges parallel, identical 4-terminal MOSFETs (`M` or FET `X` wrappers) into
/// a single instance with accumulated multiplicity `m`.
///
/// Safety rules:
/// - Never folds instances into `nf` or `ng` (always accumulates `m` cleanly).
/// - Canonicalizes drain/source pin order (`D <-> S`, swapping `ad<->as`,
///   `pd<->ps`, `nrd<->nrs`, `sa<->sb`) ONLY when all parameter keys belong to a
///   known symmetric/swappable FET parameter set; devices with unfamiliar
///   parameters keep their original `(D, S)` orientation.
/// - Weighted-averages explicit positive `ad`/`as`/`pd`/`ps` across merged
///   fingers without mixing omitted, zero, or expression-valued junctions.
/// - Never merges devices whose current is probed by name (`I(name)`), or lines
///   with `PARAMS:`, bare positional tokens, inline comments, or non-numeric `m`.
pub fn merge_parallel_devices(subckt: &Subcircuit, extra_fet_models: &BTreeSet<String>) -> Subcircuit {
    let observed = observed_devices(&subckt.elements);
    let extra_lower: BTreeSet<String> = extra_fet_models
        .iter()
        .map(|name| name.to_ascii_lowercase())
        .collect();

    let mut groups: HashMap<GroupKey, Vec<Candidate>> = HashMap::new();
    let mut element_group: Vec<Option<GroupKey>> = vec![None; subckt.elements.len()];

    for (index, elem) in subckt.elements.iter().enumerate() {
        let Some(candidate) = analyze_candidate(index, elem, &observed, &extra_lower) else {
            continue;
        };
        let key = candidate.key.clone();
        element_group[index] = Some(key.clone());
        groups.entry(key).or_default().push(candidate);
    }

    let mut merged_at: HashMap<usize, Element> = HashMap::new();
    let mut absorbed: Vec<bool> = vec![false; subckt.elements.len()];

    for group in groups.into_values() {
        if group.len() < 2 {
            continue;
        }
        let first_idx = group[0].index;
        for member in &group[1..] {
            absorbed[member.index] = true;
        }
        merged_at.insert(first_idx, build_merged_element(&subckt.elements[first_idx], &group));
    }

    let mut elements = Vec::with_capacity(subckt.elements.len());
    for (index, elem) in subckt.elements.iter().enumerate() {
        if absorbed[index] {
            continue;
        }
        if let Some(merged) = merged_at.remove(&index) {
            elements.push(merged);
        } else {
            elements.push(elem.clone());
        }
    }

    Subcircuit {
        name: subckt.name.clone(),
        ports: subckt.ports.clone(),
        elements,
        raw_params: subckt.raw_params.clone(),
    }
}

fn observed_devices(elements: &[Element]) -> BTreeSet<String> {
    let mut observed = BTreeSet::new();
    for elem in elements {
        if elem.is_text_only() {
            continue;
        }
        for name in passive_probe_names(&elem.raw_line) {
            observed.insert(name.trim().to_ascii_lowercase());
        }
    }
    observed
}

struct ParsedDeviceLine {
    model: String,
    params: Vec<ParamEntry>,
}

fn has_param(params: &[ParamEntry], target_lower: &str) -> bool {
    params.iter().any(|entry| entry.key_lower == target_lower)
}

fn analyze_candidate(
    index: usize,
    elem: &Element,
    observed: &BTreeSet<String>,
    extra_lower: &BTreeSet<String>,
) -> Option<Candidate> {
    if elem.is_text_only()
        || !matches!(elem.element_type.as_str(), "M" | "X")
        || elem.nodes.len() != 4
    {
        return None;
    }
    if observed.contains(&elem.name.to_ascii_lowercase()) {
        return None;
    }
    if elem.raw_line.trim().is_empty() {
        return None;
    }

    let parsed = parse_device_line(&elem.raw_line, &elem.nodes)?;
    let is_fet = elem.element_type == "M"
        || fet_body_node(elem, extra_lower).is_some()
        || (has_param(&parsed.params, "l")
            && (has_param(&parsed.params, "w") || has_param(&parsed.params, "nfin")));
    if !is_fet {
        return None;
    }

    let model = parsed.model;
    let mut params = parsed.params;
    let mut nodes: [String; 4] = [
        elem.nodes[0].clone(),
        elem.nodes[1].clone(),
        elem.nodes[2].clone(),
        elem.nodes[3].clone(),
    ];

    let can_flip_ds = params
        .iter()
        .all(|entry| SYMMETRIC_FET_PARAMS.contains(&entry.key_lower.as_str()));

    if can_flip_ds && nodes[2].to_ascii_lowercase() < nodes[0].to_ascii_lowercase() {
        nodes.swap(0, 2);
        for entry in &mut params {
            if let Some(swapped) = swap_ds_key(&entry.key_lower) {
                entry.key = preserve_key_case(&entry.key, swapped);
                entry.key_lower = swapped.to_string();
            }
        }
    }

    let mut m_val = 1.0f64;
    let mut other_params = BTreeMap::new();
    let mut junction_raw: [Option<String>; 4] = [None, None, None, None];

    for entry in &params {
        if entry.key_lower == "m" {
            let parsed = parse_value(&entry.val).ok()?;
            if !parsed.is_finite() || parsed <= 0.0 {
                return None;
            }
            m_val = parsed;
            continue;
        }
        if let Some(j_idx) = JUNCTION_KEYS
            .iter()
            .position(|&name| name == entry.key_lower)
        {
            junction_raw[j_idx] = Some(entry.val.clone());
            continue;
        }
        other_params.insert(entry.key_lower.clone(), normalize_param_value(&entry.val));
    }

    let mut junction_keys = [
        JunctionKey::Absent,
        JunctionKey::Absent,
        JunctionKey::Absent,
        JunctionKey::Absent,
    ];
    let mut pos_junctions = [None; 4];

    for i in 0..4 {
        if let Some(val) = &junction_raw[i] {
            if let Ok(parsed) = parse_value(val)
                && parsed.is_finite()
                && parsed > 0.0
            {
                junction_keys[i] = JunctionKey::PositiveNumeric;
                pos_junctions[i] = Some(parsed);
            } else {
                junction_keys[i] = JunctionKey::Exact(normalize_param_value(val));
            }
        }
    }

    let key = GroupKey {
        element_type: elem.element_type.clone(),
        model_lower: model.to_ascii_lowercase(),
        nodes_lower: [
            nodes[0].to_ascii_lowercase(),
            nodes[1].to_ascii_lowercase(),
            nodes[2].to_ascii_lowercase(),
            nodes[3].to_ascii_lowercase(),
        ],
        other_params,
        junction_keys,
    };

    Some(Candidate {
        index,
        nodes,
        model,
        params,
        m: m_val,
        pos_junctions,
        key,
    })
}

fn parse_device_line(raw_line: &str, expected_nodes: &[String]) -> Option<ParsedDeviceLine> {
    let tokens = tokenize_spice_line(raw_line)?;
    if tokens.len() < 6 || expected_nodes.len() != 4 {
        return None;
    }
    if !tokens[1..5]
        .iter()
        .zip(expected_nodes.iter())
        .all(|(tok, node)| tok.eq_ignore_ascii_case(node))
    {
        return None;
    }
    let model = &tokens[5];
    if model.contains('=') || model.eq_ignore_ascii_case("params:") {
        return None;
    }

    let coalesced = coalesce_equals_tokens(&tokens[6..]);
    let mut seen = BTreeSet::new();
    let mut entries = Vec::with_capacity(coalesced.len());

    for token in coalesced {
        if token.eq_ignore_ascii_case("params:") {
            return None;
        }
        let (raw_key, raw_val) = token.split_once('=')?;
        let key = raw_key.trim();
        let val = raw_val.trim();
        if key.is_empty()
            || val.is_empty()
            || key.contains('{')
            || key.contains('\'')
            || key.contains('"')
        {
            return None;
        }
        let key_lower = key.to_ascii_lowercase();
        if !seen.insert(key_lower.clone()) {
            return None;
        }
        entries.push(ParamEntry {
            key: key.to_string(),
            key_lower,
            val: val.to_string(),
        });
    }

    Some(ParsedDeviceLine {
        model: model.clone(),
        params: entries,
    })
}

fn tokenize_spice_line(line: &str) -> Option<Vec<String>> {
    let mut tokens = Vec::new();
    let mut current = String::new();
    let mut brace_depth = 0usize;
    let mut quote: Option<char> = None;

    for ch in line.chars() {
        if let Some(q) = quote {
            current.push(ch);
            if ch == q {
                quote = None;
            }
            continue;
        }

        match ch {
            '\'' | '"' => {
                quote = Some(ch);
                current.push(ch);
            }
            '{' => {
                brace_depth += 1;
                current.push(ch);
            }
            '}' => {
                brace_depth = brace_depth.checked_sub(1)?;
                current.push(ch);
            }
            '$' | ';' if brace_depth == 0 => {
                return None;
            }
            c if c.is_ascii_whitespace() && brace_depth == 0 => {
                if !current.is_empty() {
                    tokens.push(std::mem::take(&mut current));
                }
            }
            _ => current.push(ch),
        }
    }

    if quote.is_some() || brace_depth != 0 {
        return None;
    }
    if !current.is_empty() {
        tokens.push(current);
    }
    Some(tokens)
}

fn coalesce_equals_tokens(tokens: &[String]) -> Vec<String> {
    let mut result: Vec<String> = Vec::with_capacity(tokens.len());
    let mut i = 0;
    while i < tokens.len() {
        let tok = &tokens[i];
        if tok == "=" && !result.is_empty() && i + 1 < tokens.len() {
            let last = result.last_mut().expect("checked non-empty");
            last.push('=');
            last.push_str(&tokens[i + 1]);
            i += 2;
            continue;
        }
        if tok.ends_with('=') && tok.len() > 1 && i + 1 < tokens.len() {
            let mut combined = tok.clone();
            combined.push_str(&tokens[i + 1]);
            result.push(combined);
            i += 2;
            continue;
        }
        if tok.starts_with('=') && tok.len() > 1 && !result.is_empty() {
            result.last_mut().expect("checked non-empty").push_str(tok);
            i += 1;
            continue;
        }
        result.push(tok.clone());
        i += 1;
    }
    result
}

fn swap_ds_key(key_lower: &str) -> Option<&'static str> {
    match key_lower {
        "ad" => Some("as"),
        "as" => Some("ad"),
        "pd" => Some("ps"),
        "ps" => Some("pd"),
        "nrd" => Some("nrs"),
        "nrs" => Some("nrd"),
        "sa" => Some("sb"),
        "sb" => Some("sa"),
        _ => None,
    }
}

fn preserve_key_case(orig: &str, replacement_lower: &str) -> String {
    if orig.chars().any(|c| c.is_ascii_uppercase())
        && !orig.chars().any(|c| c.is_ascii_lowercase())
    {
        replacement_lower.to_ascii_uppercase()
    } else {
        replacement_lower.to_string()
    }
}

fn normalize_param_value(raw: &str) -> ParamKeyValue {
    let trimmed = raw.trim();
    if let Ok(value) = parse_value(trimmed)
        && value.is_finite()
    {
        let clean = if value == 0.0 { 0.0 } else { value };
        return ParamKeyValue::Numeric(format!("{clean:.12e}"));
    }
    ParamKeyValue::Raw(trimmed.to_string())
}

fn build_merged_element(original: &Element, group: &[Candidate]) -> Element {
    let survivor = &group[0];
    let total_m: f64 = group.iter().map(|c| c.m).sum();

    let mut avg_junctions: [Option<String>; 4] = [None, None, None, None];
    for j_idx in 0..4 {
        if survivor.key.junction_keys[j_idx] == JunctionKey::PositiveNumeric {
            let weighted: f64 = group
                .iter()
                .map(|c| {
                    c.m * c.pos_junctions[j_idx]
                        .expect("PositiveNumeric guarantees numeric value")
                })
                .sum();
            avg_junctions[j_idx] = Some(format_netlist_value(weighted / total_m));
        }
    }

    let m_formatted = format_multiplicity(total_m);
    let mut emitted_m = false;
    let mut ordered_params: Vec<(String, String)> = Vec::with_capacity(survivor.params.len() + 1);
    let mut params_map = BTreeMap::new();

    for entry in &survivor.params {
        let new_val = if entry.key_lower == "m" {
            emitted_m = true;
            m_formatted.clone()
        } else if let Some(j_idx) = JUNCTION_KEYS
            .iter()
            .position(|&name| name == entry.key_lower)
            && let Some(avg) = &avg_junctions[j_idx]
        {
            avg.clone()
        } else {
            entry.val.clone()
        };
        ordered_params.push((entry.key.clone(), new_val.clone()));
        params_map.insert(entry.key.clone(), new_val);
    }

    if !emitted_m {
        ordered_params.push(("m".to_string(), m_formatted.clone()));
        params_map.insert("m".to_string(), m_formatted);
    }

    let mut line = format!(
        "{} {} {} {} {} {}",
        original.name,
        survivor.nodes[0],
        survivor.nodes[1],
        survivor.nodes[2],
        survivor.nodes[3],
        survivor.model
    );
    for (key, val) in &ordered_params {
        line.push(' ');
        line.push_str(key);
        line.push('=');
        line.push_str(val);
    }

    Element {
        name: original.name.clone(),
        element_type: original.element_type.clone(),
        nodes: survivor.nodes.to_vec(),
        value: original.value,
        model: survivor.model.clone(),
        params: params_map,
        raw_line: line,
    }
}

fn format_multiplicity(total_m: f64) -> String {
    let rounded = total_m.round();
    if rounded >= 1.0
        && rounded <= 1e15
        && (total_m - rounded).abs() <= 1e-12 * total_m.max(1.0)
    {
        format!("{}", rounded as u64)
    } else {
        format_netlist_value(total_m)
    }
}

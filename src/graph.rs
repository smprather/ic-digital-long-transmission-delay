use crate::parser::{Element, Subcircuit, passive_probe_names};
use std::collections::{BTreeMap, BTreeSet};

pub const DEFAULT_GROUND_NAMES: &[&str] = &["0", "GND", "gnd", "Gnd", "VSS", "vss", "Vss"];

#[derive(Clone, Debug, PartialEq)]
pub struct RcElement {
    pub name: String,
    pub etype: String,
    pub value: f64,
    pub node_a: String,
    pub node_b: String,
    pub model: String,
    pub params: BTreeMap<String, String>,
}

impl RcElement {
    pub fn new(name: &str, etype: &str, value: f64, node_a: &str, node_b: &str) -> Self {
        Self {
            name: name.to_string(),
            etype: etype.to_string(),
            value,
            node_a: node_a.to_string(),
            node_b: node_b.to_string(),
            model: String::new(),
            params: BTreeMap::new(),
        }
    }

    pub fn with_model_params(
        name: &str,
        etype: &str,
        value: f64,
        node_a: &str,
        node_b: &str,
        model: &str,
        params: BTreeMap<String, String>,
    ) -> Self {
        Self {
            name: name.to_string(),
            etype: etype.to_string(),
            value,
            node_a: node_a.to_string(),
            node_b: node_b.to_string(),
            model: model.to_string(),
            params,
        }
    }
}

#[derive(Clone, Debug)]
pub struct RcGraph {
    pub nodes: BTreeSet<String>,
    pub port_nodes: BTreeSet<String>,
    ground_names: BTreeSet<String>,
    pub ground_nodes: BTreeSet<String>,
    pub elements: BTreeMap<String, RcElement>,
    pub adjacency: BTreeMap<String, BTreeSet<String>>,
    pub passthrough_elements: Vec<Element>,
    sensed_passives: BTreeSet<String>,
    used_names: BTreeSet<String>,
    name_counter: usize,
}

impl RcGraph {
    pub fn new(port_nodes: Vec<String>, ground_names: Option<BTreeSet<String>>) -> Self {
        Self {
            nodes: BTreeSet::new(),
            port_nodes: port_nodes.into_iter().collect(),
            ground_names: ground_names
                .unwrap_or_else(default_ground_set)
                .into_iter()
                .map(|node| node.to_ascii_lowercase())
                .collect(),
            ground_nodes: BTreeSet::new(),
            elements: BTreeMap::new(),
            adjacency: BTreeMap::new(),
            passthrough_elements: Vec::new(),
            sensed_passives: BTreeSet::new(),
            used_names: BTreeSet::new(),
            name_counter: 0,
        }
    }

    pub fn ensure_node(&mut self, node: &str) {
        if self.nodes.insert(node.to_string()) {
            self.adjacency.insert(node.to_string(), BTreeSet::new());
            if self.ground_names.contains(&node.to_ascii_lowercase()) {
                self.ground_nodes.insert(node.to_string());
            }
        }
    }

    pub fn add_element(&mut self, elem: RcElement) {
        self.used_names.insert(elem.name.to_ascii_lowercase());
        self.ensure_node(&elem.node_a);
        self.ensure_node(&elem.node_b);
        self.adjacency
            .entry(elem.node_a.clone())
            .or_default()
            .insert(elem.name.clone());
        self.adjacency
            .entry(elem.node_b.clone())
            .or_default()
            .insert(elem.name.clone());
        self.elements.insert(elem.name.clone(), elem);
    }

    pub fn remove_element(&mut self, name: &str) -> Option<RcElement> {
        let elem = self.elements.remove(name)?;
        if let Some(adj) = self.adjacency.get_mut(&elem.node_a) {
            adj.remove(name);
        }
        if let Some(adj) = self.adjacency.get_mut(&elem.node_b) {
            adj.remove(name);
        }
        Some(elem)
    }

    pub fn neighbors(&self, node: &str) -> BTreeSet<String> {
        let mut result = BTreeSet::new();
        for name in self.adjacency.get(node).into_iter().flatten() {
            let Some(elem) = self.elements.get(name) else {
                continue;
            };
            let other = if elem.node_a == node {
                &elem.node_b
            } else {
                &elem.node_a
            };
            result.insert(other.clone());
        }
        result
    }

    pub fn degree(&self, node: &str) -> usize {
        self.adjacency.get(node).map(BTreeSet::len).unwrap_or(0)
    }

    /// Borrowed view of the elements incident to a node. Callers that only read
    /// values should use this rather than the cloning variants below: an
    /// `RcElement` owns four strings and a param map, so cloning one per
    /// incident element per visit dominates the reduction loop.
    pub fn iter_elements_at(&self, node: &str) -> impl Iterator<Item = &RcElement> {
        self.adjacency
            .get(node)
            .into_iter()
            .flatten()
            .filter_map(|name| self.elements.get(name))
    }

    pub fn iter_of_type_at<'a>(
        &'a self,
        node: &str,
        etype: &'a str,
    ) -> impl Iterator<Item = &'a RcElement> {
        self.iter_elements_at(node)
            .filter(move |elem| elem.etype == etype)
    }

    pub fn elements_at(&self, node: &str) -> Vec<RcElement> {
        self.iter_elements_at(node).cloned().collect()
    }

    pub fn resistors_at(&self, node: &str) -> Vec<RcElement> {
        self.iter_of_type_at(node, "R").cloned().collect()
    }

    pub fn capacitors_at(&self, node: &str) -> Vec<RcElement> {
        self.iter_of_type_at(node, "C").cloned().collect()
    }

    pub fn total_capacitance_at(&self, node: &str) -> f64 {
        self.iter_of_type_at(node, "C").map(|elem| elem.value).sum()
    }

    pub fn is_internal(&self, node: &str) -> bool {
        !self.port_nodes.contains(node) && !self.ground_nodes.contains(node)
    }

    pub fn is_ground(&self, node: &str) -> bool {
        self.ground_nodes.contains(node)
    }

    /// The net that redistributed capacitance is tied to. Prefers SPICE's
    /// global ground `0` when it is in play, otherwise the first known ground
    /// net, so a design using only `VSS` never gains a phantom `0` net.
    pub fn ground_reference(&self) -> Option<&str> {
        if self.ground_nodes.contains("0") {
            return Some("0");
        }
        self.ground_nodes.first().map(String::as_str)
    }

    pub fn new_name(&mut self, prefix: &str) -> String {
        loop {
            self.name_counter += 1;
            let name = format!("{prefix}red_{:04}", self.name_counter);
            if self.used_names.insert(name.to_ascii_lowercase()) {
                return name;
            }
        }
    }

    /// Elements joining two nodes. Scans whichever endpoint has fewer incident
    /// elements: a ground net carries an edge to nearly every node, so scanning
    /// it once per neighbour would make callers quadratic in the net count.
    pub fn elements_between(&self, node_a: &str, node_b: &str) -> Vec<RcElement> {
        let scan = if self.degree(node_a) <= self.degree(node_b) {
            node_a
        } else {
            node_b
        };

        self.adjacency
            .get(scan)
            .into_iter()
            .flatten()
            .filter_map(|name| self.elements.get(name))
            .filter(|elem| {
                (elem.node_a == node_a && elem.node_b == node_b)
                    || (elem.node_a == node_b && elem.node_b == node_a)
            })
            .cloned()
            .collect()
    }
}

pub fn default_ground_set() -> BTreeSet<String> {
    DEFAULT_GROUND_NAMES
        .iter()
        .map(|name| (*name).to_string())
        .collect()
}

pub fn merge_params(elements: &[RcElement], weights: &[f64]) -> (String, BTreeMap<String, String>) {
    let models: BTreeSet<String> = elements
        .iter()
        .filter(|elem| !elem.model.is_empty())
        .map(|elem| elem.model.clone())
        .collect();
    let model = if models.len() == 1 {
        models.iter().next().cloned().unwrap_or_default()
    } else {
        String::new()
    };

    let all_keys: BTreeSet<String> = elements
        .iter()
        .flat_map(|elem| elem.params.keys().cloned())
        .collect();

    if all_keys.is_empty() {
        return (model, BTreeMap::new());
    }

    let weight_total: f64 = weights.iter().sum();
    if weight_total <= 0.0 {
        return (model, BTreeMap::new());
    }

    let mut params = BTreeMap::new();
    for key in all_keys {
        let mut weighted_sum = 0.0;
        let mut valid = true;
        for (elem, weight) in elements.iter().zip(weights.iter()) {
            if let Some(value) = elem.params.get(&key) {
                match value.parse::<f64>() {
                    Ok(parsed) => weighted_sum += parsed * weight,
                    Err(_) => {
                        valid = false;
                        break;
                    }
                }
            }
        }
        if valid {
            params.insert(key, format_general(weighted_sum / weight_total, 6));
        }
    }

    (model, params)
}

fn format_general(value: f64, significant_digits: i32) -> String {
    if value == 0.0 {
        return "0".to_string();
    }

    let abs_value = value.abs();
    let exponent = abs_value.log10().floor() as i32;
    if exponent < -4 || exponent >= significant_digits {
        let precision = (significant_digits - 1).max(0) as usize;
        let formatted = format!("{value:.precision$e}");
        let (mantissa, exponent_part) = formatted
            .split_once('e')
            .expect("scientific format contains exponent");
        let exponent_value = exponent_part
            .parse::<i32>()
            .expect("scientific exponent is integer");
        let sign = if exponent_value < 0 { '-' } else { '+' };
        format!(
            "{}e{}{:02}",
            trim_float(mantissa.to_string()),
            sign,
            exponent_value.abs()
        )
    } else {
        let decimals = (significant_digits - exponent - 1).max(0) as usize;
        trim_float(format!("{value:.decimals$}"))
    }
}

fn trim_float(mut value: String) -> String {
    if value.contains('.') {
        while value.ends_with('0') {
            value.pop();
        }
        if value.ends_with('.') {
            value.pop();
        }
    }
    value
}

pub fn from_subcircuit(subckt: &Subcircuit, ground_names: Option<BTreeSet<String>>) -> RcGraph {
    let mut spellings = BTreeMap::new();
    let ports: Vec<_> = subckt
        .ports
        .iter()
        .map(|port| canonical_node(&mut spellings, port))
        .collect();
    let mut graph = RcGraph::new(ports.clone(), ground_names);
    graph.sensed_passives = subckt
        .elements
        .iter()
        .filter(|element| !element.is_text_only())
        .flat_map(|element| passive_probe_names(&element.raw_line))
        .map(|name| name.trim().to_ascii_lowercase())
        .collect();
    for port in &ports {
        graph.ensure_node(port);
    }

    for elem in &subckt.elements {
        // Comments and blank lines are carried by the subcircuit, not the graph.
        if elem.is_text_only() {
            continue;
        }
        graph.used_names.insert(elem.name.to_ascii_lowercase());

        if matches!(elem.element_type.as_str(), "R" | "C")
            && let Some(value) = elem.value
            && !graph
                .sensed_passives
                .contains(&elem.name.to_ascii_lowercase())
        {
            graph.add_element(RcElement {
                name: elem.name.clone(),
                etype: elem.element_type.clone(),
                value,
                node_a: canonical_node(&mut spellings, &elem.nodes[0]),
                node_b: canonical_node(&mut spellings, &elem.nodes[1]),
                model: elem.model.clone(),
                params: elem.params.clone(),
            });
            continue;
        }

        graph.passthrough_elements.push(elem.clone());
        for node in &elem.nodes {
            let node = canonical_node(&mut spellings, node);
            graph.ensure_node(&node);
            graph.port_nodes.insert(node);
        }
    }

    graph
}

fn canonical_node<'a>(spellings: &mut BTreeMap<String, &'a str>, node: &'a str) -> String {
    spellings
        .entry(node.to_ascii_lowercase())
        .or_insert(node)
        .to_string()
}

/// Rebuilds a subcircuit, keeping the original line order so a reduced netlist
/// diffs cleanly against its source. Surviving elements stay put with updated
/// values, eliminated ones drop out, and elements the reduction created are
/// appended.
pub fn to_subcircuit(graph: &RcGraph, original: &Subcircuit) -> Subcircuit {
    let mut elements = Vec::new();
    let mut emitted: BTreeSet<&str> = BTreeSet::new();

    for elem in &original.elements {
        let is_rc = matches!(elem.element_type.as_str(), "R" | "C") && elem.value.is_some();
        if !is_rc
            || graph
                .sensed_passives
                .contains(&elem.name.to_ascii_lowercase())
        {
            elements.push(elem.clone());
            continue;
        }
        if let Some(reduced) = graph.elements.get(&elem.name) {
            emitted.insert(elem.name.as_str());
            if elem.value == Some(reduced.value)
                && elem.model == reduced.model
                && elem.params == reduced.params
                && elem.nodes[0].eq_ignore_ascii_case(&reduced.node_a)
                && elem.nodes[1].eq_ignore_ascii_case(&reduced.node_b)
            {
                elements.push(elem.clone());
            } else {
                elements.push(to_element(reduced));
            }
        }
    }

    for elem in graph.elements.values() {
        if !emitted.contains(elem.name.as_str()) {
            elements.push(to_element(elem));
        }
    }

    Subcircuit {
        name: original.name.clone(),
        ports: original.ports.clone(),
        elements,
        raw_params: original.raw_params.clone(),
    }
}

fn to_element(elem: &RcElement) -> Element {
    Element {
        name: elem.name.clone(),
        element_type: elem.etype.clone(),
        nodes: vec![elem.node_a.clone(), elem.node_b.clone()],
        value: Some(elem.value),
        model: elem.model.clone(),
        params: elem.params.clone(),
        raw_line: String::new(),
    }
}

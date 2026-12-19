use crate::parser::{Element, Subcircuit};
use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap};

pub const DEFAULT_BODY_MAX_RESISTANCE: f64 = 2_500.0;

/// Bounded resistor paths from declared ports, computed once per port on demand.
pub struct ResistorShorts {
    ports: BTreeSet<String>,
    boundaries: BTreeSet<String>,
    neighbors: BTreeMap<String, Vec<(String, f64)>>,
    paths: BTreeMap<String, BTreeMap<String, f64>>,
    max_resistance: f64,
    extra_fet_models: BTreeSet<String>,
}

impl ResistorShorts {
    pub fn new(subckt: &Subcircuit) -> Self {
        Self::with_options(
            subckt,
            DEFAULT_BODY_MAX_RESISTANCE,
            &BTreeSet::new(),
            &BTreeSet::new(),
        )
    }

    pub fn with_options(
        subckt: &Subcircuit,
        max_resistance: f64,
        extra_fet_models: &BTreeSet<String>,
        globals: &BTreeSet<String>,
    ) -> Self {
        let mut neighbors: BTreeMap<String, Vec<(String, f64)>> = BTreeMap::new();
        for element in &subckt.elements {
            if element.element_type != "R"
                || !element.model.is_empty()
                || !element.params.is_empty()
            {
                continue;
            }
            let (Some(resistance), [left, right]) = (element.value, element.nodes.as_slice())
            else {
                continue;
            };
            if !resistance.is_finite() || resistance < 0.0 || resistance > max_resistance {
                continue;
            }
            let left = left.to_ascii_lowercase();
            let right = right.to_ascii_lowercase();
            neighbors
                .entry(left.clone())
                .or_default()
                .push((right.clone(), resistance));
            neighbors.entry(right).or_default().push((left, resistance));
        }
        let ports: BTreeSet<_> = subckt
            .ports
            .iter()
            .map(|port| port.to_ascii_lowercase())
            .collect();
        let boundaries = ports
            .iter()
            .cloned()
            .chain(globals.iter().map(|node| node.to_ascii_lowercase()))
            .chain(
                subckt
                    .elements
                    .iter()
                    .filter(|element| element.name.eq_ignore_ascii_case(".global"))
                    .flat_map(|element| element.nodes.iter().map(|node| node.to_ascii_lowercase())),
            )
            .chain(["0".to_string()])
            .collect();
        Self {
            ports,
            boundaries,
            neighbors,
            paths: BTreeMap::new(),
            max_resistance,
            extra_fet_models: extra_fet_models
                .iter()
                .map(|model| model.to_ascii_lowercase())
                .collect(),
        }
    }

    pub fn body_connected_ports(&mut self, subckt: &Subcircuit) -> BTreeSet<String> {
        let bodies: BTreeSet<String> = subckt
            .elements
            .iter()
            .filter_map(|element| fet_body_node(element, &self.extra_fet_models))
            .map(str::to_ascii_lowercase)
            .collect();
        if bodies.is_empty() {
            return BTreeSet::new();
        }
        subckt
            .ports
            .iter()
            .filter(|port| {
                self.paths_from(&port.to_ascii_lowercase())
                    .keys()
                    .any(|node| bodies.contains(node))
            })
            .cloned()
            .collect()
    }

    /// Returns a port only when the body has a local path to a single candidate.
    pub fn port_shorted_to(&mut self, node: &str, candidates: &BTreeSet<String>) -> Option<String> {
        let (port, _) = self.body_target(node, candidates);
        port
    }

    fn body_target(
        &mut self,
        node: &str,
        candidates: &BTreeSet<String>,
    ) -> (Option<String>, &'static str) {
        let node = node.to_ascii_lowercase();
        if self.boundaries.contains(&node) {
            return (None, "already-boundary");
        }

        let mut matched = None;
        for candidate in candidates {
            let port = candidate.to_ascii_lowercase();
            if self.ports.contains(&port) && self.paths_from(&port).contains_key(&node) {
                if matched.is_some() {
                    return (None, "ambiguous-rail");
                }
                matched = Some(candidate.clone());
            }
        }
        let status = if matched.is_some() {
            "tied"
        } else {
            "no-local-rail"
        };
        (matched, status)
    }

    fn paths_from(&mut self, port: &str) -> &BTreeMap<String, f64> {
        self.paths.entry(port.to_string()).or_insert_with(|| {
            let mut best = BTreeMap::from([(port.to_string(), 0.0)]);
            let mut queue = BinaryHeap::from([PathEntry(0.0, port.to_string())]);
            while let Some(PathEntry(distance, node)) = queue.pop() {
                if distance > best[&node] {
                    continue;
                }
                for (next, resistance) in self.neighbors.get(&node).into_iter().flatten() {
                    // Another boundary pin cannot be a shortcut to the body.
                    if self.boundaries.contains(next) {
                        continue;
                    }
                    let distance = distance + resistance;
                    if distance <= self.max_resistance
                        && best.get(next).is_none_or(|prior| distance < *prior)
                    {
                        best.insert(next.clone(), distance);
                        queue.push(PathEntry(distance, next.clone()));
                    }
                }
            }
            best
        })
    }
}

struct PathEntry(f64, String);

impl Eq for PathEntry {}

impl PartialEq for PathEntry {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Ord for PathEntry {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .0
            .total_cmp(&self.0)
            .then_with(|| self.1.cmp(&other.1))
    }
}

impl PartialOrd for PathEntry {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

pub fn detect_body_connected_ports(subckt: &Subcircuit) -> BTreeSet<String> {
    ResistorShorts::new(subckt).body_connected_ports(subckt)
}

pub struct BodyTie {
    pub device: String,
    pub body: String,
    pub rail: Option<String>,
    pub status: &'static str,
}

pub fn short_fet_bodies_to_ports(
    subckt: &Subcircuit,
    shorts: &mut ResistorShorts,
    supply_ports: &BTreeSet<String>,
) -> Subcircuit {
    short_fet_bodies_with_report(subckt, shorts, supply_ports).0
}

/// Approximate a standard-cell body tap by a direct tie only when its rail is
/// uniquely reachable within the resistance budget.
pub fn short_fet_bodies_with_report(
    subckt: &Subcircuit,
    shorts: &mut ResistorShorts,
    supply_ports: &BTreeSet<String>,
) -> (Subcircuit, Vec<BodyTie>) {
    let mut out = subckt.clone();
    let mut ties = Vec::new();
    for elem in &mut out.elements {
        let Some(body) = fet_body_node(elem, &shorts.extra_fet_models).map(str::to_string) else {
            continue;
        };
        let (rail, status) = shorts.body_target(&body, supply_ports);
        if let Some(rail) = &rail {
            retarget_body(elem, rail);
        }
        ties.push(BodyTie {
            device: elem.name.clone(),
            body,
            rail,
            status,
        });
    }
    (out, ties)
}

fn retarget_body(elem: &mut Element, rail: &str) {
    let mut tokens: Vec<&str> = elem.raw_line.split_whitespace().collect();
    if let Some(token) = tokens.get_mut(4) {
        *token = rail;
        elem.raw_line = tokens.join(" ");
        elem.nodes[3] = rail.to_string();
    }
}

pub(crate) fn fet_body_node<'a>(
    elem: &'a Element,
    extra_fet_models: &BTreeSet<String>,
) -> Option<&'a str> {
    match elem.element_type.as_str() {
        "M" => elem.nodes.get(3).map(String::as_str),
        "X" if elem.nodes.len() == 4 => {
            let model = elem
                .raw_line
                .split_whitespace()
                .nth(5)?
                .to_ascii_lowercase();
            if matches!(
                model.as_str(),
                "nmos" | "pmos" | "nfet" | "pfet" | "nch_mac" | "pch_mac"
            ) || model.starts_with("sky130_fd_pr__nfet_")
                || model.starts_with("sky130_fd_pr__pfet_")
                || extra_fet_models.contains(&model)
            {
                Some(&elem.nodes[3])
            } else {
                None
            }
        }
        _ => None,
    }
}

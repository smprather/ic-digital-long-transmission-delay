use crate::graph::{RcElement, RcGraph};
use std::collections::{BTreeMap, BTreeSet};

pub fn reduce_merge(graph: &mut RcGraph, r_threshold: f64) {
    loop {
        let mut changed = false;
        changed |= merge_parallel_resistors(graph);
        changed |= merge_parallel_capacitors(graph);
        changed |= merge_series_resistors(graph);
        changed |= merge_series_capacitors(graph);
        changed |= merge_small_resistors(graph, r_threshold);
        if !changed {
            break;
        }
    }
}

/// Combine linear capacitors while preserving device terminals, ports and probes.
pub fn reduce_capacitors(graph: &mut RcGraph) {
    while merge_parallel_capacitors(graph) | merge_series_capacitors(graph) {}
}

fn merge_parallel_resistors(graph: &mut RcGraph) -> bool {
    let mut changed = false;
    let mut visited: BTreeSet<(String, String)> = BTreeSet::new();
    let nodes: Vec<String> = graph.nodes.iter().cloned().collect();

    for node in nodes {
        let neighbors: Vec<String> = graph.neighbors(&node).into_iter().collect();
        for neighbor in neighbors {
            let pair = ordered_pair(&node, &neighbor);
            if !visited.insert(pair.clone()) {
                continue;
            }

            let resistors: Vec<RcElement> = graph
                .elements_between(&node, &neighbor)
                .into_iter()
                .filter(|elem| elem.etype == "R")
                .collect();
            if resistors.len() < 2 {
                continue;
            }
            let Some((value, params)) = parallel_resistance(&resistors) else {
                continue;
            };
            for resistor in &resistors {
                graph.remove_element(&resistor.name);
            }
            let new_name = graph.new_name("R");
            graph.add_element(RcElement {
                name: new_name,
                etype: "R".to_string(),
                value,
                node_a: pair.0,
                node_b: pair.1,
                model: String::new(),
                params,
            });
            changed = true;
        }
    }

    changed
}

fn merge_parallel_capacitors(graph: &mut RcGraph) -> bool {
    let mut changed = false;
    let mut visited: BTreeSet<(String, String)> = BTreeSet::new();
    let nodes: Vec<String> = graph.nodes.iter().cloned().collect();

    for node in nodes {
        let neighbors: Vec<String> = graph.neighbors(&node).into_iter().collect();
        for neighbor in neighbors {
            let pair = ordered_pair(&node, &neighbor);
            if !visited.insert(pair.clone()) {
                continue;
            }

            let caps: Vec<RcElement> = graph
                .elements_between(&node, &neighbor)
                .into_iter()
                .filter(|elem| elem.etype == "C")
                .collect();
            if caps.len() < 2 || caps.iter().any(|cap| !is_simple_capacitor(cap)) {
                continue;
            }

            let new_value: f64 = caps.iter().map(|cap| cap.value).sum();
            if !new_value.is_finite() {
                continue;
            }
            for cap in &caps {
                graph.remove_element(&cap.name);
            }
            let new_name = graph.new_name("C");
            graph.add_element(RcElement::new(&new_name, "C", new_value, &pair.0, &pair.1));
            changed = true;
        }
    }

    changed
}

fn merge_series_resistors(graph: &mut RcGraph) -> bool {
    let mut changed = false;
    let nodes: Vec<String> = graph.nodes.iter().cloned().collect();

    for node in nodes {
        if !graph.nodes.contains(&node) || !graph.is_internal(&node) {
            continue;
        }
        let elems = graph.elements_at(&node);
        if elems.len() != 2 || !elems.iter().all(|elem| elem.etype == "R") {
            continue;
        }

        let r1 = &elems[0];
        let r2 = &elems[1];
        let other1 = other_node(r1, &node);
        let other2 = other_node(r2, &node);
        let (Some(value1), Some(value2)) = (linear_resistance(r1), linear_resistance(r2)) else {
            continue;
        };
        let value = value1 + value2;
        if other1 == node
            || other2 == node
            || other1 == other2
            || value1 <= 0.0
            || value2 <= 0.0
            || !value.is_finite()
        {
            continue;
        }

        let params = temperature_params(&elems, &[value1, value2]);
        graph.remove_element(&r1.name);
        graph.remove_element(&r2.name);
        graph.nodes.remove(&node);
        graph.adjacency.remove(&node);

        let new_name = graph.new_name("R");
        graph.add_element(RcElement {
            name: new_name,
            etype: "R".to_string(),
            value,
            node_a: other1,
            node_b: other2,
            model: String::new(),
            params,
        });
        changed = true;
    }

    changed
}

fn merge_series_capacitors(graph: &mut RcGraph) -> bool {
    let mut changed = false;
    let nodes: Vec<String> = graph.nodes.iter().cloned().collect();

    for node in nodes {
        if !graph.nodes.contains(&node) || !graph.is_internal(&node) {
            continue;
        }
        let elems = graph.elements_at(&node);
        if elems.len() != 2 || !elems.iter().all(|elem| elem.etype == "C") {
            continue;
        }

        let c1 = &elems[0];
        let c2 = &elems[1];
        let other1 = other_node(c1, &node);
        let other2 = other_node(c2, &node);
        if other1 == node
            || other2 == node
            || other1 == other2
            || !is_simple_capacitor(c1)
            || !is_simple_capacitor(c2)
            || c1.value == 0.0
            || c2.value == 0.0
        {
            continue;
        }

        let small = c1.value.min(c2.value);
        let large = c1.value.max(c2.value);
        let value = small / (1.0 + small / large);
        if value <= 0.0 {
            continue;
        }
        graph.remove_element(&c1.name);
        graph.remove_element(&c2.name);
        graph.nodes.remove(&node);
        graph.adjacency.remove(&node);

        let new_name = graph.new_name("C");
        graph.add_element(RcElement::new(&new_name, "C", value, &other1, &other2));
        changed = true;
    }

    changed
}

fn merge_small_resistors(graph: &mut RcGraph, r_threshold: f64) -> bool {
    if r_threshold <= 0.0 {
        return false;
    }

    let mut changed = false;
    let names: Vec<String> = graph.elements.keys().cloned().collect();
    for name in names {
        let Some(elem) = graph.elements.get(&name).cloned() else {
            continue;
        };
        if elem.etype != "R"
            || elem.node_a == elem.node_b
            || !linear_resistance(&elem).is_some_and(|value| value < r_threshold)
        {
            continue;
        }

        let a_protected = !graph.is_internal(&elem.node_a);
        let b_protected = !graph.is_internal(&elem.node_b);
        if a_protected && b_protected {
            continue;
        }

        let (keep, remove) = if b_protected {
            (elem.node_b.clone(), elem.node_a.clone())
        } else {
            (elem.node_a.clone(), elem.node_b.clone())
        };

        let incident: Vec<String> = graph
            .adjacency
            .get(&remove)
            .map(|adj| adj.iter().cloned().collect())
            .unwrap_or_default();
        for element_name in incident {
            if !graph.elements.contains_key(&element_name) {
                continue;
            }

            if let Some(element) = graph.elements.get_mut(&element_name) {
                if element.node_a == remove {
                    element.node_a = keep.clone();
                }
                if element.node_b == remove {
                    element.node_b = keep.clone();
                }
            }

            let self_loop = graph
                .elements
                .get(&element_name)
                .map(|element| element.node_a == element.node_b)
                .unwrap_or(false);
            if self_loop {
                graph.remove_element(&element_name);
            } else {
                if let Some(adj) = graph.adjacency.get_mut(&remove) {
                    adj.remove(&element_name);
                }
                graph
                    .adjacency
                    .entry(keep.clone())
                    .or_default()
                    .insert(element_name);
            }
        }

        graph.nodes.remove(&remove);
        graph.adjacency.remove(&remove);
        changed = true;
    }

    changed
}

fn ordered_pair(a: &str, b: &str) -> (String, String) {
    if a <= b {
        (a.to_string(), b.to_string())
    } else {
        (b.to_string(), a.to_string())
    }
}

fn other_node(elem: &RcElement, node: &str) -> String {
    if elem.node_a == node {
        elem.node_b.clone()
    } else {
        elem.node_a.clone()
    }
}

pub(crate) fn is_simple_capacitor(element: &RcElement) -> bool {
    element.model.is_empty()
        && element.params.is_empty()
        && element.value.is_finite()
        && element.value >= 0.0
}

/// Nominal resistance, including SPICE's parallel instance multiplier.
pub(crate) fn linear_resistance(element: &RcElement) -> Option<f64> {
    if !element.model.is_empty() || !element.value.is_finite() || element.value < 0.0 {
        return None;
    }

    let mut multiplier = 1.0;
    let mut seen = 0;
    for (key, value) in &element.params {
        let value = value
            .parse::<f64>()
            .ok()
            .filter(|value| value.is_finite())?;
        let flag = if key.eq_ignore_ascii_case("m") && value > 0.0 {
            multiplier = value;
            1
        } else if key.eq_ignore_ascii_case("tc1") {
            2
        } else if key.eq_ignore_ascii_case("tc2") {
            4
        } else {
            return None;
        };
        if seen & flag != 0 {
            return None;
        }
        seen |= flag;
    }

    let value = element.value / multiplier;
    (value.is_finite() && (value > 0.0 || element.value == 0.0)).then_some(value)
}

pub(crate) fn parallel_resistance(
    resistors: &[RcElement],
) -> Option<(f64, BTreeMap<String, String>)> {
    let conductances: Vec<f64> = resistors
        .iter()
        .map(|resistor| linear_resistance(resistor).map(f64::recip))
        .collect::<Option<_>>()?;
    let conductance: f64 = conductances.iter().sum();
    if conductance <= 0.0 || !conductance.is_finite() {
        return None;
    }
    let resistance = 1.0 / conductance;
    if !resistance.is_finite() {
        return None;
    }
    Some((resistance, temperature_params(resistors, &conductances)))
}

pub(crate) fn has_temperature_params(resistor: &RcElement) -> bool {
    resistor
        .params
        .keys()
        .any(|key| !key.eq_ignore_ascii_case("m"))
}

pub(crate) fn temperature_params(
    resistors: &[RcElement],
    weights: &[f64],
) -> BTreeMap<String, String> {
    if !resistors.iter().any(has_temperature_params) {
        return BTreeMap::new();
    }

    let max_weight = weights.iter().copied().fold(0.0, f64::max);
    let weights: Vec<f64> = weights.iter().map(|weight| weight / max_weight).collect();
    let total_weight: f64 = weights.iter().sum();
    let mut params = BTreeMap::new();
    for key in ["TC1", "TC2"] {
        let values: Vec<_> = resistors
            .iter()
            .map(|resistor| {
                resistor.params.iter().find_map(|(parameter, value)| {
                    if parameter.eq_ignore_ascii_case(key) {
                        value.parse::<f64>().ok()
                    } else {
                        None
                    }
                })
            })
            .collect();
        if values.iter().all(Option::is_none) {
            continue;
        }

        let scale = values
            .iter()
            .flatten()
            .map(|value| value.abs())
            .fold(0.0, f64::max);
        let coefficient = if scale == 0.0 {
            0.0
        } else {
            let scaled_sum: f64 = values
                .iter()
                .zip(&weights)
                .map(|(value, weight)| value.unwrap_or(0.0) / scale * weight)
                .sum();
            (scaled_sum / total_weight).clamp(-1.0, 1.0) * scale
        };
        params.insert(key.to_owned(), format!("{coefficient:e}"));
    }
    params
}

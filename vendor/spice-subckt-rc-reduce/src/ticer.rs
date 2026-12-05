use crate::graph::{RcElement, RcGraph};
use crate::merge::{
    has_temperature_params, is_simple_capacitor, linear_resistance, parallel_resistance,
    temperature_params,
};
use std::cmp::Ordering;
use std::collections::{BTreeMap, BinaryHeap};

#[derive(Clone, Copy, Debug)]
pub struct TicerOptions {
    /// Eliminate internal nodes whose local time constant is below this value.
    pub tau_threshold: f64,
    /// Limit resistor replacements for each star with three or more branches.
    pub max_fill: usize,
    /// Redistribute capacitance without preserving the first admittance moment.
    pub approximate: bool,
    /// Return the reason for retaining each remaining internal node.
    pub explain: bool,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum TicerRetention {
    TimeConstant,
    NoResistivePath,
    FillLimit,
    NonPositiveResistance,
    UnsupportedPassive,
    CapacitanceProjection,
    NumericRange,
}

impl TicerRetention {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::TimeConstant => "time-constant",
            Self::NoResistivePath => "no-resistive-path",
            Self::FillLimit => "fill-limit",
            Self::NonPositiveResistance => "non-positive-resistance",
            Self::UnsupportedPassive => "unsupported-passive",
            Self::CapacitanceProjection => "capacitance-projection",
            Self::NumericRange => "numeric-range",
        }
    }
}

pub fn compute_tau(graph: &RcGraph, node: &str) -> f64 {
    match candidate_tau(graph, node) {
        Ok(tau) if tau > 0.0 => tau,
        _ => f64::INFINITY,
    }
}

fn candidate_tau(graph: &RcGraph, node: &str) -> Result<f64, TicerRetention> {
    let mut capacitance = 0.0;
    let mut conductance = 0.0;

    for element in graph.iter_elements_at(node) {
        match element.etype.as_str() {
            "C" if is_simple_capacitor(element) => {
                if element.node_a != element.node_b {
                    capacitance += element.value;
                }
            }
            "R" if element.value <= 0.0 => return Err(TicerRetention::NonPositiveResistance),
            "R" => {
                let resistance =
                    linear_resistance(element).ok_or(TicerRetention::UnsupportedPassive)?;
                if element.node_a != element.node_b {
                    conductance += 1.0 / resistance;
                }
            }
            _ => return Err(TicerRetention::UnsupportedPassive),
        }
    }
    if conductance == 0.0 {
        return Err(TicerRetention::NoResistivePath);
    }
    let tau = capacitance / conductance;
    if conductance.is_finite() && tau.is_finite() {
        Ok(tau)
    } else {
        Err(TicerRetention::NumericRange)
    }
}

/// Reduce a passive RC network while preserving its DC and first-order
/// admittance at the remaining nodes, at nominal temperature.
pub fn reduce_ticer(graph: &mut RcGraph, tau_threshold: f64, max_fill: usize) {
    reduce_ticer_with_options(
        graph,
        TicerOptions {
            tau_threshold,
            max_fill,
            approximate: false,
            explain: false,
        },
    );
}

pub fn reduce_ticer_with_options(
    graph: &mut RcGraph,
    options: TicerOptions,
) -> BTreeMap<String, TicerRetention> {
    let mut candidates = Candidates::default();
    for node in &graph.nodes {
        candidates.schedule(graph, node, options);
    }

    while let Some(entry) = candidates.heap.pop() {
        if candidates.versions.get(&entry.node) != Some(&entry.counter) {
            continue;
        }

        let mut affected = graph.neighbors(&entry.node);
        match eliminate_node(graph, &entry.node, options) {
            Ok(increased_caps) => {
                candidates.versions.remove(&entry.node);
                for pair in increased_caps {
                    if let Some(waiting) = candidates.blocked_by_pair.remove(&pair) {
                        affected.extend(waiting.into_iter().filter_map(|(node, version)| {
                            (candidates.versions.get(&node) == Some(&version)).then_some(node)
                        }));
                    }
                }
                for neighbor in affected {
                    candidates.schedule(graph, &neighbor, options);
                }
            }
            Err(Blocked::Reason(reason)) => {
                candidates.record(&entry.node, reason, options.explain);
            }
            Err(Blocked::InsufficientCapacitance(pair)) => {
                candidates
                    .blocked_by_pair
                    .entry(pair)
                    .or_default()
                    .insert(entry.node.clone(), entry.counter);
                candidates.record(
                    &entry.node,
                    TicerRetention::CapacitanceProjection,
                    options.explain,
                );
            }
        }
    }

    candidates.reasons
}

type Pair = (String, String);

#[derive(Default)]
struct Candidates {
    heap: BinaryHeap<HeapEntry>,
    counter: usize,
    versions: BTreeMap<String, usize>,
    reasons: BTreeMap<String, TicerRetention>,
    blocked_by_pair: BTreeMap<Pair, BTreeMap<String, usize>>,
}

impl Candidates {
    fn schedule(&mut self, graph: &RcGraph, node: &str, options: TicerOptions) {
        if !graph.nodes.contains(node) || !graph.is_internal(node) {
            return;
        }
        match candidate_tau(graph, node) {
            Ok(tau) if tau < options.tau_threshold => {
                self.versions.insert(node.to_owned(), self.counter);
                self.heap.push(HeapEntry {
                    tau,
                    counter: self.counter,
                    node: node.to_owned(),
                });
                self.counter += 1;
                if options.explain {
                    self.reasons.remove(node);
                }
            }
            result => {
                self.versions.remove(node);
                let reason = result.err().unwrap_or(TicerRetention::TimeConstant);
                self.record(node, reason, options.explain);
            }
        }
    }

    fn record(&mut self, node: &str, reason: TicerRetention, explain: bool) {
        if explain {
            self.reasons.insert(node.to_owned(), reason);
        }
    }
}

enum Blocked {
    Reason(TicerRetention),
    InsufficientCapacitance(Pair),
}

impl From<TicerRetention> for Blocked {
    fn from(reason: TicerRetention) -> Self {
        Self::Reason(reason)
    }
}

fn eliminate_node(
    graph: &mut RcGraph,
    node: &str,
    options: TicerOptions,
) -> Result<Vec<Pair>, Blocked> {
    let resistors = graph.resistors_at(node);
    let caps = graph.capacitors_at(node);
    let mut branches = BTreeMap::<&str, f64>::new();
    for resistor in &resistors {
        let other = opposite_terminal(resistor, node);
        if other != node {
            let resistance =
                linear_resistance(resistor).ok_or(TicerRetention::UnsupportedPassive)?;
            *branches.entry(other).or_default() += 1.0 / resistance;
        }
    }

    let degree = branches.len();
    if degree >= 3 && degree.saturating_mul(degree - 1) / 2 > options.max_fill {
        return Err(TicerRetention::FillLimit.into());
    }
    let conductance: f64 = branches.values().sum();
    if conductance <= 0.0 || !conductance.is_finite() {
        return Err(TicerRetention::NumericRange.into());
    }

    let has_temperature = resistors.iter().any(has_temperature_params);
    if has_temperature && degree > 1 && (degree != 2 || resistors.len() != 2) {
        return Err(TicerRetention::UnsupportedPassive.into());
    }
    let params = if has_temperature && degree == 2 {
        let weights: Vec<f64> = resistors
            .iter()
            .map(|resistor| linear_resistance(resistor).unwrap_or_default())
            .collect();
        temperature_params(&resistors, &weights)
    } else {
        BTreeMap::new()
    };
    let branch_list: Vec<_> = branches.into_iter().collect();
    let mut new_resistors = Vec::new();
    for (index, &(left, g_left)) in branch_list.iter().enumerate() {
        for &(right, g_right) in &branch_list[index + 1..] {
            let g = g_left.min(g_right) * (g_left.max(g_right) / conductance);
            let resistance = 1.0 / g;
            if resistance <= 0.0 || !resistance.is_finite() {
                return Err(TicerRetention::NumericRange.into());
            }
            new_resistors.push((left, right, resistance));
        }
    }

    let capacitance_updates = plan_capacitance(
        graph,
        node,
        &branch_list,
        conductance,
        &caps,
        options.approximate,
    )?;

    for element in resistors.iter().chain(&caps) {
        graph.remove_element(&element.name);
    }
    let mut increased_caps = Vec::new();
    for update in capacitance_updates {
        update.apply(graph, &mut increased_caps);
    }

    for (left, right, resistance) in new_resistors {
        let name = graph.new_name("R");
        let mut resistor =
            RcElement::with_model_params(&name, "R", resistance, left, right, "", params.clone());
        let mut existing = graph.elements_between(left, right);
        existing.retain(|element| element.etype == "R");
        if !existing.is_empty() {
            existing.push(resistor.clone());
            if let Some((value, params)) = parallel_resistance(&existing) {
                for element in &existing[..existing.len() - 1] {
                    graph.remove_element(&element.name);
                }
                resistor.value = value;
                resistor.params = params;
            }
        }
        graph.add_element(resistor);
    }
    graph.nodes.remove(node);
    graph.adjacency.remove(node);
    Ok(increased_caps)
}

struct CapacitanceUpdate {
    pair: Pair,
    existing: Vec<RcElement>,
    value: f64,
    increased: bool,
}

impl CapacitanceUpdate {
    fn apply(self, graph: &mut RcGraph, increased_caps: &mut Vec<Pair>) {
        if let Some((first, rest)) = self.existing.split_first() {
            if self.value == 0.0 {
                graph.remove_element(&first.name);
            } else if let Some(capacitor) = graph.elements.get_mut(&first.name) {
                capacitor.value = self.value;
            }
            for capacitor in rest {
                graph.remove_element(&capacitor.name);
            }
        } else if self.value > 0.0 {
            let name = graph.new_name("C");
            graph.add_element(RcElement::new(
                &name,
                "C",
                self.value,
                &self.pair.0,
                &self.pair.1,
            ));
        }

        if self.increased {
            increased_caps.push(self.pair);
        }
    }
}

fn plan_capacitance(
    graph: &RcGraph,
    node: &str,
    branches: &[(&str, f64)],
    conductance: f64,
    caps: &[RcElement],
    approximate: bool,
) -> Result<Vec<CapacitanceUpdate>, Blocked> {
    if caps.is_empty() {
        return Ok(Vec::new());
    }
    let mut deltas = BTreeMap::<(&str, &str), f64>::new();
    let mut total_capacitance = 0.0;
    let weights: Vec<_> = branches
        .iter()
        .map(|&(neighbor, branch)| (neighbor, branch / conductance))
        .collect();

    for cap in caps {
        let far = opposite_terminal(cap, node);
        if far == node {
            continue;
        }
        total_capacitance += cap.value;
        for &(neighbor, weight) in &weights {
            if far != neighbor {
                *deltas.entry(ordered_pair(far, neighbor)).or_default() += cap.value * weight;
            }
        }
    }

    if !approximate {
        // At DC the eliminated node voltage is the conductance-weighted
        // combination of its neighbours. Substitute that voltage into each
        // capacitor's energy. The projected capacitance also contributes
        // -C*w_i*w_j between each pair of resistive neighbours.
        for (index, &(left, left_weight)) in weights.iter().enumerate() {
            for &(right, right_weight) in &weights[index + 1..] {
                *deltas.entry((left, right)).or_default() -=
                    total_capacitance * left_weight * right_weight;
            }
        }
    }

    deltas
        .into_iter()
        .filter(|&(_, delta)| delta != 0.0)
        .map(|((left, right), delta)| {
            let pair = (left.to_owned(), right.to_owned());
            let existing: Vec<_> = graph
                .elements_between(left, right)
                .into_iter()
                .filter(|element| element.etype == "C" && is_simple_capacitor(element))
                .collect();
            let present: f64 = existing.iter().map(|capacitor| capacitor.value).sum();
            let value = present + delta;
            if !value.is_finite() {
                return Err(TicerRetention::NumericRange.into());
            }
            if value < 0.0 {
                return Err(Blocked::InsufficientCapacitance(pair));
            }
            Ok(CapacitanceUpdate {
                pair,
                existing,
                value,
                increased: value > present && !approximate,
            })
        })
        .collect()
}

fn opposite_terminal<'a>(element: &'a RcElement, node: &str) -> &'a str {
    if element.node_a == node {
        &element.node_b
    } else {
        &element.node_a
    }
}

fn ordered_pair<'a>(left: &'a str, right: &'a str) -> (&'a str, &'a str) {
    if left < right {
        (left, right)
    } else {
        (right, left)
    }
}

#[derive(Clone, Debug)]
struct HeapEntry {
    tau: f64,
    counter: usize,
    node: String,
}

impl Eq for HeapEntry {}

impl PartialEq for HeapEntry {
    fn eq(&self, other: &Self) -> bool {
        self.tau == other.tau && self.counter == other.counter && self.node == other.node
    }
}

impl Ord for HeapEntry {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .tau
            .partial_cmp(&self.tau)
            .unwrap_or(Ordering::Equal)
            .then_with(|| other.counter.cmp(&self.counter))
    }
}

impl PartialOrd for HeapEntry {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

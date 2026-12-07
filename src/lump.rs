use crate::graph::RcElement;
use crate::merge::linear_resistance;
use crate::parser::{
    Element, Subcircuit, instance_pin_count, passive_probe_names, probe_arguments,
    text_only_element,
};
use crate::value::{format_netlist_value, parse_value};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap};

#[derive(Debug, PartialEq, Eq)]
pub struct LumpedGroup {
    pub survivor: String,
    pub members: Vec<String>,
}

#[derive(Debug, PartialEq)]
pub struct LumpReduction {
    pub subcircuit: Subcircuit,
    pub groups: Vec<LumpedGroup>,
}

/// Collapses resistor-connected LPE nodes. Islands with two external terminals
/// retain DC-equivalent resistance and distribute their capacitance using the
/// internal voltages under unit DC excitation. A single active tap can remain
/// as the center of a T, provided there is no resistive path bypassing it.
pub fn reduce_lump(
    subckt: &Subcircuit,
    protected: &BTreeSet<String>,
) -> Result<Subcircuit, String> {
    reduce_lump_with_report(subckt, protected, None, false).map(|result| result.subcircuit)
}

/// With a threshold, contracts only eligible linear resistors below it and keeps
/// resistance between distinct boundary nodes. Reports whole-node contractions
/// when requested, including the survivor itself in each group's members.
pub fn reduce_lump_with_report(
    subckt: &Subcircuit,
    protected: &BTreeSet<String>,
    threshold: Option<f64>,
    report: bool,
) -> Result<LumpReduction, String> {
    if threshold.is_some_and(|limit| !limit.is_finite() || limit < 0.0) {
        return Err("lump resistor threshold must be finite and nonnegative".to_string());
    }
    let mut nodes = Nodes::default();
    for node in subckt
        .ports
        .iter()
        .chain(subckt.elements.iter().flat_map(|elem| &elem.nodes))
    {
        nodes.add(node);
    }

    let probed = observed_passives(subckt);
    let mut boundary: BTreeSet<_> = subckt.ports.iter().map(|port| nodes.id(port)).collect();
    boundary.extend(protected.iter().filter_map(|name| nodes.get(name)));
    boundary.extend(nodes.get("0"));
    let mut selected = BTreeSet::new();
    let mut linear = BTreeSet::new();
    for elem in subckt
        .elements
        .iter()
        .filter(|elem| elem.element_type == "R")
    {
        let [left, right, ..] = elem.nodes.as_slice() else {
            return Err(format!(
                "{}: lump mode needs both resistor terminals",
                elem.name
            ));
        };
        if let Some(observer) = probed.get(&elem.name.to_ascii_lowercase()) {
            if threshold.is_none() {
                return Err(format!(
                    "{observer} observes the current through {}; lump mode cannot preserve that measurement",
                    elem.name
                ));
            }
            boundary.extend([nodes.id(left), nodes.id(right)]);
            continue;
        }
        if let Some(limit) = threshold {
            let Some(resistance) = nominal_resistance(elem, left, right) else {
                continue;
            };
            linear.insert(elem.name.as_str());
            if resistance >= limit {
                continue;
            }
            selected.insert(elem.name.as_str());
        }
        nodes.union(left, right);
    }
    let numeric_cap = |element: &Element| {
        lumped_capacitance(element)
            .filter(|_| !probed.contains_key(&element.name.to_ascii_lowercase()))
    };

    let roots: Vec<_> = (0..nodes.names.len())
        .map(|index| nodes.root(index))
        .collect();
    let mut islands: BTreeMap<usize, Island<'_>> = BTreeMap::new();
    for (node, &root) in roots.iter().enumerate() {
        islands.entry(root).or_default().nodes.push(node);
    }
    for elem in subckt.elements.iter().filter(|elem| {
        elem.element_type == "R" && (threshold.is_none() || selected.contains(elem.name.as_str()))
    }) {
        let (left, right) = (nodes.id(&elem.nodes[0]), nodes.id(&elem.nodes[1]));
        islands
            .get_mut(&roots[left])
            .expect("known island")
            .resistors
            .push((left, right, elem));
    }

    let mut observed = BTreeSet::new();
    let mut active = BTreeSet::new();
    let mut voltage_conflicts = BTreeSet::new();
    for elem in &subckt.elements {
        if elem.element_type == "R" || numeric_cap(elem).is_some() {
            continue;
        }
        let count = device_terminal_count(elem);
        active.extend(elem.nodes[..count].iter().map(|node| nodes.id(node)));
        observed.extend(elem.nodes[count..].iter().map(|node| nodes.id(node)));
        if elem
            .raw_line
            .split_whitespace()
            .next()
            .is_some_and(|word| word.eq_ignore_ascii_case(".global"))
        {
            boundary.extend(elem.nodes.iter().map(|node| nodes.id(node)));
        }
        if is_voltage_source(elem)
            && let [left, right, ..] = elem.nodes.as_slice()
        {
            let (left, right) = (nodes.id(left), nodes.id(right));
            boundary.extend([left, right]);
            if left != right && roots[left] == roots[right] {
                voltage_conflicts.insert(roots[left]);
            }
        }
    }

    let mut placements: Vec<_> = (0..nodes.names.len()).map(Placement::Fixed).collect();
    let mut retained = BTreeSet::new();
    let mut diagnostics = Vec::new();
    let mut feedthroughs = Vec::new();
    for (root, island) in &islands {
        if island.resistors.is_empty() {
            continue;
        }
        let external: Vec<_> = island
            .nodes
            .iter()
            .copied()
            .filter(|node| boundary.contains(node))
            .collect();
        let reason = if threshold.is_some() && external.len() > 1 {
            "threshold-selected resistor cluster touches more than one boundary"
        } else if voltage_conflicts.contains(root) {
            "voltage source across a resistor path"
        } else {
            match external.as_slice() {
                [] | [_] => {
                    let representative = external.first().copied().unwrap_or_else(|| {
                        island
                            .nodes
                            .iter()
                            .copied()
                            .find(|&node| conventional_rail(&nodes.names[node]))
                            .unwrap_or(island.nodes[0])
                    });
                    for &node in &island.nodes {
                        placements[node] = Placement::Fixed(representative);
                    }
                    continue;
                }
                &[left, right] => {
                    let mut taps = island
                        .nodes
                        .iter()
                        .copied()
                        .filter(|node| !boundary.contains(node) && active.contains(node));
                    let tap = taps.next();
                    if island.nodes.iter().any(|node| {
                        Some(*node) != tap && !boundary.contains(node) && observed.contains(node)
                    }) {
                        "interior node referenced by a retained device or directive"
                    } else if taps.next().is_some() {
                        "more than one interior active terminal"
                    } else if let Some(model) = feedthrough(island, left, right, tap) {
                        for (&node, placement) in island.nodes.iter().zip(model.placements) {
                            placements[node] = placement;
                        }
                        feedthroughs.extend(model.resistors);
                        continue;
                    } else {
                        "resistance cannot be represented by a numeric pi or T model"
                    }
                }
                _ => "more than two external terminals",
            }
        };
        retained.insert(*root);
        diagnostics.push(text_only_element(&format!(
            "* lump retained resistor island at {} ({reason})",
            nodes.names[island.nodes[0]]
        )));
    }

    let mut out = Subcircuit {
        name: subckt.name.clone(),
        ports: subckt.ports.clone(),
        elements: Vec::new(),
        raw_params: subckt.raw_params.clone(),
    };
    let mut names: BTreeSet<_> = subckt
        .elements
        .iter()
        .map(|elem| elem.name.to_ascii_lowercase())
        .collect();
    let mut counter = 0;
    let mut capacitances = BTreeMap::new();
    let mut bypassed = (0.0, 0);
    let mut projection_remainder = (0.0, 0);
    for elem in &subckt.elements {
        if elem.element_type == "R" {
            if threshold.is_some() {
                let left = nodes.id(&elem.nodes[0]);
                let right = nodes.id(&elem.nodes[1]);
                let contracted = placements[left].fixed_node() == placements[right].fixed_node();
                if contracted
                    && (left != right || selected.contains(elem.name.as_str()))
                    && linear.contains(elem.name.as_str())
                {
                    continue;
                }
                if placements[left].fixed_node() == Some(left)
                    && placements[right].fixed_node() == Some(right)
                {
                    out.elements.push(elem.clone());
                } else if !contracted
                    && let Some(retargeted) = retarget_terminals(elem, 2, &nodes, &placements)
                {
                    out.elements.push(retargeted);
                } else {
                    observed.extend(elem.nodes.iter().map(|node| nodes.id(node)));
                    out.elements.push(elem.clone());
                }
                observed.extend(elem.nodes[2..].iter().map(|node| nodes.id(node)));
                observed.extend(
                    probe_arguments(&elem.raw_line, b'v')
                        .flat_map(|arguments| arguments.split(','))
                        .filter_map(|node| nodes.get(node.trim())),
                );
            } else if retained.contains(&roots[nodes.id(&elem.nodes[0])]) {
                out.elements.push(elem.clone());
            }
        } else if let Some(value) = numeric_cap(elem) {
            let (left, right) = (nodes.id(&elem.nodes[0]), nodes.id(&elem.nodes[1]));
            let conserved =
                add_capacitance(&mut capacitances, &placements, &roots, left, right, value);
            let remainder = (value - conserved).max(0.0);
            if remainder > value * f64::EPSILON * 4.0 {
                let (amount, count) = if placements[left].fixed_node().is_some()
                    && placements[right].fixed_node().is_some()
                {
                    &mut bypassed
                } else {
                    &mut projection_remainder
                };
                *amount += remainder;
                *count += 1;
            }
        } else {
            out.elements
                .push(retarget_device(elem, &nodes, &placements));
        }
    }
    for node in observed {
        let representative = placements[node]
            .fixed_node()
            .expect("observed node has one placement");
        if representative == node {
            continue;
        }
        let name = new_name('V', &mut names, &mut counter);
        let (left, right) = (&nodes.names[representative], &nodes.names[node]);
        out.elements.push(Element {
            raw_line: format!("{name} {left} {right} 0"),
            name,
            element_type: "V".to_string(),
            nodes: vec![left.clone(), right.clone()],
            value: None,
            model: String::new(),
            params: BTreeMap::new(),
        });
    }
    for (left, right, resistance) in feedthroughs {
        out.elements.push(passive(
            'R',
            [left, right],
            resistance,
            &nodes,
            &mut names,
            &mut counter,
        ));
    }
    for ((left, right), value) in capacitances {
        if !value.is_finite() {
            return Err(format!(
                "capacitor sum overflows between {} and {}",
                nodes.names[left], nodes.names[right]
            ));
        }
        out.elements.push(passive(
            'C',
            [left, right],
            value,
            &nodes,
            &mut names,
            &mut counter,
        ));
    }
    for (label, (amount, count)) in [
        ("bypassed capacitance", bypassed),
        ("feedthrough capacitance remainder", projection_remainder),
    ] {
        if count > 0 {
            diagnostics.push(text_only_element(&format!(
                "* lump {label}: {} F across {count} original capacitor(s)",
                format_netlist_value(amount)
            )));
        }
    }
    out.elements.extend(diagnostics);
    let groups = if report {
        contracted_groups(&nodes, &placements)
    } else {
        Vec::new()
    };
    Ok(LumpReduction {
        subcircuit: out,
        groups,
    })
}

#[derive(Default)]
struct Nodes {
    names: Vec<String>,
    indices: BTreeMap<String, usize>,
    parent: Vec<usize>,
    rank: Vec<u8>,
}

impl Nodes {
    fn add(&mut self, name: &str) {
        self.indices
            .entry(name.to_ascii_lowercase())
            .or_insert_with(|| {
                let next = self.names.len();
                self.names.push(name.to_string());
                self.parent.push(next);
                self.rank.push(0);
                next
            });
    }

    fn get(&self, name: &str) -> Option<usize> {
        self.indices.get(&name.to_ascii_lowercase()).copied()
    }

    fn id(&self, name: &str) -> usize {
        self.get(name).expect("node is in netlist")
    }

    fn root(&mut self, mut node: usize) -> usize {
        while self.parent[node] != node {
            self.parent[node] = self.parent[self.parent[node]];
            node = self.parent[node];
        }
        node
    }

    fn union(&mut self, left: &str, right: &str) {
        let (mut left, mut right) = (self.root(self.id(left)), self.root(self.id(right)));
        if left == right {
            return;
        }
        if self.rank[left] < self.rank[right] {
            std::mem::swap(&mut left, &mut right);
        }
        self.parent[right] = left;
        if self.rank[left] == self.rank[right] {
            self.rank[left] += 1;
        }
    }
}

#[derive(Default)]
struct Island<'a> {
    nodes: Vec<usize>,
    resistors: Vec<(usize, usize, &'a Element)>,
}

fn conventional_rail(node: &str) -> bool {
    ["VDD", "VPWR", "VCC", "VEE", "VSS", "VGND", "GND"]
        .iter()
        .any(|rail| node.eq_ignore_ascii_case(rail))
}

fn contracted_groups(nodes: &Nodes, placements: &[Placement]) -> Vec<LumpedGroup> {
    let mut members = BTreeMap::<&String, Vec<String>>::new();
    for (node, placement) in placements.iter().enumerate() {
        if let Some(survivor) = placement.fixed_node()
            && survivor != node
        {
            members
                .entry(&nodes.names[survivor])
                .or_default()
                .push(nodes.names[node].clone());
        }
    }
    members
        .into_iter()
        .map(|(survivor, mut members)| {
            members.sort();
            members.insert(0, survivor.clone());
            LumpedGroup {
                survivor: survivor.clone(),
                members,
            }
        })
        .collect()
}

#[derive(Clone, Copy)]
enum Placement {
    Fixed(usize),
    Split {
        nodes: [usize; 3],
        weights: [f64; 3],
    },
}

impl Placement {
    fn split(nodes: [usize; 3], weights: [f64; 3]) -> Self {
        if let Some(index) = weights.iter().position(|&weight| weight == 1.0) {
            return Self::Fixed(nodes[index]);
        }
        Self::Split { nodes, weights }
    }

    fn fixed_node(self) -> Option<usize> {
        match self {
            Self::Fixed(node) => Some(node),
            Self::Split { .. } => None,
        }
    }

    fn weights(self) -> [(usize, f64); 3] {
        match self {
            Self::Fixed(node) => [(node, 1.0), (node, 0.0), (node, 0.0)],
            Self::Split { nodes, weights } => std::array::from_fn(|i| (nodes[i], weights[i])),
        }
    }
}

fn add_capacitance(
    caps: &mut BTreeMap<(usize, usize), f64>,
    placements: &[Placement],
    roots: &[usize],
    left: usize,
    right: usize,
    value: f64,
) -> f64 {
    if value == 0.0 {
        return 0.0;
    }
    let first = placements[left].weights();
    let second = placements[right].weights();
    let mut conserved = 0.0;
    if roots[left] == roots[right]
        && (placements[left].fixed_node().is_none() || placements[right].fixed_node().is_none())
    {
        // The projected plate voltage difference determines the capacitance
        // among retained terminals. Keep the pairs that require positive caps.
        let mut difference = BTreeMap::<usize, f64>::new();
        for ((a, wa), (b, wb)) in first.into_iter().zip(second) {
            *difference.entry(a).or_default() += wa;
            *difference.entry(b).or_default() -= wb;
        }
        for (&a, &wa) in &difference {
            use std::ops::Bound::{Excluded, Unbounded};
            for (&b, &wb) in difference.range((Excluded(a), Unbounded)) {
                if wa * wb < 0.0 {
                    let share = value * (-wa * wb);
                    *caps.entry((a, b)).or_default() += share;
                    conserved += share;
                }
            }
        }
        return conserved;
    }
    for (a, weight_a) in first {
        for (b, weight_b) in second {
            if a == b || weight_a == 0.0 || weight_b == 0.0 {
                continue;
            }
            let pair = (a.min(b), a.max(b));
            let share = value * weight_a * weight_b;
            *caps.entry(pair).or_default() += share;
            conserved += share;
        }
    }
    conserved
}

fn lumped_capacitance(elem: &Element) -> Option<f64> {
    if elem.element_type != "C" || elem.nodes.len() != 2 {
        return None;
    }
    let value = elem.value? * multiplier(elem)?;
    (value.is_finite() && value >= 0.0).then_some(value)
}

fn multiplier(elem: &Element) -> Option<f64> {
    if !elem.model.is_empty() {
        return None;
    }
    if elem.params.is_empty() {
        return Some(1.0);
    }
    let (key, value) = elem.params.first_key_value()?;
    if elem.params.len() != 1 || !key.eq_ignore_ascii_case("m") {
        return None;
    }
    let multiplier = parse_value(value).ok()?;
    (multiplier.is_finite() && multiplier > 0.0).then_some(multiplier)
}

fn nominal_resistance(elem: &Element, left: &str, right: &str) -> Option<f64> {
    let value = elem.value?;
    if !elem.model.is_empty() {
        return None;
    }
    if elem.params.is_empty() {
        return (value.is_finite() && value >= 0.0).then_some(value);
    }
    linear_resistance(&RcElement::with_model_params(
        &elem.name,
        "R",
        value,
        left,
        right,
        &elem.model,
        elem.params.clone(),
    ))
}

fn is_voltage_source(elem: &Element) -> bool {
    match elem.element_type.as_str() {
        "V" | "E" | "H" => true,
        "B" => elem.raw_line.split_whitespace().nth(3).is_none_or(|token| {
            let kind = token.split_once('=').map_or(token, |(key, _)| key);
            !kind.eq_ignore_ascii_case("i")
        }),
        _ => false,
    }
}

fn device_terminal_count(elem: &Element) -> usize {
    if probe_arguments(&elem.raw_line, b'v').next().is_some() {
        return 0;
    }
    let count = match elem.element_type.as_str() {
        "M" if elem.raw_line.split_whitespace().count() >= 6 => 4,
        "X" => instance_pin_count(&elem.raw_line),
        _ => 0,
    };
    if count <= elem.nodes.len()
        && elem
            .raw_line
            .split_whitespace()
            .skip(1)
            .take(count)
            .zip(&elem.nodes)
            .all(|(token, node)| token.eq_ignore_ascii_case(node))
    {
        count
    } else {
        0
    }
}

fn retarget_device(elem: &Element, nodes: &Nodes, placements: &[Placement]) -> Element {
    let count = device_terminal_count(elem);
    retarget_terminals(elem, count, nodes, placements).unwrap_or_else(|| elem.clone())
}

fn retarget_terminals(
    elem: &Element,
    count: usize,
    nodes: &Nodes,
    placements: &[Placement],
) -> Option<Element> {
    if count == 0 {
        return Some(elem.clone());
    }
    let mut out = elem.clone();
    if elem.raw_line.is_empty() && elem.value.is_some() {
        for node in &mut out.nodes[..count] {
            *node = nodes.names[placements[nodes.id(node)].fixed_node()?].clone();
        }
        return Some(out);
    }
    let (name, mut tail) = elem.raw_line.split_at(
        elem.raw_line
            .find(char::is_whitespace)
            .unwrap_or(elem.raw_line.len()),
    );
    let mut line = String::from(name);
    for node in &mut out.nodes[..count] {
        let trimmed = tail.trim_start();
        line.push_str(&tail[..tail.len() - trimmed.len()]);
        let (token, rest) =
            trimmed.split_at(trimmed.find(char::is_whitespace).unwrap_or(trimmed.len()));
        if !token.eq_ignore_ascii_case(node) {
            return None;
        }
        let representative = placements[nodes.id(node)].fixed_node()?;
        *node = nodes.names[representative].clone();
        line.push_str(node);
        tail = rest;
    }
    line.push_str(tail);
    out.raw_line = line;
    Some(out)
}

fn observed_passives(subckt: &Subcircuit) -> BTreeMap<String, &str> {
    let mut probed = BTreeMap::new();
    for elem in subckt.elements.iter().filter(|elem| !elem.is_text_only()) {
        for argument in passive_probe_names(&elem.raw_line) {
            probed
                .entry(argument.to_ascii_lowercase())
                .or_insert(elem.name.as_str());
        }
    }
    probed
}

fn new_name(prefix: char, names: &mut BTreeSet<String>, counter: &mut usize) -> String {
    loop {
        *counter += 1;
        let name = format!("{prefix}lump_{counter:04}");
        if names.insert(name.to_ascii_lowercase()) {
            return name;
        }
    }
}

fn passive(
    kind: char,
    endpoints: [usize; 2],
    value: f64,
    nodes: &Nodes,
    names: &mut BTreeSet<String>,
    counter: &mut usize,
) -> Element {
    Element {
        name: new_name(kind, names, counter),
        element_type: kind.to_string(),
        nodes: endpoints
            .into_iter()
            .map(|node| nodes.names[node].clone())
            .collect(),
        value: Some(value),
        model: String::new(),
        params: BTreeMap::new(),
        raw_line: String::new(),
    }
}

struct Feedthrough {
    resistors: Vec<(usize, usize, f64)>,
    placements: Vec<Placement>,
}

/// Eliminates interior conductance rows in increasing degree order. The
/// recorded eliminated rows recover each interior node's harmonic weights.
fn feedthrough(
    island: &Island<'_>,
    left: usize,
    right: usize,
    tap: Option<usize>,
) -> Option<Feedthrough> {
    let retained = [left, right, tap.unwrap_or(right)];
    let retained_count = if tap.is_some() { 3 } else { 2 };
    let local = retained.map(|node| {
        island
            .nodes
            .binary_search(&node)
            .expect("node in its own island")
    });
    let count = island.nodes.len();
    let mut adjacency = vec![BTreeMap::<usize, f64>::new(); count];
    for &(a, b, elem) in &island.resistors {
        if a == b {
            continue;
        }
        let a = island.nodes.binary_search(&a).ok()?;
        let b = island.nodes.binary_search(&b).ok()?;
        let conductance = multiplier(elem)? / elem.value?;
        if !conductance.is_finite() || conductance <= 0.0 {
            return None;
        }
        *adjacency[a].entry(b).or_default() += conductance;
        *adjacency[b].entry(a).or_default() += conductance;
    }

    let mut queue: BinaryHeap<_> = (0..count)
        .filter(|node| !local.contains(node))
        .map(|node| Reverse((adjacency[node].len(), node)))
        .collect();
    let mut eliminated = Vec::with_capacity(count - retained_count);
    while let Some(Reverse((degree, node))) = queue.pop() {
        if degree == 0 || adjacency[node].len() != degree {
            continue;
        }
        let neighbors: Vec<_> = std::mem::take(&mut adjacency[node]).into_iter().collect();
        let total: f64 = neighbors.iter().map(|(_, weight)| weight).sum();
        if !total.is_finite() || total <= 0.0 {
            return None;
        }
        for (index, &(a, ga)) in neighbors.iter().enumerate() {
            adjacency[a].remove(&node);
            for &(b, gb) in &neighbors[index + 1..] {
                let conductance = ga * (gb / total);
                *adjacency[a].entry(b).or_default() += conductance;
                *adjacency[b].entry(a).or_default() += conductance;
            }
            if !local.contains(&a) {
                queue.push(Reverse((adjacency[a].len(), a)));
            }
        }
        eliminated.push((node, total, neighbors));
    }
    if eliminated.len() != count - retained_count {
        return None;
    }

    let pairs: &[(usize, usize)] = if tap.is_some() {
        if adjacency[local[0]].get(&local[1]).is_some_and(|&g| g > 0.0) {
            return None;
        }
        &[(0, 2), (1, 2)]
    } else {
        &[(0, 1)]
    };
    let mut resistors = Vec::new();
    for &(a, b) in pairs {
        let resistance = adjacency[local[a]].get(&local[b])?.recip();
        if !resistance.is_finite() || resistance <= 0.0 {
            return None;
        }
        resistors.push((retained[a], retained[b], resistance));
    }

    let mut weights = vec![[0.0; 3]; count];
    for (coordinate, &node) in local[..retained_count].iter().enumerate() {
        weights[node][coordinate] = 1.0;
    }
    for (node, total, neighbors) in eliminated.into_iter().rev() {
        let mut row = [0.0; 3];
        for (neighbor, conductance) in neighbors {
            for (weight, &contribution) in row.iter_mut().zip(&weights[neighbor]) {
                *weight += contribution * (conductance / total);
            }
        }
        let sum: f64 = row.iter().sum();
        weights[node] = row.map(|weight| weight / sum);
    }
    let placements = weights
        .into_iter()
        .map(|row| Placement::split(retained, row))
        .collect();
    Some(Feedthrough {
        resistors,
        placements,
    })
}

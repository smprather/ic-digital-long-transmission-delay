use crate::graph::RcElement;
use crate::merge::linear_resistance;
use crate::parser::{
    Element, Subcircuit, element_node_count, instance_pin_count, passive_probe_names,
    probe_arguments, text_only_element,
};
use crate::star::{effective_resistances, fit_error, fit_spokes};
use crate::value::{format_netlist_value, parse_value};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap};

/// A fitted spoke below this is a short; keep it positive for the simulator.
const MIN_SPOKE: f64 = 1e-6;

#[derive(Debug, PartialEq, Eq)]
pub struct LumpedGroup {
    pub survivor: String,
    pub members: Vec<String>,
}

#[derive(Debug, PartialEq)]
pub struct LumpReduction {
    pub subcircuit: Subcircuit,
    pub groups: Vec<LumpedGroup>,
    pub stars: Vec<StarSummary>,
}

#[derive(Debug, PartialEq)]
pub struct StarSummary {
    pub center: String,
    pub endpoints: usize,
    pub residual: f64,
    pub unmatched: f64,
}

/// Collapses resistor-connected LPE nodes. Islands with two endpoints retain
/// their DC-equivalent resistance and distribute capacitance using the
/// internal voltages under unit DC excitation. Islands with three or more
/// endpoints become a fitted star.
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
    reduce_islands(subckt, protected, threshold, report, false)
}

/// Short extracted wires for a static CMOS cell while keeping independent
/// external nets distinct. An island that would join boundary nets is an error.
pub fn reduce_ideal_cell(
    subckt: &Subcircuit,
    protected: &BTreeSet<String>,
    report: bool,
) -> Result<LumpReduction, String> {
    reduce_islands(subckt, protected, None, report, true)
}

fn reduce_islands(
    subckt: &Subcircuit,
    protected: &BTreeSet<String>,
    threshold: Option<f64>,
    report: bool,
    ideal: bool,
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
        if ideal && nominal_resistance(elem, left, right).is_none() {
            return Err(format!(
                "{}: ideal-cell needs a numeric linear resistor",
                elem.name
            ));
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

    let mut roots: Vec<_> = (0..nodes.names.len())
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
    let mut voltage_conflicts = BTreeSet::new();
    for elem in &subckt.elements {
        if elem.element_type == "R" || numeric_cap(elem).is_some() {
            continue;
        }
        let count = device_terminal_count(elem);
        observed.extend(elem.nodes[count..].iter().map(|node| nodes.id(node)));
        if threshold.is_none() && (!ideal || count == 0) {
            let terminals = terminal_count(elem);
            boundary.extend(elem.nodes[..terminals].iter().map(|node| nodes.id(node)));
        }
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
    let mut star_resistors = Vec::new();
    let mut star_roots = BTreeMap::new();
    let mut stars = Vec::new();
    let mut node_names: BTreeSet<String> = nodes
        .names
        .iter()
        .map(|name| name.to_ascii_lowercase())
        .collect();
    let mut center_counter = 0;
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
        if ideal && (external.len() > 1 || voltage_conflicts.contains(root)) {
            let endpoints: Vec<_> = external
                .iter()
                .map(|&node| nodes.names[node].as_str())
                .collect();
            return Err(format!(
                "ideal-cell cannot short distinct boundary nodes: {}",
                endpoints.join(", ")
            ));
        }
        let reason = if threshold.is_some() && external.len() > 1 {
            "threshold-selected resistor cluster touches more than one boundary"
        } else if threshold.is_none()
            && !ideal
            && island
                .resistors
                .iter()
                .any(|&(_, _, elem)| finite_conductance(elem).is_none())
        {
            "island resistance has no finite positive value"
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
                    if island
                        .nodes
                        .iter()
                        .any(|node| !boundary.contains(node) && observed.contains(node))
                    {
                        "interior node referenced by a retained device or directive"
                    } else if let Some(model) = feedthrough(island, left, right) {
                        for (&node, placement) in island.nodes.iter().zip(model.placements) {
                            placements[node] = placement;
                        }
                        feedthroughs.extend(model.resistors);
                        continue;
                    } else {
                        "resistance cannot be represented by a numeric pi model"
                    }
                }
                _ => {
                    if island
                        .nodes
                        .iter()
                        .any(|node| !boundary.contains(node) && observed.contains(node))
                    {
                        "interior node referenced by a retained device or directive"
                    } else if let Some(model) = star_model(
                        island,
                        &external,
                        &mut nodes,
                        &mut node_names,
                        &mut center_counter,
                    ) {
                        for (&node, row) in island.nodes.iter().zip(&model.weights) {
                            placements[node] = Placement::split(&external, row);
                        }
                        placements.push(Placement::Fixed(model.center));
                        roots.push(model.center);
                        star_resistors.extend(model.resistors);
                        star_roots.insert(*root, stars.len());
                        stars.push(StarSummary {
                            center: nodes.names[model.center].clone(),
                            endpoints: external.len(),
                            residual: model.residual,
                            unmatched: 0.0,
                        });
                        continue;
                    } else {
                        "star model needs finite positive island resistances"
                    }
                }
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
                if roots[left] == roots[right]
                    && let Some(&index) = star_roots.get(&roots[left])
                {
                    stars[index].unmatched += remainder;
                } else {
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
    for (center, endpoint, resistance) in star_resistors {
        out.elements.push(passive(
            'R',
            [center, endpoint],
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
    for star in &stars {
        diagnostics.push(text_only_element(&format!(
            "* lump star: {} endpoints at {}, worst resistance error {:.3e}, \
             unmatched capacitance {} F",
            star.endpoints,
            star.center,
            star.residual,
            format_netlist_value(star.unmatched)
        )));
    }
    out.elements.extend(diagnostics);
    let groups = if report {
        contracted_groups(&nodes, &placements)
    } else {
        Vec::new()
    };
    let stars = if report { stars } else { Vec::new() };
    Ok(LumpReduction {
        subcircuit: out,
        groups,
        stars,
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

#[derive(Clone)]
enum Placement {
    Fixed(usize),
    Split(Vec<(usize, f64)>),
}

impl Placement {
    fn split(nodes: &[usize], weights: &[f64]) -> Self {
        if let Some(index) = weights.iter().position(|&weight| weight == 1.0) {
            return Self::Fixed(nodes[index]);
        }
        let mut targets = BTreeMap::<usize, f64>::new();
        for (&node, &weight) in nodes.iter().zip(weights) {
            if weight != 0.0 {
                *targets.entry(node).or_default() += weight;
            }
        }
        Self::Split(targets.into_iter().collect())
    }

    fn fixed_node(&self) -> Option<usize> {
        match self {
            Self::Fixed(node) => Some(*node),
            Self::Split(_) => None,
        }
    }

    fn weight_pairs(&self, mut visit: impl FnMut(usize, f64)) {
        match self {
            Self::Fixed(node) => visit(*node, 1.0),
            Self::Split(targets) => {
                for &(node, weight) in targets {
                    visit(node, weight);
                }
            }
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
    let mut conserved = 0.0;
    if roots[left] == roots[right]
        && (placements[left].fixed_node().is_none() || placements[right].fixed_node().is_none())
    {
        // The projected plate voltage difference determines the capacitance
        // among retained terminals. Keep the pairs that require positive caps.
        let mut difference = BTreeMap::<usize, f64>::new();
        placements[left].weight_pairs(|node, weight| {
            *difference.entry(node).or_default() += weight;
        });
        placements[right].weight_pairs(|node, weight| {
            *difference.entry(node).or_default() -= weight;
        });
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
    let mut first = Vec::new();
    placements[left].weight_pairs(|node, weight| first.push((node, weight)));
    let mut second = Vec::new();
    placements[right].weight_pairs(|node, weight| second.push((node, weight)));
    for (a, weight_a) in first {
        for &(b, weight_b) in &second {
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

fn finite_conductance(elem: &Element) -> Option<f64> {
    let conductance = multiplier(elem)? / elem.value?;
    (conductance.is_finite() && conductance > 0.0).then_some(conductance)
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

fn terminal_count(elem: &Element) -> usize {
    let count = match elem.element_type.as_str() {
        "X" => instance_pin_count(&elem.raw_line),
        // The parser appends V(...) probe references after the real terminals,
        // so a held capacitor still has exactly two of them.
        "C" => 2,
        _ => element_node_count(&elem.element_type).unwrap_or(elem.nodes.len()),
    };
    count.min(elem.nodes.len())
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

fn new_center_name(names: &mut BTreeSet<String>, counter: &mut usize) -> String {
    loop {
        *counter += 1;
        let name = format!("lump_center_{counter:04}");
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

struct Elimination {
    conductance: Vec<Vec<f64>>,
    weights: Vec<Vec<f64>>,
}

/// Eliminates every node except `endpoints` in increasing degree order. The
/// dense terminal conductances and the recorded eliminated rows recover each
/// node's harmonic weights over the endpoints.
fn eliminate(island: &Island<'_>, endpoints: &[usize]) -> Option<Elimination> {
    let local: Vec<usize> = endpoints
        .iter()
        .map(|&node| island.nodes.binary_search(&node).ok())
        .collect::<Option<_>>()?;
    let count = island.nodes.len();
    let retained_count = local.len();
    let mut adjacency = vec![BTreeMap::<usize, f64>::new(); count];
    for &(a, b, elem) in &island.resistors {
        if a == b {
            continue;
        }
        let a = island.nodes.binary_search(&a).ok()?;
        let b = island.nodes.binary_search(&b).ok()?;
        let conductance = finite_conductance(elem)?;
        *adjacency[a].entry(b).or_default() += conductance;
        *adjacency[b].entry(a).or_default() += conductance;
    }

    let mut queue: BinaryHeap<_> = (0..count)
        .filter(|node| !local.contains(node))
        .map(|node| Reverse((adjacency[node].len(), node)))
        .collect();
    let mut eliminated = Vec::with_capacity(count.saturating_sub(retained_count));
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

    let mut conductance = vec![vec![0.0; retained_count]; retained_count];
    for (row, &node) in local.iter().enumerate() {
        for (&neighbor, &value) in &adjacency[node] {
            let column = local.iter().position(|&candidate| candidate == neighbor)?;
            conductance[row][column] = -value;
        }
    }
    for (row, values) in conductance.iter_mut().enumerate() {
        let off_diagonal: f64 = values.iter().sum();
        values[row] = -off_diagonal;
    }

    let mut weights = vec![vec![0.0; retained_count]; count];
    for (coordinate, &node) in local.iter().enumerate() {
        weights[node][coordinate] = 1.0;
    }
    for (node, total, neighbors) in eliminated.into_iter().rev() {
        let mut row = vec![0.0; retained_count];
        for (neighbor, conductance) in neighbors {
            for (weight, &contribution) in row.iter_mut().zip(&weights[neighbor]) {
                *weight += contribution * (conductance / total);
            }
        }
        let sum: f64 = row.iter().sum();
        weights[node] = row.into_iter().map(|weight| weight / sum).collect();
    }
    Some(Elimination {
        conductance,
        weights,
    })
}

struct StarModel {
    center: usize,
    resistors: Vec<(usize, usize, f64)>,
    weights: Vec<Vec<f64>>,
    residual: f64,
}

/// Fits a star to an island with three or more endpoints. Adds the centre node
/// to `nodes` and reserves its generated name against every node name.
fn star_model(
    island: &Island<'_>,
    endpoints: &[usize],
    nodes: &mut Nodes,
    node_names: &mut BTreeSet<String>,
    counter: &mut usize,
) -> Option<StarModel> {
    let elimination = eliminate(island, endpoints)?;
    let effective = effective_resistances(&elimination.conductance)?;
    let (mut spokes, _) = fit_spokes(&effective)?;
    for spoke in &mut spokes {
        if !spoke.is_finite() || *spoke <= 0.0 {
            *spoke = MIN_SPOKE;
        }
    }
    let residual = fit_error(&effective, &spokes);
    if !residual.is_finite() {
        return None;
    }
    let center_name = new_center_name(node_names, counter);
    nodes.add(&center_name);
    let center = nodes.id(&center_name);
    let resistors = endpoints
        .iter()
        .zip(spokes)
        .map(|(&endpoint, resistance)| (center, endpoint, resistance))
        .collect();
    Some(StarModel {
        center,
        resistors,
        weights: elimination.weights,
        residual,
    })
}

fn feedthrough(island: &Island<'_>, left: usize, right: usize) -> Option<Feedthrough> {
    let endpoints = [left, right];
    let elimination = eliminate(island, &endpoints)?;
    let resistance = (-elimination.conductance[0][1]).recip();
    if !resistance.is_finite() || resistance <= 0.0 {
        return None;
    }
    let placements = elimination
        .weights
        .into_iter()
        .map(|row| Placement::split(&endpoints, &row))
        .collect();
    Some(Feedthrough {
        resistors: vec![(left, right, resistance)],
        placements,
    })
}

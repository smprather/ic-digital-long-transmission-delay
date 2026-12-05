use rcreduce::graph::{RcElement, RcGraph};
use rcreduce::ticer::{
    TicerOptions, TicerRetention, compute_tau, reduce_ticer, reduce_ticer_with_options,
};
use std::collections::BTreeSet;

fn graph(ports: &[&str]) -> RcGraph {
    RcGraph::new(ports.iter().map(|port| (*port).to_string()).collect(), None)
}

fn approx(left: f64, right: f64) {
    assert!(
        (left - right).abs() <= right.abs() * 1e-9,
        "{left} != {right}"
    );
}

fn reduce_approximately(g: &mut RcGraph, tau_threshold: f64, max_fill: usize) {
    reduce_ticer_with_options(
        g,
        TicerOptions {
            tau_threshold,
            max_fill,
            approximate: true,
            explain: false,
        },
    );
}

#[test]
fn default_ticer_retains_a_midpoint_if_the_projected_capacitance_would_be_negative() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 0.01, "a", "x"));
    g.add_element(RcElement::new("R2", "R", 0.01, "b", "x"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "x", "0"));

    reduce_ticer(&mut g, 1e-14, 6);

    assert!(g.nodes.contains("x"));
    assert_eq!(g.elements.len(), 3);
}

#[test]
fn existing_coupling_can_absorb_a_negative_capacitance_contribution() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 0.01, "a", "x"));
    g.add_element(RcElement::new("R2", "R", 0.01, "b", "x"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "x", "0"));
    g.add_element(RcElement::new("C2", "C", 0.5e-12, "a", "b"));

    reduce_ticer(&mut g, 1e-14, 6);

    let capacitance = |a, b| {
        g.elements_between(a, b)
            .iter()
            .filter(|element| element.etype == "C")
            .map(|element| element.value)
            .sum::<f64>()
    };
    assert!(!g.nodes.contains("x"));
    assert!((capacitance("a", "b") - 0.25e-12).abs() < 1e-26);
    assert!((capacitance("a", "0") - 0.5e-12).abs() < 1e-26);
    assert!((capacitance("b", "0") - 0.5e-12).abs() < 1e-26);
}

#[test]
fn ticer_retries_a_node_when_a_later_elimination_adds_needed_coupling() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 0.01, "a", "x"));
    g.add_element(RcElement::new("R2", "R", 0.01, "b", "x"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "x", "0"));
    g.add_element(RcElement::new("R3", "R", 0.02, "a", "y"));
    g.add_element(RcElement::new("C2", "C", 0.5e-12, "y", "b"));

    reduce_ticer(&mut g, 1e-12, 6);

    assert!(!g.nodes.contains("x"));
    assert!(!g.nodes.contains("y"));
}

#[test]
fn ticer_explains_why_internal_nodes_remain() {
    let mut g = graph(&["a", "b", "c"]);
    g.add_element(RcElement::new("R1", "R", 1.0, "a", "x"));
    g.add_element(RcElement::new("R2", "R", 1.0, "b", "x"));
    g.add_element(RcElement::new("R3", "R", 1.0, "c", "x"));
    g.add_element(RcElement::new("R4", "R", 1.0, "a", "y"));
    g.add_element(RcElement::new("R5", "R", 1.0, "b", "y"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "y", "0"));
    g.add_element(RcElement::new("R6", "R", 1.0, "b", "z"));
    g.add_element(RcElement::new("C2", "C", 1.0, "z", "0"));

    let retained = reduce_ticer_with_options(
        &mut g,
        TicerOptions {
            tau_threshold: 1e-9,
            max_fill: 2,
            approximate: false,
            explain: true,
        },
    );

    assert_eq!(retained.len(), 3);
    assert_eq!(retained["x"], TicerRetention::FillLimit);
    assert_eq!(retained["y"], TicerRetention::CapacitanceProjection);
    assert_eq!(retained["z"], TicerRetention::TimeConstant);
}

#[test]
fn a_supply_capacitor_keeps_its_other_plate() {
    let mut g = RcGraph::new(
        ["a", "vdd"].map(str::to_owned).to_vec(),
        Some(BTreeSet::from(["0".to_owned(), "vdd".to_owned()])),
    );
    g.add_element(RcElement::new("R1", "R", 1.0, "a", "x"));
    g.add_element(RcElement::new("C1", "C", 1e-15, "x", "vdd"));
    g.add_element(RcElement::new("C2", "C", 1e-15, "a", "0"));

    let mut approximate = g.clone();
    reduce_ticer(&mut g, 1e-14, 6);
    reduce_approximately(&mut approximate, 1e-14, 6);

    for reduced in [&g, &approximate] {
        assert!(!reduced.nodes.contains("x"));
        approx(reduced.elements_between("a", "vdd")[0].value, 1e-15);
        assert_eq!(reduced.elements["C2"].value, 1e-15);
    }
}

#[test]
fn ticer_collapses_a_resistor_only_chain() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "x"));
    g.add_element(RcElement::new("R2", "R", 200.0, "b", "x"));

    reduce_ticer(&mut g, 1e-14, 6);

    assert!(!g.nodes.contains("x"));
    approx(g.elements_between("a", "b")[0].value, 300.0);
}

#[test]
fn unrepresentable_resistance_keeps_both_resistive_paths() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", f64::MAX, "a", "x"));
    g.add_element(RcElement::new("R2", "R", f64::MAX, "b", "x"));
    g.add_element(RcElement::new("C1", "C", 1e-310, "x", "0"));

    reduce_ticer(&mut g, 1e14, 6);

    assert!(g.nodes.contains("x"));
    assert_eq!(g.elements.len(), 3);
}

#[test]
fn computes_tau() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "n1", "0"));
    approx(compute_tau(&g, "n1"), 1e-10);

    let mut g = graph(&["a", "b", "c"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    g.add_element(RcElement::new("R2", "R", 100.0, "b", "n1"));
    g.add_element(RcElement::new("C1", "C", 2e-12, "n1", "0"));
    approx(compute_tau(&g, "n1"), 1e-10);

    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    assert_eq!(compute_tau(&g, "n1"), f64::INFINITY);

    let mut g = graph(&["a"]);
    g.add_element(RcElement::new("C1", "C", 1e-12, "n1", "0"));
    g.ensure_node("n1");
    assert_eq!(compute_tau(&g, "n1"), f64::INFINITY);
}

#[test]
fn eliminates_degree_one_and_two_nodes() {
    let mut g = graph(&["a"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "n1", "0"));
    reduce_ticer(&mut g, 1e-6, 6);
    assert!(!g.nodes.contains("n1"));

    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    g.add_element(RcElement::new("R2", "R", 200.0, "n1", "b"));
    reduce_ticer(&mut g, 1e-6, 6);
    assert!(!g.nodes.contains("n1"));
    let resistors: Vec<_> = g
        .elements
        .values()
        .filter(|elem| elem.etype == "R")
        .collect();
    assert_eq!(resistors.len(), 1);
    approx(resistors[0].value, 300.0);
}

#[test]
fn eliminates_degree_three_y_to_delta() {
    let mut g = graph(&["p1", "p2", "p3"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "p1", "center"));
    g.add_element(RcElement::new("R2", "R", 100.0, "p2", "center"));
    g.add_element(RcElement::new("R3", "R", 100.0, "p3", "center"));
    reduce_ticer(&mut g, 1.0, 6);
    assert!(!g.nodes.contains("center"));
    let resistors: Vec<_> = g
        .elements
        .values()
        .filter(|elem| elem.etype == "R")
        .collect();
    assert_eq!(resistors.len(), 3);
    for resistor in resistors {
        approx(resistor.value, 300.0);
    }
}

#[test]
fn threshold_and_ports_block_elimination() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 1e6, "a", "n1"));
    g.add_element(RcElement::new("C1", "C", 1e-6, "n1", "0"));
    reduce_ticer(&mut g, 0.5, 6);
    assert!(g.nodes.contains("n1"));

    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "b"));
    g.add_element(RcElement::new("C1", "C", 1e-15, "a", "0"));
    reduce_ticer(&mut g, 1.0, 6);
    assert!(g.nodes.contains("a"));
    assert!(g.nodes.contains("b"));
}

#[test]
fn redistributes_capacitance() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    g.add_element(RcElement::new("R2", "R", 100.0, "n1", "b"));
    g.add_element(RcElement::new("C1", "C", 2e-12, "n1", "0"));
    reduce_approximately(&mut g, 1.0, 6);
    assert!(!g.nodes.contains("n1"));
    let total_cap: f64 = g
        .elements
        .values()
        .filter(|elem| elem.etype == "C")
        .map(|elem| elem.value)
        .sum();
    approx(total_cap, 2e-12);
}

#[test]
fn redistributed_capacitance_never_lands_on_ground() {
    // A node dangling off ground contributes nothing at the ports, and its
    // capacitance must not come back as a ground-to-ground self loop.
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "b"));
    g.add_element(RcElement::new("Rsub", "R", 1.0, "0", "sub"));
    g.add_element(RcElement::new("Csub", "C", 1e-15, "sub", "0"));
    reduce_ticer(&mut g, 1e-12, 6);

    assert!(!g.nodes.contains("sub"));
    for elem in g.elements.values() {
        assert_ne!(elem.node_a, elem.node_b, "self loop: {}", elem.name);
    }
}

#[test]
fn new_ground_capacitance_uses_an_existing_ground_net() {
    // With VSS as the only ground net, redistribution must tie to VSS rather
    // than inventing a net 0 that the netlist never mentions.
    let mut ground = BTreeSet::new();
    ground.insert("VSS".to_string());
    let mut g = RcGraph::new(
        ["in", "out", "VSS"].iter().map(|p| p.to_string()).collect(),
        Some(ground),
    );
    g.add_element(RcElement::new("R1", "R", 100.0, "in", "n1"));
    g.add_element(RcElement::new("R2", "R", 100.0, "n1", "out"));
    g.add_element(RcElement::new("C1", "C", 1e-15, "n1", "VSS"));
    reduce_approximately(&mut g, 1e-12, 6);

    assert!(!g.nodes.contains("0"));
    assert!(!g.nodes.contains("n1"));
    let ground_caps: f64 = g
        .elements
        .values()
        .filter(|e| e.etype == "C" && (e.node_a == "VSS" || e.node_b == "VSS"))
        .map(|e| e.value)
        .sum();
    approx(ground_caps, 1e-15);
}

#[test]
fn coupling_capacitance_stays_coupled_to_the_far_node() {
    // Eliminating n1 must not strip n2 of the charge it shared with n1.
    let mut g = graph(&["in", "out"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "in", "n1"));
    g.add_element(RcElement::new("R2", "R", 100.0, "n1", "out"));
    g.add_element(RcElement::new("Cc", "C", 5e-15, "n1", "n2"));
    g.add_element(RcElement::new("R3", "R", 1e6, "n2", "out"));
    g.add_element(RcElement::new("C2", "C", 1e-15, "n2", "0"));
    reduce_approximately(&mut g, 1e-12, 6);

    assert!(!g.nodes.contains("n1"));
    approx(g.total_capacitance_at("n2"), 6e-15);
}

#[test]
fn eliminated_series_resistors_carry_temperature_coefficients() {
    let mut g = graph(&["in", "out"]);
    let params = || {
        let mut p = std::collections::BTreeMap::new();
        p.insert("TC1".to_string(), "0.0001".to_string());
        p
    };
    g.add_element(RcElement::with_model_params(
        "R1",
        "R",
        100.0,
        "in",
        "n1",
        "",
        params(),
    ));
    g.add_element(RcElement::with_model_params(
        "R2",
        "R",
        300.0,
        "n1",
        "out",
        "",
        params(),
    ));
    reduce_ticer(&mut g, 1e-12, 6);

    let merged = g
        .elements
        .values()
        .find(|e| e.etype == "R")
        .expect("series resistor survives");
    approx(merged.value, 400.0);
    approx(merged.params["TC1"].parse().unwrap(), 0.0001);
}

#[test]
fn never_creates_a_negative_or_infinite_resistance() {
    // Gaussian elimination on a positive-conductance network is a Schur
    // complement of an M-matrix, so replacement conductances g_i*g_j/g_sum stay
    // positive. This pins that property against wildly spread conductances,
    // where any cancellation bug would show up first.
    let mut seed = 0x5eed_1234u64;
    let mut next = move || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        (seed >> 11) as f64 / (1u64 << 53) as f64
    };

    for trial in 0..200 {
        let degree = 3 + trial % 6;
        let ports: Vec<String> = (0..degree).map(|i| format!("p{i}")).collect();
        let mut g = RcGraph::new(ports.clone(), None);
        for (i, port) in ports.iter().enumerate() {
            let r = 10f64.powf(next() * 11.0 - 4.0);
            g.add_element(RcElement::new(&format!("R{i}"), "R", r, port, "ctr"));
        }
        g.add_element(RcElement::new("Cc", "C", 1e-15, "ctr", "0"));
        reduce_approximately(&mut g, 1.0, 10_000);
        assert!(!g.nodes.contains("ctr"), "trial {trial}");

        for elem in g.elements.values() {
            assert!(
                elem.value.is_finite(),
                "trial {trial}: {} is not finite ({})",
                elem.name,
                elem.value
            );
            if elem.etype == "R" {
                assert!(
                    elem.value > 0.0,
                    "trial {trial}: negative resistance {} = {}",
                    elem.name,
                    elem.value
                );
            }
        }
    }
}

#[test]
fn refuses_to_eliminate_through_a_non_positive_resistance() {
    // Extraction tools do emit these. Eliminating through one produced an
    // infinite replacement that formatted as a saturated integer.
    for bad in [-50.0, 0.0] {
        let mut g = graph(&["A", "B"]);
        g.add_element(RcElement::new("Rbad", "R", bad, "A", "n1"));
        g.add_element(RcElement::new("Rok", "R", 100.0, "n1", "B"));
        g.add_element(RcElement::new("C1", "C", 1e-15, "n1", "0"));
        reduce_ticer(&mut g, 1.0, 6);

        assert!(g.nodes.contains("n1"), "n1 should survive for R={bad}");
        assert_eq!(
            g.elements.len(),
            3,
            "network should be untouched for R={bad}"
        );
        for elem in g.elements.values() {
            assert!(elem.value.is_finite());
        }
    }
}

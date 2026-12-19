use rcreduce::lump::{reduce_lump, reduce_lump_with_report};
use rcreduce::parser::{Subcircuit, parse_file};
use std::collections::BTreeSet;
use std::fs;

fn cell(name: &str, body: &str, ports: &str) -> Subcircuit {
    let path = std::env::temp_dir().join(format!("rcreduce-{}-{name}.spice", std::process::id()));
    fs::write(&path, format!(".SUBCKT cell {ports}\n{body}\n.ENDS cell\n")).unwrap();
    let circuit = parse_file(&path).unwrap().subcircuits.remove(0);
    fs::remove_file(path).unwrap();
    circuit
}

fn value_between(cell: &Subcircuit, kind: &str, left: &str, right: &str) -> f64 {
    cell.elements
        .iter()
        .filter(|part| {
            part.element_type == kind
                && (part.nodes == [left, right] || part.nodes == [right, left])
        })
        .map(|part| part.value.unwrap())
        .sum()
}

#[test]
fn contracts_one_terminal_islands_and_keeps_endpoint_capacitance() {
    let original = cell(
        "lump-endpoints",
        "R1 A a.t1 10\nR2 VDD vdd.t1 R={rv}\nR3 VSS vss.t1 0\n\
         C1 a.t1 vdd.t1 2p\nC2 A VDD 3p m=2\nC3 vdd.t1 vss.t1 7p\n\
         C4 Y y.t1 8p\nR4 Y y.t1 10\nC5 Y isolated 2p\n\
         X1 y.t1 a.T1 vdd.t1 vdd.T1 pmos W=1u\nB1 Y 0 V=V(a.t1)",
        "A Y VDD VSS",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert_eq!(result.ports, original.ports);
    assert_eq!(value_between(&result, "R", "Y", "y.t1"), 10.0);
    assert_eq!(value_between(&result, "R", "A", "a.t1"), 10.0);
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R2 VDD vdd.t1 R={rv}")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "X1 y.t1 a.t1 vdd.t1 vdd.t1 pmos W=1u")
    );
    assert_eq!(value_between(&result, "C", "Y", "y.t1"), 8e-12);
    assert_eq!(value_between(&result, "C", "A", "VDD"), 6e-12);
    assert_eq!(value_between(&result, "C", "a.t1", "vdd.t1"), 2e-12);
    // The zero-ohm VSS tap has no finite conductance, so its island is kept.
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R3 VSS vss.t1 0")
    );
    assert_eq!(value_between(&result, "C", "vdd.t1", "vss.t1"), 7e-12);
    assert_eq!(value_between(&result, "C", "Y", "isolated"), 2e-12);
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "B1 Y 0 V=V(a.t1)")
    );
}

fn star_spokes(cell: &Subcircuit, endpoints: &[&str]) -> std::collections::BTreeMap<String, f64> {
    let mut spokes = std::collections::BTreeMap::new();
    for part in cell.elements.iter().filter(|part| part.element_type == "R") {
        let inside: Vec<_> = part
            .nodes
            .iter()
            .filter(|node| endpoints.contains(&node.as_str()))
            .collect();
        if inside.len() == 1 {
            *spokes.entry(inside[0].clone()).or_insert(0.0) += part.value.unwrap();
        }
    }
    spokes
}

#[test]
fn star_models_a_three_terminal_island() {
    let original = cell(
        "lump-star",
        "R1 A x 10\nR2 B x 20\nR3 C x 30\nC1 x 0 2p",
        "A B C",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let spokes = star_spokes(&result, &["A", "B", "C"]);

    assert_eq!(spokes.len(), 3);
    assert!((spokes["A"] - 10.0).abs() < 1e-9);
    assert!((spokes["B"] - 20.0).abs() < 1e-9);
    assert!((spokes["C"] - 30.0).abs() < 1e-9);
    let ground: f64 = ["A", "B", "C"]
        .iter()
        .map(|node| value_between(&result, "C", node, "0"))
        .sum();
    assert!((ground - 2e-12).abs() < 1e-25, "{ground}");
}

#[test]
fn star_absorbs_a_bypass_around_an_active_tap() {
    let original = cell(
        "lump-star-tap",
        "R1 A mid 100\nR2 mid B 100\nR3 A B 100\nX1 Y mid 0 0 nch_mac W=1u",
        "A B Y",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let spokes = star_spokes(&result, &["A", "B", "mid"]);

    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "X1 Y mid 0 0 nch_mac W=1u")
    );
    for endpoint in ["A", "B", "mid"] {
        assert!((spokes[endpoint] - 100.0 / 3.0).abs() < 1e-9, "{spokes:?}");
    }
}

#[test]
fn star_models_multiterminal_islands_and_retains_opaque_resistors() {
    let original = cell(
        "lump-star-protected",
        "R1 A x 1\nR2 B x 2\nR3 C x 3\nR4 D z 4\nR5 z Global R={r}\n\
         R6 E e.t1 5\nC1 e.t1 0 C={mixed} m=2",
        "A B C D E",
    );
    let result = reduce_lump(&original, &BTreeSet::from(["GLOBAL".into()])).unwrap();
    let spokes = star_spokes(&result, &["A", "B", "C"]);

    assert!((spokes["A"] - 1.0).abs() < 1e-9, "{spokes:?}");
    assert!((spokes["B"] - 2.0).abs() < 1e-9, "{spokes:?}");
    assert!((spokes["C"] - 3.0).abs() < 1e-9, "{spokes:?}");
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R5 z Global R={r}")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "C1 e.t1 0 C={mixed} m=2")
    );
    assert_eq!(value_between(&result, "R", "E", "e.t1"), 5.0);
}

#[test]
fn star_is_retained_when_an_island_resistor_has_no_value() {
    let original = cell(
        "lump-star-opaque",
        "R1 A x 1\nR2 B x 2\nR3 C x R={r}",
        "A B C",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "R")
            .count(),
        3
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.starts_with("* lump retained resistor island"))
    );
}

#[test]
fn star_summaries_report_endpoints_and_residual() {
    let original = cell(
        "lump-star-report",
        "R1 A x 10\nR2 B x 20\nR3 C x 30",
        "A B C",
    );
    let quiet = reduce_lump_with_report(&original, &BTreeSet::new(), None, false).unwrap();
    let report = reduce_lump_with_report(&original, &BTreeSet::new(), None, true).unwrap();
    assert!(quiet.stars.is_empty());
    assert_eq!(report.stars.len(), 1);
    assert_eq!(report.stars[0].endpoints, 3);
    assert!(report.stars[0].residual < 1e-9);
}

#[test]
fn star_reports_a_residual_for_a_four_terminal_mesh() {
    // A hub plus one low-resistance chord: no star can match R(A,B)=4 while
    // the other pairs stay at 20.
    let original = cell(
        "lump-star-mesh",
        "R1 A x 10\nR2 B x 10\nR3 C x 10\nR4 D x 10\nR5 A B 5",
        "A B C D",
    );
    let result = reduce_lump_with_report(&original, &BTreeSet::new(), None, true).unwrap();

    assert_eq!(result.stars.len(), 1);
    assert_eq!(result.stars[0].endpoints, 4);
    assert!(
        result.stars[0].residual > 0.01,
        "{}",
        result.stars[0].residual
    );
    assert!(
        result
            .subcircuit
            .elements
            .iter()
            .any(|part| part.raw_line.contains("lump star:"))
    );
}

#[test]
fn star_does_not_introduce_node_zero() {
    let original = cell(
        "lump-star-no-ground",
        "R1 A x 10\nR2 B x 20\nR3 C x 30\nC1 x s 2p\nR4 s A 5",
        "A B C",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!(
        result
            .elements
            .iter()
            .all(|part| part.nodes.iter().all(|node| node != "0"))
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.contains("lump star:"))
    );
}

#[test]
fn star_center_names_avoid_existing_nodes() {
    let original = cell(
        "lump-star-name",
        "R1 A x 10\nR2 B x 20\nR3 C x 30\nC1 x LUMP_CENTER_0001 2p",
        "A B C",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let mut nodes: Vec<&str> = result
        .elements
        .iter()
        .flat_map(|part| part.nodes.iter().map(String::as_str))
        .collect();
    nodes.sort_unstable();
    nodes.dedup();
    let center = result
        .elements
        .iter()
        .filter(|part| part.element_type == "R")
        .flat_map(|part| part.nodes.iter())
        .find(|node| {
            ["A", "B", "C"]
                .iter()
                .all(|endpoint| node.as_str() != *endpoint)
        })
        .expect("star centre");
    assert!(!center.eq_ignore_ascii_case("lump_center_0001"), "{center}");
    assert!(center.starts_with("lump_center_"), "{center}");
    assert!(nodes.len() > 3);
}

#[test]
fn star_keeps_positive_sub_microohm_spokes() {
    let original = cell(
        "lump-star-nano",
        "R1 A x 1e-9\nR2 B x 1e-9\nR3 C x 1e-9",
        "A B C",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let spokes = star_spokes(&result, &["A", "B", "C"]);

    for value in spokes.values() {
        assert!(*value < 1e-8, "{spokes:?}");
    }
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.contains("lump star:"))
    );
}

#[test]
fn lump_retains_a_zero_resistor_in_a_star_island() {
    let original = cell("lump-star-zero", "R1 A x 10\nR2 B x 10\nR3 C x 0", "A B C");
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "R")
            .count(),
        3
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.starts_with("* lump retained resistor island"))
    );
}

#[test]
fn star_keeps_a_two_device_terminal_island_as_one_resistor() {
    let original = cell(
        "lump-two-terminals",
        "X1 D G S B nch_mac W=1u\nR1 D S 10",
        "Y",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "R")
            .count(),
        1
    );
    assert_eq!(value_between(&result, "R", "D", "S"), 10.0);
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "X1 D G S B nch_mac W=1u")
    );
}

#[test]
fn held_capacitors_keep_probe_nodes_observed() {
    let original = cell(
        "lump-cap-probe",
        "R1 A x 10\nR2 B x 10\nR3 C x 10\nR4 y z 5\nR5 z D 5\n\
         C1 C y C={expr} V=V(z)",
        "A B C D",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R4 y z 5")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R5 z D 5")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.starts_with("* lump retained resistor island"))
    );
}

#[test]
fn reduces_two_boundary_feedthrough_to_pi_with_parallel_paths() {
    let original = cell(
        "lump-pi",
        "R1 IN x 100\nR2 x OUT 300\nR3 IN OUT 400\n\
         C1 x 0 4p\nC2 IN OUT 7p\nC3 x shield 8p",
        "IN OUT shield",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let resistors = result
        .elements
        .iter()
        .filter(|part| part.element_type == "R")
        .count();

    assert_eq!(resistors, 1);
    assert!((value_between(&result, "R", "IN", "OUT") - 200.0).abs() < 1e-10);
    assert!((value_between(&result, "C", "IN", "0") - 3e-12).abs() < 1e-25);
    assert!((value_between(&result, "C", "OUT", "0") - 1e-12).abs() < 1e-25);
    assert_eq!(value_between(&result, "C", "IN", "OUT"), 7e-12);
    assert!((value_between(&result, "C", "IN", "shield") - 6e-12).abs() < 1e-25);
    assert!((value_between(&result, "C", "OUT", "shield") - 2e-12).abs() < 1e-25);
}

#[test]
fn feedthrough_projection_keeps_coupling_to_a_distinct_rail() {
    let original = cell(
        "lump-pi-rail",
        "R1 A x 100\nR2 x y 100\nR3 y B 200\n\
         C1 x y 4p\nC2 y vdd 2p\nC3 x VSS 4p",
        "A B VDD VSS",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!((value_between(&result, "R", "A", "B") - 400.0).abs() < 1e-10);
    assert!(result.elements.iter().any(|element| {
        element
            .raw_line
            .contains("feedthrough capacitance remainder")
    }));
    for (left, right, expected) in [
        ("A", "B", 0.25e-12),
        ("A", "VDD", 1e-12),
        ("B", "VDD", 1e-12),
        ("A", "VSS", 3e-12),
        ("B", "VSS", 1e-12),
    ] {
        let actual = value_between(&result, "C", left, right);
        assert!(
            (actual - expected).abs() < 1e-25,
            "{left} to {right}: {actual}"
        );
    }
}

#[test]
fn reports_named_resistor_current_observations() {
    let original = cell("lump-current", "R1 a x 10\nB1 b 0 V=I(r1)", "a b");
    let err = reduce_lump(&original, &BTreeSet::new()).unwrap_err();
    assert!(err.contains("R1") && err.contains("current"), "{err}");
}

#[test]
fn keeps_individual_capacitors_used_as_current_sensors() {
    let original = cell(
        "lump-cap-current",
        "R1 a a.t1 10\nC1 a.t1 0 2p\nC2 a.t1 0 3p\nB1 b 0 V=I(c1)",
        "a b",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "C1 a.t1 0 2p")
    );
    assert_eq!(value_between(&result, "R", "a", "a.t1"), 10.0);
    // C1 stays as its own instance; C2 is projected onto the same pair.
    let total = value_between(&result, "C", "a.t1", "0");
    assert!((total - 5e-12).abs() < 1e-25, "{total}");
}

#[test]
fn star_keeps_a_wide_supply_island_from_shorting() {
    let original = cell(
        "lump-star-supply",
        "R1 VDD VSS 0.001\nR2 VDD VDDQ 1e6\nR3 VSS VDDQ 1e6\nR4 VDDQ VSSQ 1e6",
        "VDD VSS VDDQ VSSQ",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let spokes = star_spokes(&result, &["VDD", "VSS", "VDDQ", "VSSQ"]);

    let direct = value_between(&result, "R", "VDD", "VSS");
    let star =
        spokes.get("VDD").copied().unwrap_or(0.0) + spokes.get("VSS").copied().unwrap_or(0.0);
    let preserved = if spokes.is_empty() { direct } else { star };
    assert!(
        preserved > 1e-4 && preserved < 1e-2,
        "supply path was not preserved: direct={direct} star={star} {spokes:?}"
    );
}

#[test]
fn lump_retains_unreadable_resistors_when_one_endpoint_would_contract() {
    let original = cell("lump-opaque-contract", "R1 A x R={r}\nR2 A y 0", "A");
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R1 A x R={r}")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "R2 A y 0")
    );
}

#[test]
fn star_keeps_distinct_voltage_source_terminals_apart() {
    let original = cell(
        "lump-star-voltage",
        "R1 a x 10\nR2 a y 10\nV1 x 0 1\nB1 y 0 V=0",
        "a",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();
    let spokes = star_spokes(&result, &["a", "x", "y"]);

    assert!(spokes["a"] <= 1e-6 + 1e-12, "{spokes:?}");
    assert!((spokes["x"] - 10.0).abs() < 1e-6, "{spokes:?}");
    assert!((spokes["y"] - 10.0).abs() < 1e-6, "{spokes:?}");
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "V1 x 0 1")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "B1 y 0 V=0")
    );
}

#[test]
fn partial_lump_contracts_only_below_threshold_and_keeps_other_resistor_paths() {
    let original = cell(
        "partial-lump",
        "Rsmall A a.t0 0.9\nRlarge a.t0 Z 5\nRexact A.t0 y 1\n\
         Rbypassed A a.t0 100\nC1 a.t0 0 2p",
        "A Z",
    );
    let result = reduce_lump_with_report(&original, &BTreeSet::new(), Some(1.0), true).unwrap();
    let parts = &result.subcircuit.elements;

    assert_eq!(
        parts
            .iter()
            .filter(|part| part.element_type == "R")
            .map(|part| part.raw_line.as_str())
            .collect::<Vec<_>>(),
        ["Rlarge A Z 5", "Rexact A y 1"],
    );
    assert_eq!(value_between(&result.subcircuit, "C", "A", "0"), 2e-12);
    assert_eq!(result.groups.len(), 1);
    assert_eq!(result.groups[0].survivor, "A");
    assert_eq!(result.groups[0].members, ["A", "a.t0"]);
}

#[test]
fn partial_lump_protects_distinct_pins_without_replacing_the_path_by_a_pi() {
    let original = cell(
        "partial-protected",
        "R1 A x 0.2\nR2 x Z 0.3\nC1 x 0 3p",
        "A Z",
    );
    let result = reduce_lump_with_report(&original, &BTreeSet::new(), Some(1.0), true).unwrap();
    let parts = &result.subcircuit.elements;

    assert_eq!(
        parts
            .iter()
            .filter(|part| part.element_type == "R")
            .map(|part| part.raw_line.as_str())
            .collect::<Vec<_>>(),
        ["R1 A x 0.2", "R2 x Z 0.3"],
    );
    assert!(result.groups.is_empty());
    assert_eq!(value_between(&result.subcircuit, "C", "x", "0"), 3e-12);
}

#[test]
fn partial_lump_uses_effective_resistance_and_preserves_opaque_and_sensed_branches() {
    let original = cell(
        "partial-passives",
        "Rmult A x 3 m=4\nRopaque x y R={opaque} $ comment\n\
         Rprobe S z 0.5\nRparallel S z 0.2\nB1 OUT 0 V=I(Rprobe)",
        "A OUT S",
    );
    let result = reduce_lump_with_report(&original, &BTreeSet::new(), Some(1.0), true).unwrap();
    let parts = &result.subcircuit.elements;
    assert_eq!(
        parts
            .iter()
            .filter(|part| part.element_type == "R")
            .map(|part| part.raw_line.as_str())
            .collect::<Vec<_>>(),
        [
            "Ropaque A y R={opaque} $ comment",
            "Rprobe S z 0.5",
            "Rparallel S z 0.2"
        ],
    );
    assert_eq!(result.groups.len(), 1);
    assert_eq!(result.groups[0].members, ["A", "x"]);
}

#[test]
fn lump_prefers_an_internal_rail_without_a_boundary_pin() {
    let original = cell("partial-rail", "R1 x VDD 0.1\nC1 x 0 2p", "A");
    for threshold in [None, Some(1.0)] {
        let result = reduce_lump_with_report(&original, &BTreeSet::new(), threshold, true).unwrap();
        assert_eq!(value_between(&result.subcircuit, "C", "VDD", "0"), 2e-12);
        assert_eq!(result.groups[0].survivor, "VDD");
        assert_eq!(result.groups[0].members, ["VDD", "x"]);
    }
}

#[test]
fn partial_lump_keeps_node_names_used_in_opaque_resistor_expressions() {
    let original = cell(
        "partial-resistor-expression",
        "R1 A x 0.1\nR2 x y R={1+V(x)}\nR3 B z 5 ac={1+V(x)}",
        "A B",
    );
    let result = reduce_lump_with_report(&original, &BTreeSet::new(), Some(1.0), true).unwrap();
    let parts = &result.subcircuit.elements;
    assert!(
        parts
            .iter()
            .any(|part| part.raw_line == "R2 A y R={1+V(x)}")
    );
    assert!(
        parts
            .iter()
            .any(|part| part.raw_line == "R3 B z 5 ac={1+V(x)}")
    );
    assert!(parts.iter().any(|part| part.raw_line.ends_with(" A x 0")));
}

#[test]
fn full_lump_reports_only_clusters_with_a_unique_survivor_when_requested() {
    let original = cell(
        "full-lump-report",
        "R1 Z z0 10\nR2 B b0 10\nR3 P x 5\nR4 x Q 10\nC1 x 0 2p",
        "Z B P Q",
    );
    let protected = BTreeSet::new();
    let quiet = reduce_lump_with_report(&original, &protected, None, false).unwrap();
    let report = reduce_lump_with_report(&original, &protected, None, true).unwrap();
    assert_eq!(quiet.subcircuit, report.subcircuit);
    assert!(quiet.groups.is_empty());
    assert_eq!(report.groups.len(), 2);
    assert_eq!(report.groups[0].survivor, "B");
    assert_eq!(report.groups[0].members, ["B", "b0"]);
    assert_eq!(report.groups[1].survivor, "Z");
    assert_eq!(report.groups[1].members, ["Z", "z0"]);
}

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
fn contracts_lpe_taps_and_keeps_interisland_and_rail_coupling() {
    let original = cell(
        "lump-taps",
        "R1 A a.t1 10\nR2 VDD vdd.t1 R={rv}\nR3 VSS vss.t1 0\n\
         C1 a.t1 vdd.t1 2p\nC2 A VDD 3p m=2\nC3 vdd.t1 vss.t1 7p\n\
         C4 Y y.t1 8p\nR4 Y y.t1 10\nC5 Y isolated 2p\n\
         X1 y.t1 a.T1 vdd.t1 vdd.T1 pmos W=1u\nB1 Y 0 V=V(a.t1)",
        "A Y VDD VSS",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert_eq!(result.ports, original.ports);
    assert!(!result.elements.iter().any(|part| part.element_type == "R"));
    assert_eq!(value_between(&result, "C", "A", "VDD"), 8e-12);
    assert_eq!(value_between(&result, "C", "VDD", "VSS"), 7e-12);
    assert_eq!(value_between(&result, "C", "Y", "isolated"), 2e-12);
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "X1 Y A VDD VDD pmos W=1u")
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.ends_with(" A a.t1 0"))
    );
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.contains("bypassed capacitance"))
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
fn retains_multiterminal_and_opaque_feedthroughs_without_shorting_pins() {
    let original = cell(
        "lump-protected",
        "R1 A x 1\nR2 B x 2\nR3 C x 3\nR4 D z 4\nR5 z Global R={r}\n\
         R6 E e.t1 5\nC1 e.t1 0 C={mixed} m=2",
        "A B C D E",
    );
    let result = reduce_lump(&original, &BTreeSet::from(["GLOBAL".into()])).unwrap();

    let resistors: Vec<_> = result
        .elements
        .iter()
        .filter(|part| part.element_type == "R")
        .map(|part| part.name.as_str())
        .collect();
    assert_eq!(resistors, ["R1", "R2", "R3", "R4", "R5"]);
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "C1 e.t1 0 C={mixed} m=2")
    );
    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "V")
            .count(),
        1
    );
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
    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line.ends_with(" a a.t1 0"))
    );
    assert_eq!(value_between(&result, "C", "a", "0"), 3e-12);
}

#[test]
fn keeps_an_active_feedthrough_tap_at_the_center_of_a_t_model() {
    let original = cell(
        "lump-active-tap",
        "R1 A x 50\nR2 x mid 50\nR3 mid leg_b 75\nR4 leg_b B 125\n\
         C1 x 0 2p\nC2 leg_b VDD 8p\nM1 Y mid 0 0 NMOS",
        "A B Y VDD",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "M1 Y mid 0 0 NMOS")
    );
    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "R")
            .count(),
        2
    );
    assert!((value_between(&result, "R", "A", "mid") - 100.0).abs() < 1e-10);
    assert!((value_between(&result, "R", "mid", "B") - 200.0).abs() < 1e-10);
    assert_eq!(value_between(&result, "C", "A", "0"), 1e-12);
    assert_eq!(value_between(&result, "C", "mid", "0"), 1e-12);
    assert!((value_between(&result, "C", "mid", "VDD") - 5e-12).abs() < 1e-25);
    assert!((value_between(&result, "C", "B", "VDD") - 3e-12).abs() < 1e-25);
}

#[test]
fn keeps_distinct_voltage_source_terminals_out_of_the_same_lumped_node() {
    let original = cell(
        "lump-voltage-boundaries",
        "R1 a x 10\nR2 a y 10\nV1 x 0 1\nB1 y 0 V=0",
        "a",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert_eq!(value_between(&result, "R", "a", "x"), 10.0);
    assert_eq!(value_between(&result, "R", "a", "y"), 10.0);
    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "V")
            .count(),
        1
    );
}

#[test]
fn retains_feedthrough_when_a_bypass_would_make_the_t_model_inexact() {
    let original = cell(
        "lump-active-bypass",
        "R1 A mid 100\nR2 mid B 100\nR3 A B 100\nX1 Y mid 0 0 nch_mac W=1u",
        "A B Y",
    );
    let result = reduce_lump(&original, &BTreeSet::new()).unwrap();

    assert!(
        result
            .elements
            .iter()
            .any(|part| part.raw_line == "X1 Y mid 0 0 nch_mac W=1u")
    );
    assert_eq!(
        result
            .elements
            .iter()
            .filter(|part| part.element_type == "R")
            .count(),
        3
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

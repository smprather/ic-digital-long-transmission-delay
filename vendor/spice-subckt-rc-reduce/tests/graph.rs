use rcreduce::graph::{RcElement, RcGraph, from_subcircuit, to_subcircuit};
use rcreduce::parser::parse_file;
use std::collections::BTreeSet;
use std::path::PathBuf;

fn graph(ports: &[&str]) -> RcGraph {
    RcGraph::new(ports.iter().map(|port| (*port).to_string()).collect(), None)
}

fn testdata(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("testdata")
        .join(name)
}

#[test]
fn graph_operations_work() {
    let mut g = graph(&["a", "b"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "n1"));
    assert!(g.nodes.contains("a"));
    assert!(g.nodes.contains("n1"));
    assert!(g.elements.contains_key("R1"));
    assert!(g.adjacency["a"].contains("R1"));
    assert!(g.adjacency["n1"].contains("R1"));

    g.remove_element("R1");
    assert!(!g.elements.contains_key("R1"));
    assert!(!g.adjacency["a"].contains("R1"));
}

#[test]
fn graph_queries_work() {
    let mut g = graph(&[]);
    g.add_element(RcElement::new("R1", "R", 100.0, "a", "b"));
    g.add_element(RcElement::new("R2", "R", 200.0, "a", "c"));
    assert_eq!(
        g.neighbors("a"),
        BTreeSet::from(["b".to_string(), "c".to_string()])
    );
    assert_eq!(g.degree("a"), 2);

    g.add_element(RcElement::new("C1", "C", 1e-12, "a", "0"));
    assert_eq!(g.degree("a"), 3);
    assert!((g.total_capacitance_at("a") - 1e-12).abs() < 1e-21);

    g.add_element(RcElement::new("R3", "R", 300.0, "a", "b"));
    assert_eq!(g.elements_between("a", "b").len(), 2);
}

#[test]
fn internal_and_ground_detection_work() {
    let mut g = graph(&["port1"]);
    g.add_element(RcElement::new("R1", "R", 100.0, "port1", "n1"));
    g.add_element(RcElement::new("C1", "C", 1e-12, "n1", "0"));
    assert!(!g.is_internal("port1"));
    assert!(!g.is_internal("0"));
    assert!(g.is_internal("n1"));

    let mut custom = RcGraph::new(
        Vec::new(),
        Some(BTreeSet::from([
            "0".to_string(),
            "VBP".to_string(),
            "VBN".to_string(),
        ])),
    );
    custom.add_element(RcElement::new("R1", "R", 100.0, "n1", "VBP"));
    custom.add_element(RcElement::new("R2", "R", 100.0, "n2", "VBN"));
    custom.add_element(RcElement::new("R3", "R", 100.0, "n3", "GND"));
    assert!(custom.ground_nodes.contains("VBP"));
    assert!(custom.ground_nodes.contains("VBN"));
    assert!(!custom.ground_nodes.contains("GND"));
    assert!(!custom.is_internal("VBP"));
    assert!(!custom.is_internal("VBN"));
    assert!(custom.is_internal("GND"));
}

#[test]
fn new_names_are_unique() {
    let mut g = graph(&[]);
    let n1 = g.new_name("R");
    let n2 = g.new_name("R");
    assert_ne!(n1, n2);
    assert!(n1.starts_with("Rred_"));
}

#[test]
fn converts_from_and_to_subcircuit() {
    let sf = parse_file(testdata("simple_rc_chain.subckt")).unwrap();
    let g = from_subcircuit(&sf.subcircuits[0], None);
    assert!(g.port_nodes.contains("port1"));
    assert!(g.port_nodes.contains("port2"));
    assert_eq!(g.elements.len(), 5);
    assert!(g.is_internal("n1"));
    assert!(g.is_internal("n2"));

    let result = to_subcircuit(&g, &sf.subcircuits[0]);
    assert_eq!(result.name, sf.subcircuits[0].name);
    assert_eq!(result.ports, sf.subcircuits[0].ports);
    assert_eq!(result.elements.len(), sf.subcircuits[0].elements.len());
}

#[test]
fn passthrough_elements_are_preserved_and_protected() {
    let sf = parse_file(testdata("passthrough.subckt")).unwrap();
    let g = from_subcircuit(&sf.subcircuits[0], None);
    assert_eq!(g.passthrough_elements.len(), 3);
    assert_eq!(g.elements.len(), 4);
    assert!(g.port_nodes.contains("net1"));
    assert!(g.port_nodes.contains("net2"));
}

#[test]
fn spice_node_identity_is_case_insensitive() {
    use std::fs;
    let path = std::env::temp_dir().join(format!("rcreduce-case-{}.sp", std::process::id()));
    fs::write(
        &path,
        ".SUBCKT cell IN OUT\nR1 in X 1\nR2 x out 1\nC1 x gNd 1f\nB1 out GND V=1\n.ENDS\n",
    )
    .unwrap();
    let parsed = parse_file(&path).unwrap();
    let graph = from_subcircuit(&parsed.subcircuits[0], None);
    assert!(
        graph
            .elements_between("IN", "X")
            .iter()
            .any(|r| r.name == "R1")
    );
    assert!(
        graph
            .elements_between("X", "OUT")
            .iter()
            .any(|r| r.name == "R2")
    );
    assert_eq!(graph.nodes.len(), 4);
    assert_eq!(graph.ground_nodes, BTreeSet::from(["gNd".to_string()]));
}

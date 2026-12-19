use rcreduce::device_merge::merge_parallel_devices;
use rcreduce::parser::{Subcircuit, parse_file};
use rcreduce::value::parse_value;
use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

fn subckt_from_str(name: &str, body: &str, ports: &str) -> Subcircuit {
    let path =
        std::env::temp_dir().join(format!("rcreduce-dm-{}-{name}.spice", std::process::id()));
    let body = body.trim_end();
    fs::write(&path, format!(".subckt cell {ports}\n{body}\n.ends cell\n")).unwrap();
    let circuit = parse_file(&path).unwrap().subcircuits.remove(0);
    fs::remove_file(path).unwrap();
    circuit
}

fn temp_file(name: &str) -> PathBuf {
    std::env::temp_dir().join(format!("rcreduce-dm-{}-{name}", std::process::id()))
}

fn instance_param<'a>(line: &'a str, name: &str) -> &'a str {
    line.split_whitespace()
        .skip(6)
        .filter_map(|token| token.split_once('='))
        .find(|(key, _)| key.eq_ignore_ascii_case(name))
        .unwrap()
        .1
}

fn reduce_fixture(name: &str, body: &str, options: &[&str]) -> Subcircuit {
    let source = temp_file(&format!("{name}-input.spice"));
    let output = temp_file(&format!("{name}-output.spice"));
    fs::write(
        &source,
        format!(
            "* Synthetic standard-cell fixture\n.subckt cell A Y VDD VSS\n{body}\n.ends cell\n"
        ),
    )
    .unwrap();
    let status = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&source)
        .arg("-o")
        .arg(&output)
        .args(options)
        .status()
        .unwrap();
    assert!(status.success());
    let circuit = parse_file(&output).unwrap().subcircuits.remove(0);
    fs::remove_file(source).unwrap();
    fs::remove_file(output).unwrap();
    circuit
}

#[test]
fn lump_combines_parallel_inverter_fingers_by_default() {
    let body = "XN0 Y A VSS VSS sg13_lv_nmos w=1u l=0.1u m=2\n\
                XN1 Y A VSS VSS sg13_lv_nmos w=1u l=0.1u m=3\n\
                XP0 Y A VDD VDD sg13_lv_pmos w=2u l=0.1u ad=0.2p as=0.2p m=3\n\
                XP1 Y A VDD VDD sg13_lv_pmos w=2u l=0.1u ad=0.4p as=0.4p m=1";
    let merged = reduce_fixture("inv-lump", body, &["-a", "lump"]);
    assert_eq!(merged.elements.len(), 2);
    let found: Vec<_> = merged
        .elements
        .iter()
        .map(|e| instance_param(&e.raw_line, "m"))
        .collect();
    assert_eq!(found, ["5", "4"]);
    let area = parse_value(instance_param(&merged.elements[1].raw_line, "ad")).unwrap();
    assert!((area - 0.25e-12).abs() < 1e-22, "weighted area {area}");

    let unmerged = reduce_fixture(
        "inv-lump-disabled",
        body,
        &["-a", "lump", "--no-merge-devices"],
    );
    assert_eq!(unmerged.elements.len(), 4);
}

#[test]
fn ideal_cell_shorts_fet_taps_and_merges_linear_caps() {
    let body = "XN0 Y0 A VSS VSS sg13_lv_nmos w=1u l=0.1u m=2\n\
                XN1 Y1 A VSS VSS sg13_lv_nmos w=1u l=0.1u m=3\n\
                XP0 Y0 A VDD VDD sg13_lv_pmos w=2u l=0.1u\n\
                XP1 Y1 A VDD VDD sg13_lv_pmos w=2u l=0.1u\n\
                R0 Y Y0 100\n\
                R1 Y0 Y1 0\n\
                C0 Y0 VSS 2f\n\
                C1 Y1 VSS 3f\n\
                C2 Y floating 4f\n\
                C3 floating VSS 4f\n\
                C4 Y A 4f\n\
                C5 A VSS 4f";
    let reduced = reduce_fixture("ideal-cell", body, &["-a", "ideal-cell"]);
    let fets: Vec<_> = reduced
        .elements
        .iter()
        .filter(|e| e.element_type == "X")
        .collect();
    assert_eq!(fets.len(), 2);
    assert!(fets.iter().all(|e| e.nodes[0] == "Y" || e.nodes[2] == "Y"));
    assert_eq!(instance_param(&fets[0].raw_line, "m"), "5");
    assert_eq!(instance_param(&fets[1].raw_line, "m"), "2");
    assert!(!reduced.elements.iter().any(|e| e.element_type == "R"));
    let caps: Vec<_> = reduced
        .elements
        .iter()
        .filter(|e| e.element_type == "C")
        .collect();
    assert_eq!(caps.len(), 3); // A is a port and cannot be a series junction.
    let combined = caps
        .iter()
        .find(|cap| cap.nodes.contains(&"Y".to_string()) && cap.nodes.contains(&"VSS".to_string()))
        .unwrap();
    assert!((combined.value.unwrap() - 7e-15).abs() < 1e-25);
}

#[test]
fn ideal_cell_rejects_shorting_independent_ports() {
    let source = temp_file("ideal-cell-feedthrough.spice");
    let output = temp_file("ideal-cell-feedthrough-out.spice");
    fs::write(&source, ".subckt cell A Y\nR0 A Y 1\n.ends cell\n").unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&source)
        .arg("-o")
        .arg(&output)
        .args(["-a", "ideal-cell"])
        .output()
        .unwrap();
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr).contains("distinct boundary nodes"));
    fs::remove_file(source).unwrap();
}

#[test]
fn explicit_ticer_merge_retains_four_distinct_buffer_devices() {
    let body = "MN0 B A VSS VSS nmos w=1u l=0.1u m=1\n\
                MN1 B A VSS VSS nmos w=1u l=0.1u m=2\n\
                MP0 B A VDD VDD pmos w=2u l=0.1u m=1\n\
                MP1 B A VDD VDD pmos w=2u l=0.1u m=2\n\
                MN2 Y B VSS VSS nmos w=2u l=0.1u m=4\n\
                MN3 Y B VSS VSS nmos w=2u l=0.1u m=1\n\
                MP2 Y B VDD VDD pmos w=4u l=0.1u m=4\n\
                MP3 Y B VDD VDD pmos w=4u l=0.1u m=1";
    let baseline = reduce_fixture("buf-ticer-default", body, &["-a", "ticer"]);
    assert_eq!(baseline.elements.len(), 8);
    let merged = reduce_fixture(
        "buf-ticer-enabled",
        body,
        &["-a", "ticer", "--merge-devices"],
    );
    assert_eq!(merged.elements.len(), 4);
    let total: f64 = merged
        .elements
        .iter()
        .map(|e| parse_value(instance_param(&e.raw_line, "m")).unwrap())
        .sum();
    assert_eq!(total, 16.0);
}

#[test]
fn merges_identical_finfets_and_preserves_lde_asymmetry() {
    let subckt = subckt_from_str(
        "finfet-lde",
        "X0 D G S B nch_svt_mac l=12n nfin=4 nf=1 sa=30n sb=45n sca=1.2 scb=0.3 scc=0.1\n\
         X1 S G D B nch_svt_mac l=12n nfin=4 nf=1 sa=45n sb=30n sca=1.2 scb=0.3 scc=0.1\n\
         X2 D G S B nch_svt_mac l=12n nfin=4 nf=1 sa=50n sb=45n sca=1.2 scb=0.3 scc=0.1\n\
         X3 D G S B nch_svt_mac l=12n nfin=4 nf=1 sa=30n sb=45n sca=1.5 scb=0.3 scc=0.1\n",
        "D G S B",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 3);
    assert_eq!(merged.elements[0].name, "X0");
    assert_eq!(
        merged.elements[0].params.get("m").map(String::as_str),
        Some("2")
    );
    // X0 stays nfin=4 nf=1 (never folded into nf).
    assert_eq!(
        merged.elements[0].params.get("nfin").map(String::as_str),
        Some("4")
    );
    assert_eq!(
        merged.elements[0].params.get("nf").map(String::as_str),
        Some("1")
    );
}

#[test]
fn unknown_foundry_params_block_ds_flip_but_allow_same_orientation_merge() {
    let subckt = subckt_from_str(
        "unknown-param",
        "X0 D G S B nch_3nm l=10n nfin=3 custom_asym=1\n\
         X1 S G D B nch_3nm l=10n nfin=3 custom_asym=1\n\
         X2 D G S B nch_3nm l=10n nfin=3 custom_asym=1\n",
        "D G S B",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 2);
    assert_eq!(merged.elements[0].name, "X0");
    assert_eq!(
        merged.elements[0].params.get("m").map(String::as_str),
        Some("2")
    );
    assert_eq!(merged.elements[1].name, "X1");
    assert!(!merged.elements[1].params.contains_key("m"));
}

#[test]
fn junctions_weighted_average_respects_existing_m_and_never_mixes_zero_or_expr() {
    let subckt = subckt_from_str(
        "junction-mix",
        "M0 D G S B nmos w=1u l=0.1u ad=0.2p as=0.2p pd=1u ps=1u m=2\n\
         M1 D G S B nmos w=1u l=0.1u ad=0.4p as=0.4p pd=2u ps=2u m=3\n\
         M2 D G S B nmos w=1u l=0.1u ad=0 as=0.2p pd=1u ps=1u\n\
         M3 D G S B nmos w=1u l=0.1u ad={jarea} as=0.2p pd=1u ps=1u\n\
         M4 D G S B nmos w=1u l=0.1u ad={jarea} as=0.4p pd=1u ps=1u\n",
        "D G S B",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 3);

    let m0 = &merged.elements[0];
    assert_eq!(m0.params.get("m").map(String::as_str), Some("5"));
    let ad0 = parse_value(m0.params.get("ad").unwrap()).unwrap();
    let pd0 = parse_value(m0.params.get("pd").unwrap()).unwrap();
    assert!((ad0 - 0.32e-12).abs() < 1e-22, "ad0={ad0}");
    assert!((pd0 - 1.6e-6).abs() < 1e-16, "pd0={pd0}");

    // M2 (ad=0) did not merge with M0/M1 (ad>0) or M3/M4 (ad={jarea}).
    assert_eq!(merged.elements[1].name, "M2");

    // M3 and M4 matched ad={jarea} and weighted-averaged as.
    let m3 = &merged.elements[2];
    assert_eq!(m3.name, "M3");
    assert_eq!(m3.params.get("m").map(String::as_str), Some("2"));
    assert_eq!(m3.params.get("ad").map(String::as_str), Some("{jarea}"));
    let as3 = parse_value(m3.params.get("as").unwrap()).unwrap();
    assert!((as3 - 0.3e-12).abs() < 1e-22, "as3={as3}");
}

#[test]
fn skips_probed_devices_and_non_fet_four_pin_subckts() {
    let subckt = subckt_from_str(
        "probed-and-logic",
        "X0 D G S B nfet w=1u l=0.1u\n\
         X1 D G S B nfet w=1u l=0.1u\n\
         X2 D G S B nfet w=1u l=0.1u\n\
         X3 A Y VDD VSS inv_cell\n\
         X4 A Y VDD VSS inv_cell\n\
         B0 out 0 V=I(X0)\n",
        "D G S B A Y VDD VSS out",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    // X0 stays alone, X1+X2 merge, X3 and X4 (non-FET 4-pin logic subckt) stay separate, B0 stays.
    assert_eq!(merged.elements.len(), 5);
    assert_eq!(merged.elements[0].name, "X0");
    assert!(!merged.elements[0].params.contains_key("m"));
    assert_eq!(merged.elements[1].name, "X1");
    assert_eq!(
        merged.elements[1].params.get("m").map(String::as_str),
        Some("2")
    );
    assert_eq!(merged.elements[2].name, "X3");
    assert_eq!(merged.elements[3].name, "X4");

    // Explicit --fet-models opts custom 4-pin wrappers in even without w/l params.
    let merged_custom = merge_parallel_devices(&subckt, &BTreeSet::from(["inv_cell".into()]));
    assert_eq!(merged_custom.elements.len(), 4);
}

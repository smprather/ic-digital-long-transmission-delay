use rcreduce::device_merge::merge_parallel_devices;
use rcreduce::parser::{Subcircuit, parse_file};
use rcreduce::value::parse_value;
use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

fn subckt_from_str(name: &str, body: &str, ports: &str) -> Subcircuit {
    let path = std::env::temp_dir().join(format!("rcreduce-dm-{}-{name}.spice", std::process::id()));
    let body = body.trim_end();
    fs::write(&path, format!(".subckt cell {ports}\n{body}\n.ends cell\n")).unwrap();
    let circuit = parse_file(&path).unwrap().subcircuits.remove(0);
    fs::remove_file(path).unwrap();
    circuit
}

fn demo_lpe(cell_file: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../src/longhaul/demo/ihp-sg13cmos5l/lpe")
        .join(cell_file)
}

fn temp_file(name: &str) -> PathBuf {
    std::env::temp_dir().join(format!("rcreduce-dm-{}-{name}", std::process::id()))
}

fn raw_model(raw_line: &str) -> Option<&str> {
    raw_line.split_whitespace().nth(5)
}

fn raw_param<'a>(raw_line: &'a str, target: &str) -> Option<&'a str> {
    raw_line
        .split_whitespace()
        .skip(6)
        .filter_map(|tok| tok.split_once('='))
        .find(|(key, _)| key.eq_ignore_ascii_case(target))
        .map(|(_, val)| val)
}

#[test]
fn merges_sg13cmos5l_inv_16_to_two_devices_with_weighted_junctions() {
    let src = demo_lpe("sg13cmos5l_inv_16.spice");
    let out = temp_file("inv16-lump.spice");
    let status = Command::new(env!("CARGO_BIN_EXE_spice-subckt-rc-reduce"))
        .arg(&src)
        .arg("-o")
        .arg(&out)
        .args(["-a", "lump", "--short-body-to-rail"])
        .status()
        .unwrap();
    assert!(status.success());

    let parsed = parse_file(&out).unwrap();
    let subckt = &parsed.subcircuits[0];
    let fets: Vec<_> = subckt
        .elements
        .iter()
        .filter(|elem| elem.element_type == "X")
        .collect();
    assert_eq!(fets.len(), 2, "expected 2 merged FETs, got: {fets:#?}");

    for fet in &fets {
        assert_eq!(parse_value(raw_param(&fet.raw_line, "m").unwrap()).unwrap(), 16.0);
    }

    let pmos = fets
        .iter()
        .find(|fet| raw_model(&fet.raw_line) == Some("sg13_lv_pmos"))
        .expect("pmos present");
    // In canonical (VDD, A, Y, VDD) orientation, 2 outer/tap junctions carry end-finger
    // geometry (check exact weighted average against original inv_16 instance count).
    assert_eq!(pmos.nodes, vec!["VDD", "A", "Y", "VDD"]);
    let ad = parse_value(raw_param(&pmos.raw_line, "ad").unwrap()).unwrap();
    let as_val = parse_value(raw_param(&pmos.raw_line, "as").unwrap()).unwrap();
    assert!(ad > 0.2128e-12 && ad < 0.3976e-12, "ad={ad}");
    assert!(as_val > 0.2128e-12 && as_val < 0.3976e-12, "as={as_val}");

    // Opt-out preserves individual fingers.
    let out_no_merge = temp_file("inv16-no-merge.spice");
    let status = Command::new(env!("CARGO_BIN_EXE_spice-subckt-rc-reduce"))
        .arg(&src)
        .arg("-o")
        .arg(&out_no_merge)
        .args(["-a", "lump", "--short-body-to-rail", "--no-merge-devices"])
        .status()
        .unwrap();
    assert!(status.success());
    let unmerged = parse_file(&out_no_merge).unwrap();
    let unmerged_fets = unmerged.subcircuits[0]
        .elements
        .iter()
        .filter(|elem| elem.element_type == "X")
        .count();
    assert_eq!(unmerged_fets, 32);
}

#[test]
fn merges_sg13cmos5l_buf_16_stage_transistors() {
    let src = demo_lpe("sg13cmos5l_buf_16.spice");
    let out = temp_file("buf16-lump.spice");
    let status = Command::new(env!("CARGO_BIN_EXE_spice-subckt-rc-reduce"))
        .arg(&src)
        .arg("-o")
        .arg(&out)
        .args(["-a", "lump", "--short-body-to-rail"])
        .status()
        .unwrap();
    assert!(status.success());

    let parsed = parse_file(&out).unwrap();
    let fets: Vec<_> = parsed.subcircuits[0]
        .elements
        .iter()
        .filter(|elem| elem.element_type == "X")
        .collect();
    assert_eq!(fets.len(), 4, "expected 4 stage FETs in buf_16, got {}", fets.len());
    let total_m: f64 = fets
        .iter()
        .map(|fet| parse_value(raw_param(&fet.raw_line, "m").unwrap()).unwrap())
        .sum();
    assert_eq!(total_m, 44.0);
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
    assert_eq!(merged.elements[0].params.get("m").map(String::as_str), Some("2"));
    // X0 stays nfin=4 nf=1 (never folded into nf).
    assert_eq!(merged.elements[0].params.get("nfin").map(String::as_str), Some("4"));
    assert_eq!(merged.elements[0].params.get("nf").map(String::as_str), Some("1"));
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
    assert_eq!(merged.elements[0].params.get("m").map(String::as_str), Some("2"));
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
    assert_eq!(merged.elements[1].params.get("m").map(String::as_str), Some("2"));
    assert_eq!(merged.elements[2].name, "X3");
    assert_eq!(merged.elements[3].name, "X4");

    // Explicit --fet-models opts custom 4-pin wrappers in even without w/l params.
    let merged_custom = merge_parallel_devices(&subckt, &BTreeSet::from(["inv_cell".into()]));
    assert_eq!(merged_custom.elements.len(), 4);
}

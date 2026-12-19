use rcreduce::device_merge::{MergeOptions, merge_parallel_devices, merge_parallel_devices_with};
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

#[test]
fn ds_flip_exchanges_asymmetric_body_resistances() {
    // Issue #6: M0 and M1 are the same device written with D and S reversed.
    // The drain-side body resistances (rbpd, rbdb) must follow the drain.
    let subckt = subckt_from_str(
        "rb-flip",
        "M0 Y A VDD VSS nch w=1u l=0.1u rbpd=10 rbps=20 rbdb=1 rbsb=2\n\
         M1 VDD A Y VSS nch w=1u l=0.1u rbpd=20 rbps=10 rbdb=2 rbsb=1\n",
        "Y A VDD VSS",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 1, "{:?}", merged.elements);
    let line = &merged.elements[0].raw_line;
    assert_eq!(instance_param(line, "m"), "2");
    let drain = &merged.elements[0].nodes[0];
    let (rbpd, rbdb) = if drain == "Y" {
        ("10", "1")
    } else {
        ("20", "2")
    };
    assert_eq!(instance_param(line, "rbpd"), rbpd, "{line}");
    assert_eq!(instance_param(line, "rbdb"), rbdb, "{line}");
}

#[test]
fn asymmetric_geometry_modes_block_ds_flip() {
    // Issue #6: geomod, rgeo and swjunasy describe drain and source
    // differently, so a reversed finger is a different device.
    for param in ["geomod=1", "rgeo=1", "swjunasy=1"] {
        let subckt = subckt_from_str(
            "asym-mode",
            &format!(
                "X0 D G S B nfet w=1u l=0.1u {param}\n\
                 X1 S G D B nfet w=1u l=0.1u {param}\n"
            ),
            "D G S B",
        );
        let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
        assert_eq!(merged.elements.len(), 2, "{param} allowed a D/S flip");
    }
    // A zero mode is symmetric and still flips.
    let subckt = subckt_from_str(
        "sym-mode",
        "X0 D G S B nfet w=1u l=0.1u geomod=0 rgeo=0 swjunasy=0\n\
         X1 S G D B nfet w=1u l=0.1u geomod=0 rgeo=0 swjunasy=0\n",
        "D G S B",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 1);
}

#[test]
fn non_mos_four_pin_subcircuit_with_w_and_l_is_not_merged() {
    // Issue #7: w and l alone do not make a subcircuit a FET.
    let subckt = subckt_from_str(
        "non-mos-wl",
        "X1 A B C D myresistor w=1u l=2u\n\
         X2 A B C D myresistor w=1u l=2u\n",
        "A B C D",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 2);
    assert!(merged.elements.iter().all(|e| !e.params.contains_key("m")));

    // An explicit --fet-models entry still opts it in.
    let opted = merge_parallel_devices(&subckt, &BTreeSet::from(["myresistor".into()]));
    assert_eq!(opted.elements.len(), 1);
}

#[test]
fn fet_named_wrappers_without_fet_geometry_are_not_merged() {
    // A FET-like name is not enough on its own either.
    let subckt = subckt_from_str(
        "fet-name-only",
        "X1 A B C D nch_sense_amp gain=2\n\
         X2 A B C D nch_sense_amp gain=2\n",
        "A B C D",
    );
    let merged = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(merged.elements.len(), 2);
}

#[test]
fn expression_valued_params_never_compare_equal() {
    // Issue #5: `1u*2` and `1u*4` both used to normalise to 1e-6 and merge.
    let merged = reduce_fixture(
        "expr-widths",
        "M1 Y A VSS VSS nmos w=1u*2 ad=1f+2f\n\
         M2 Y A VSS VSS nmos w=1u*4 ad=1f+9f",
        &["-a", "lump"],
    );
    assert_eq!(merged.elements.len(), 2);
    assert_eq!(instance_param(&merged.elements[0].raw_line, "w"), "1u*2");
    assert_eq!(instance_param(&merged.elements[0].raw_line, "ad"), "1f+2f");
}

#[test]
fn atto_junction_areas_average_at_their_real_scale() {
    // Issue #4: 50a and 60a used to average to 55 square metres.
    let merged = reduce_fixture(
        "atto-ad",
        "M1 Y A VSS VSS nmos w=1u l=0.1u ad=50a\n\
         M2 Y A VSS VSS nmos w=1u l=0.1u ad=60a",
        &["-a", "lump"],
    );
    assert_eq!(merged.elements.len(), 1);
    // Canonical D/S order may put Y on either side; read the junction at Y.
    let elem = &merged.elements[0];
    let key = if elem.nodes[0] == "Y" { "ad" } else { "as" };
    let area = parse_value(instance_param(&elem.raw_line, key)).unwrap();
    assert!((area - 55e-18).abs() < 1e-27, "{key}={area}");
}

fn keyed(names: &[&str]) -> MergeOptions {
    MergeOptions {
        key_params: Some(names.iter().map(|name| name.to_string()).collect()),
        ..MergeOptions::default()
    }
}

fn param_f64(elem: &rcreduce::parser::Element, name: &str) -> f64 {
    parse_value(instance_param(&elem.raw_line, name)).unwrap()
}

const LDE_FINGERS: &str = "\
M0 Y A VSS VSS nfet w=1u l=0.1u nfin=4 ad=1p as=1p pd=1u ps=1u lpe0=0.001
M1 Y A VSS VSS nfet w=1u l=0.1u nfin=4 ad=1p as=1p pd=1u ps=1u lpe0=0.002
M2 Y A VSS VSS nfet w=1u l=0.1u nfin=4 ad=1p as=1p pd=1u ps=1u lpe0=0.003
M3 Y A VSS VSS nfet w=1u l=0.1u nfin=4 ad=1p as=1p pd=1u ps=1u lpe0=0.004
";

#[test]
fn key_params_merge_fingers_differing_only_in_non_key_params() {
    let subckt = subckt_from_str("lde-keyed", LDE_FINGERS, "A Y VDD VSS");
    let strict = merge_parallel_devices(&subckt, &BTreeSet::new());
    assert_eq!(strict.elements.len(), 4);

    let result = merge_parallel_devices_with(&subckt, &keyed(&["w", "L", "nfin"]));
    let elements = &result.subcircuit.elements;
    assert_eq!(elements.len(), 1);
    assert_eq!(elements[0].name, "M0");
    assert_eq!(instance_param(&elements[0].raw_line, "m"), "4");
    assert!((param_f64(&elements[0], "lpe0") - 0.0025).abs() < 1e-15);
    // Values that already agree keep their original spelling.
    assert_eq!(instance_param(&elements[0].raw_line, "w"), "1u");
    // Junctions outside the key keep the default positive-value averaging.
    assert!((param_f64(&elements[0], "ad") - 1e-12).abs() < 1e-24);

    assert_eq!(result.merges.len(), 1);
    assert_eq!(result.merges[0].survivor, "M0");
    assert_eq!(result.merges[0].members, ["M0", "M1", "M2", "M3"]);
    assert_eq!(result.merges[0].m, "4");
}

#[test]
fn key_params_must_match_exactly() {
    let subckt = subckt_from_str(
        "lde-key-differs",
        "M0 Y A VSS VSS nfet w=1u l=0.1u lpe0=1\n\
         M1 Y A VSS VSS nfet w=2u l=0.1u lpe0=1\n",
        "A Y VDD VSS",
    );
    let result = merge_parallel_devices_with(&subckt, &keyed(&["w", "l"]));
    assert_eq!(result.subcircuit.elements.len(), 2);
    assert!(result.merges.is_empty());
}

#[test]
fn non_key_params_are_m_weighted_averaged() {
    let subckt = subckt_from_str(
        "lde-weighted",
        "M0 Y A VSS VSS nfet w=1u l=0.1u lpe0=1 m=1\n\
         M1 Y A VSS VSS nfet w=1u l=0.1u lpe0=5 m=3\n",
        "A Y VDD VSS",
    );
    let result = merge_parallel_devices_with(&subckt, &keyed(&["w", "l"]));
    let elements = &result.subcircuit.elements;
    assert_eq!(elements.len(), 1);
    assert_eq!(instance_param(&elements[0].raw_line, "m"), "4");
    assert!((param_f64(&elements[0], "lpe0") - 4.0).abs() < 1e-12);
}

#[test]
fn non_key_params_that_cannot_be_averaged_block_the_merge() {
    // A differing symbolic value, or a value only some fingers carry, has no
    // defined average, so those fingers stay apart.
    for body in [
        "M0 Y A VSS VSS nfet w=1u l=0.1u flavour=lvt\nM1 Y A VSS VSS nfet w=1u l=0.1u flavour=hvt\n",
        "M0 Y A VSS VSS nfet w=1u l=0.1u lpe0=1\nM1 Y A VSS VSS nfet w=1u l=0.1u\n",
        "M0 Y A VSS VSS nfet w=1u l=0.1u lpe0=1\nM1 Y A VSS VSS nfet w=1u l=0.1u lpe0=p1\n",
    ] {
        let subckt = subckt_from_str("lde-unaverageable", body, "A Y VDD VSS");
        let result = merge_parallel_devices_with(&subckt, &keyed(&["w", "l"]));
        assert_eq!(result.subcircuit.elements.len(), 2, "{body}");
    }
    // The same symbolic value on every finger is fine.
    let subckt = subckt_from_str(
        "lde-same-symbol",
        "M0 Y A VSS VSS nfet w=1u l=0.1u flavour=lvt\nM1 Y A VSS VSS nfet w=1u l=0.1u flavour=lvt\n",
        "A Y VDD VSS",
    );
    let result = merge_parallel_devices_with(&subckt, &keyed(&["w", "l"]));
    assert_eq!(result.subcircuit.elements.len(), 1);
}

#[test]
fn a_key_param_also_keys_its_drain_source_partner() {
    // X1 is written S..D, so the canonical flip turns its sa=6 sb=1 into
    // sa=1 sb=6. Keying on sa must key sb too, or sb would be averaged.
    let subckt = subckt_from_str(
        "lde-partner",
        "X0 D G S B nfet w=1u l=0.1u sa=1 sb=5\n\
         X1 S G D B nfet w=1u l=0.1u sa=6 sb=1\n",
        "D G S B",
    );
    let result = merge_parallel_devices_with(&subckt, &keyed(&["w", "l", "sa"]));
    assert_eq!(result.subcircuit.elements.len(), 2);
}

fn fingers(count: usize, lpe0: impl Fn(usize) -> f64) -> String {
    (0..count)
        .map(|i| format!("M{i} Y A VSS VSS nfet w=1u l=0.1u lpe0={}\n", lpe0(i)))
        .collect()
}

#[test]
fn buckets_cap_merged_group_size_and_conserve_m() {
    let subckt = subckt_from_str("bucket", &fingers(20, |i| i as f64), "A Y VDD VSS");
    let options = MergeOptions {
        bucket: Some(8),
        ..keyed(&["w", "l"])
    };
    let result = merge_parallel_devices_with(&subckt, &options);
    let elements = &result.subcircuit.elements;
    let m: Vec<_> = elements
        .iter()
        .map(|e| instance_param(&e.raw_line, "m"))
        .collect();
    assert_eq!(m, ["8", "8", "4"]);
    let names: Vec<_> = elements.iter().map(|e| e.name.as_str()).collect();
    assert_eq!(names, ["M0", "M8", "M16"]);

    let one = MergeOptions {
        bucket: Some(1),
        ..keyed(&["w", "l"])
    };
    let unmerged = merge_parallel_devices_with(&subckt, &one);
    assert_eq!(unmerged.subcircuit.elements, subckt.elements);
    assert!(unmerged.merges.is_empty());
}

#[test]
fn sort_param_orders_fingers_before_bucketing() {
    // lpe0 values interleave in input order: 0, 10, 1, 11, 2, 12, ...
    let subckt = subckt_from_str(
        "bucket-sorted",
        &fingers(6, |i| {
            if i % 2 == 0 {
                (i / 2) as f64
            } else {
                10.0 + (i / 2) as f64
            }
        }),
        "A Y VDD VSS",
    );
    let options = MergeOptions {
        bucket: Some(3),
        sort_param: Some("LPE0".to_string()),
        ..keyed(&["w", "l"])
    };
    let result = merge_parallel_devices_with(&subckt, &options);
    let elements = &result.subcircuit.elements;
    assert_eq!(elements.len(), 2);
    // Each bucket spans one cluster, and survives as its first input finger.
    assert_eq!(elements[0].name, "M0");
    assert!((param_f64(&elements[0], "lpe0") - 1.0).abs() < 1e-12);
    assert_eq!(elements[1].name, "M1");
    assert!((param_f64(&elements[1], "lpe0") - 11.0).abs() < 1e-12);
    assert_eq!(result.merges[0].members, ["M0", "M2", "M4"]);
    assert_eq!(result.merges[1].members, ["M1", "M3", "M5"]);
}

#[test]
fn default_merge_reports_its_groups() {
    let subckt = subckt_from_str(
        "report",
        "M0 Y A VSS VSS nfet w=1u l=0.1u\nM1 Y A VSS VSS nfet w=1u l=0.1u\n",
        "A Y VDD VSS",
    );
    let result = merge_parallel_devices_with(&subckt, &MergeOptions::default());
    assert_eq!(
        result.subcircuit,
        merge_parallel_devices(&subckt, &BTreeSet::new())
    );
    assert_eq!(result.merges.len(), 1);
    assert_eq!(result.merges[0].members, ["M0", "M1"]);
}

fn run_cli(name: &str, body: &str, options: &[&str]) -> std::process::Output {
    let source = temp_file(&format!("{name}-input.spice"));
    let output = temp_file(&format!("{name}-output.spice"));
    fs::write(
        &source,
        format!(".subckt cell A Y VDD VSS\n{body}.ends cell\n"),
    )
    .unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&source)
        .arg("-o")
        .arg(&output)
        .args(options)
        .output()
        .unwrap();
    let _ = fs::remove_file(source);
    let _ = fs::remove_file(output);
    result
}

#[test]
fn cli_keyed_bucketed_merge_and_reports() {
    let body = fingers(5, |i| i as f64);
    let merged = reduce_fixture(
        "cli-keyed",
        body.trim_end(),
        &[
            "-a",
            "lump",
            "--merge-key-params",
            "w,l",
            "--merge-bucket=2",
            "--merge-sort-param",
            "lpe0",
        ],
    );
    assert_eq!(merged.elements.len(), 3);

    for algorithm in ["lump", "ideal-cell"] {
        let out = run_cli(
            &format!("cli-verbose-{algorithm}"),
            &body,
            &["-a", algorithm, "--merge-key-params", "w,l", "--verbose"],
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(out.status.success(), "{stdout}");
        assert!(
            stdout.contains("Merged devices: M0 <- M0, M1, M2, M3, M4 (m=5)"),
            "{stdout}"
        );
        let out = run_cli(
            &format!("cli-explain-{algorithm}"),
            &body,
            &["-a", algorithm, "--merge-key-params", "w,l", "--explain"],
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(
            stdout.contains(
                "\"merged_devices\":[{\"survivor\":\"M0\",\"members\":[\"M0\",\"M1\",\"M2\",\"M3\",\"M4\"],\"m\":\"5\"}]"
            ),
            "{stdout}"
        );
    }

    // --no-merge-devices wins over the merge options.
    let unmerged = reduce_fixture(
        "cli-keyed-off",
        body.trim_end(),
        &[
            "-a",
            "lump",
            "--merge-key-params",
            "w,l",
            "--no-merge-devices",
        ],
    );
    assert_eq!(unmerged.elements.len(), 5);
}

#[test]
fn cli_rejects_invalid_merge_options() {
    for options in [
        &["--merge-bucket", "0"][..],
        &["--merge-bucket", "-1"],
        &["--merge-bucket", "x"],
        &["--merge-sort-param", "lpe0"],
        &["--merge-key-params", ","],
        &["--merge-key-params", "w,m"],
    ] {
        let mut args = vec!["-a", "lump"];
        args.extend_from_slice(options);
        let out = run_cli("cli-invalid", "", &args);
        assert!(!out.status.success(), "{options:?} was accepted");
    }
}

use rcreduce::parser::{extract_rc_info, parse_file, write_file};
use std::fs;
use std::path::PathBuf;

fn testdata(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("testdata")
        .join(name)
}

fn temp_file(name: &str) -> PathBuf {
    std::env::temp_dir().join(format!("rcreduce-{}-{name}", std::process::id()))
}

fn approx(left: f64, right: f64) {
    assert!((left - right).abs() <= right.abs().max(1.0) * 1e-9);
}

#[test]
fn parses_subckt_files() {
    let sf = parse_file(testdata("simple_rc_chain.subckt")).unwrap();
    assert_eq!(sf.subcircuits.len(), 1);
    let subckt = &sf.subcircuits[0];
    assert_eq!(subckt.name, "simple_rc_chain");
    assert_eq!(subckt.ports, ["port1", "port2"]);
    assert_eq!(subckt.elements.len(), 5);
    assert_eq!(
        subckt
            .elements
            .iter()
            .map(|elem| elem.element_type.as_str())
            .collect::<Vec<_>>(),
        ["R", "C", "R", "C", "R"]
    );
    assert_eq!(subckt.elements[0].name, "R1");
    approx(subckt.elements[0].value.unwrap(), 100.0);
    assert_eq!(subckt.elements[0].nodes, ["port1", "n1"]);

    let sf = parse_file(testdata("rc_pi.subckt")).unwrap();
    assert_eq!(sf.subcircuits[0].name, "rc_pi");
    assert_eq!(sf.subcircuits[0].ports, ["in", "out"]);
    assert_eq!(sf.subcircuits[0].elements.len(), 5);

    let sf = parse_file(testdata("rc_star.subckt")).unwrap();
    assert_eq!(sf.subcircuits[0].ports, ["p1", "p2", "p3"]);
    assert_eq!(sf.subcircuits[0].elements.len(), 4);

    let sf = parse_file(testdata("large_mesh.subckt")).unwrap();
    assert_eq!(sf.subcircuits[0].name, "large_mesh");
    assert_eq!(sf.subcircuits[0].ports.len(), 4);
    assert!(sf.subcircuits[0].elements.len() > 100);
}

#[test]
fn parses_passthrough_elements() {
    let sf = parse_file(testdata("passthrough.subckt")).unwrap();
    let subckt = &sf.subcircuits[0];
    assert_eq!(subckt.elements.len(), 7);
    assert_eq!(subckt.elements[0].element_type, "M");
    assert!(subckt.elements[0].value.is_none());
}

#[test]
fn parses_four_port_x_instance_as_fet_nodes() {
    let path = temp_file("x-fet.subckt");
    fs::write(
        &path,
        ".SUBCKT cell d g s b\n\
         X1 d g s b nch_mac W=1U L=100N\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    assert_eq!(sf.subcircuits[0].elements[0].nodes, ["d", "g", "s", "b"]);
}

#[test]
fn keeps_three_port_x_instance_model_out_of_nodes() {
    let path = temp_file("x-subckt.subckt");
    fs::write(
        &path,
        ".SUBCKT cell a b c\n\
         XU1 a b c INV M=1\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    assert_eq!(sf.subcircuits[0].elements[0].nodes, ["a", "b", "c"]);
}

#[test]
fn extracts_model_param_format() {
    let tokens = [
        "R6",
        "n1",
        "n2",
        "res_mod",
        "R=1125.3",
        "TC1=0.0001",
        "TC2=0.0000006",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect::<Vec<_>>();
    let info = extract_rc_info("R", &tokens).unwrap();
    approx(info.value, 1125.3);
    assert_eq!(info.model, "res_mod");
    assert_eq!(info.params["TC1"], "0.0001");
    assert_eq!(info.params["TC2"], "0.0000006");

    let tokens = ["C1", "n1", "n2", "cap_mod", "C=2.5P"]
        .iter()
        .map(|s| s.to_string())
        .collect::<Vec<_>>();
    let info = extract_rc_info("C", &tokens).unwrap();
    approx(info.value, 2.5e-12);
    assert_eq!(info.model, "cap_mod");

    let tokens = ["R1", "n1", "n2", "100"]
        .iter()
        .map(|s| s.to_string())
        .collect::<Vec<_>>();
    let info = extract_rc_info("R", &tokens).unwrap();
    approx(info.value, 100.0);
    assert_eq!(info.model, "");

    let tokens = ["R1", "n1", "n2", "100", "TC1=0.001"]
        .iter()
        .map(|s| s.to_string())
        .collect::<Vec<_>>();
    let info = extract_rc_info("R", &tokens).unwrap();
    approx(info.value, 100.0);
    assert_eq!(info.params["TC1"], "0.001");

    let tokens = ["R1", "n1", "n2", "res_mod", "TC1=0.0001"]
        .iter()
        .map(|s| s.to_string())
        .collect::<Vec<_>>();
    assert!(extract_rc_info("R", &tokens).is_none());
}

#[test]
fn parses_and_writes_model_param_file() {
    let path = temp_file("model_rc.subckt");
    fs::write(
        &path,
        ".SUBCKT test_model a b\n\
         R1 a n1 res_mod R=500 TC1=0.001\n\
         C1 n1 0 cap_mod C=10P\n\
         R2 n1 b 200\n\
         .ENDS test_model\n",
    )
    .unwrap();

    let sf = parse_file(&path).unwrap();
    let subckt = &sf.subcircuits[0];
    assert_eq!(subckt.elements.len(), 3);
    approx(subckt.elements[0].value.unwrap(), 500.0);
    assert_eq!(subckt.elements[0].model, "res_mod");
    assert_eq!(subckt.elements[0].params["TC1"], "0.001");
    approx(subckt.elements[1].value.unwrap(), 10e-12);
    assert_eq!(subckt.elements[1].model, "cap_mod");
    assert_eq!(subckt.elements[2].model, "");
}

#[test]
fn writes_roundtrip() {
    let sf = parse_file(testdata("simple_rc_chain.subckt")).unwrap();
    let out = temp_file("roundtrip.subckt");
    write_file(&sf, &out).unwrap();

    let sf2 = parse_file(out).unwrap();
    assert_eq!(sf2.subcircuits.len(), 1);
    assert_eq!(sf2.subcircuits[0].name, "simple_rc_chain");
    assert_eq!(sf2.subcircuits[0].ports, ["port1", "port2"]);
    assert_eq!(sf2.subcircuits[0].elements.len(), 5);
}

#[test]
fn passthrough_roundtrip() {
    let sf = parse_file(testdata("passthrough.subckt")).unwrap();
    let out = temp_file("passthrough.subckt");
    write_file(&sf, &out).unwrap();

    let sf2 = parse_file(out).unwrap();
    let subckt = &sf2.subcircuits[0];
    assert_eq!(subckt.ports, ["VDD", "VSS", "IN", "OUT"]);
    assert_eq!(subckt.elements[0].element_type, "M");
    assert!(subckt.elements[0].raw_line.contains("PMOS"));
}

#[test]
fn library_corners_keep_their_subcircuits_and_surrounding_lines() {
    let path = temp_file("ordered-corners.subckt");
    let out = temp_file("ordered-corners-output.subckt");
    let original = "* two corners\n\
        .global before\n\
        .lib tt\n\
        .SUBCKT cell a b\n\
        R1 a b 100\n\
        .ENDS cell\n\
        .endl tt\n\
        * between corners\n\
        .global between\n\
        .lib ff\n\
        .SUBCKT cell a b\n\
        R1 a b 50\n\
        .ENDS cell\n\
        .endl ff\n\
        .global after\n";
    fs::write(&path, original).unwrap();

    let sf = parse_file(&path).unwrap();
    write_file(&sf, &out).unwrap();

    assert_eq!(fs::read_to_string(out).unwrap(), original);
    assert_eq!(
        sf.global_nodes().collect::<Vec<_>>(),
        ["before", "between", "after"]
    );
}

#[test]
fn passthrough_expressions_keep_all_of_their_voltage_nodes() {
    let path = temp_file("voltage-references.subckt");
    fs::write(
        &path,
        ".SUBCKT cell in out\n\
         B1 out 0 V={V(a)+2*v ( b, c )+exp(v(d))}\n\
         .ic V(start)=1\n\
         .nodeset V(hint)=0.5\n\
         .global vdd! vss!\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let elements = &sf.subcircuits[0].elements;
    assert_eq!(elements[0].nodes, ["out", "0", "a", "b", "c", "d"]);
    assert_eq!(elements[1].nodes, ["start"]);
    assert_eq!(elements[2].nodes, ["hint"]);
    assert_eq!(elements[3].nodes, ["vdd!", "vss!"]);
}

#[test]
fn parameter_marker_is_separate_from_a_subcircuit_or_instance_pin_list() {
    let path = temp_file("params-marker.subckt");
    fs::write(
        &path,
        ".SUBCKT cell in out PARAMS: gain=1\n\
         X1 a b c child PARAMS: gain=2\n\
         X2 a b c child W = 1u $ summary\n\
         X3 a b c child // only a comment\n\
         .ENDS cell\n\
         .SUBCKT other in out gain = 1\n\
         .ENDS other\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    assert_eq!(sf.subcircuits[0].ports, ["in", "out"]);
    assert_eq!(sf.subcircuits[0].raw_params, "PARAMS: gain=1");
    for instance in &sf.subcircuits[0].elements {
        assert_eq!(instance.nodes, ["a", "b", "c"]);
    }
    assert_eq!(sf.subcircuits[1].ports, ["in", "out"]);
    assert_eq!(sf.subcircuits[1].raw_params, "gain = 1");
}

#[test]
fn writes_untouched_passive_literals_at_full_precision() {
    let path = temp_file("original-precision.subckt");
    let out = temp_file("original-precision-output.subckt");
    fs::write(
        &path,
        ".SUBCKT cell a b\n\
         R1 a b 123.456789\n\
         R2 a b 600M\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    write_file(&sf, &out).unwrap();

    let result = fs::read_to_string(out).unwrap();
    assert!(result.contains("R1 a b 123.456789\n"), "{result}");
    assert!(result.contains("R2 a b 0.6\n"), "{result}");
}

#[test]
fn detects_named_passive_values_and_positional_models() {
    let path = temp_file("passive-grammar.subckt");
    fs::write(
        &path,
        ".SUBCKT cell a b\n\
         R1 a b R=100\n\
         C1 a b C = 2p\n\
         R2 a b 500 mymodel dtemp = 7\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let elements = &sf.subcircuits[0].elements;
    assert_eq!(elements[0].value, Some(100.0));
    assert_eq!(elements[1].value, Some(2e-12));
    assert_eq!(elements[2].value, Some(500.0));
    assert_eq!(elements[2].model, "mymodel");
    assert_eq!(elements[2].params["dtemp"], "7");
}

#[test]
fn bipolar_substrate_terminal_is_protected_when_present() {
    let path = temp_file("bipolar-substrate.subckt");
    fs::write(
        &path,
        ".SUBCKT cell a b\n\
         Q1 c b e substrate npn m=2\n\
         Q2 c b e npn 0.5\n\
         Q3 c b e npn OFF\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let elements = &sf.subcircuits[0].elements;
    assert_eq!(elements[0].nodes, ["c", "b", "e", "substrate"]);
    assert_eq!(elements[1].nodes, ["c", "b", "e"]);
    assert_eq!(elements[2].nodes, ["c", "b", "e"]);
}

#[test]
fn protects_nodes_of_element_types_without_a_known_node_count() {
    // A transmission line's nodes must be recognised, otherwise reduction
    // eliminates them and leaves the T line pointing at nothing.
    let path = temp_file("tline.subckt");
    fs::write(
        &path,
        ".SUBCKT cell in out\n\
         T1 n1 0 nt 0 Z0=50 TD=1n\n\
         Wsw n2 n3 vsense sw_mod\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let elements = &sf.subcircuits[0].elements;
    assert_eq!(elements[0].nodes, ["n1", "0", "nt", "0"]);
    assert_eq!(elements[1].nodes, ["n2", "n3"]);
}

#[test]
fn unknown_element_types_protect_their_leading_tokens() {
    let path = temp_file("unknown-element.subckt");
    fs::write(
        &path,
        ".SUBCKT cell in out\n\
         Yexotic n1 n2 n3 mymodel param=1\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let nodes = &sf.subcircuits[0].elements[0].nodes;
    assert!(nodes.contains(&"n1".to_string()));
    assert!(nodes.contains(&"n2".to_string()));
    assert!(nodes.contains(&"n3".to_string()));
}

#[test]
fn dot_directives_inside_a_subcircuit_contribute_no_nodes() {
    let path = temp_file("dot-directive.subckt");
    fs::write(
        &path,
        ".SUBCKT cell in out\n\
         .PARAM rval=100\n\
         R1 in out rval_is_not_a_node\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    assert!(sf.subcircuits[0].elements[0].nodes.is_empty());
}

#[test]
fn three_port_x_instance_with_fet_params_keeps_its_model_out_of_nodes() {
    let path = temp_file("three-port-x-w.subckt");
    fs::write(
        &path,
        ".SUBCKT cell a b c\n\
         XU1 a b c INV W=1U\n\
         XU2 a b c INV\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    assert_eq!(sf.subcircuits[0].elements[0].nodes, ["a", "b", "c"]);
    assert_eq!(sf.subcircuits[0].elements[1].nodes, ["a", "b", "c"]);
}

#[test]
fn comments_inside_a_subcircuit_are_preserved() {
    let path = temp_file("subckt-comments.subckt");
    fs::write(
        &path,
        ".SUBCKT cell in out\n\
         * mid node is n1\n\
         R1 in out 100\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let out = temp_file("subckt-comments-out.subckt");
    write_file(&sf, &out).unwrap();
    assert!(
        fs::read_to_string(out)
            .unwrap()
            .contains("* mid node is n1")
    );
}

#[test]
fn a_subcircuit_without_ends_is_kept_and_reported() {
    let path = temp_file("no-ends.subckt");
    fs::write(&path, ".SUBCKT cell in out\nR1 in out 100\n").unwrap();

    let sf = parse_file(path).unwrap();
    assert_eq!(sf.subcircuits.len(), 1);
    assert_eq!(sf.subcircuits[0].name, "cell");
    assert!(sf.warnings.iter().any(|w| w.contains("no .ENDS")));
}

#[test]
fn an_unreadable_rc_value_is_reported() {
    let path = temp_file("bad-rc.subckt");
    fs::write(&path, ".SUBCKT cell in out\nR1 in out {expr}\n.ENDS cell\n").unwrap();

    let sf = parse_file(path).unwrap();
    assert_eq!(sf.subcircuits[0].elements[0].value, None);
    assert!(sf.warnings.iter().any(|w| w.contains("R1")));
}

#[test]
fn negative_passives_are_rewritten_and_reported() {
    let path = temp_file("negatives.subckt");
    fs::write(
        &path,
        ".SUBCKT cell A B\n\
         R1 A n1 -250\n\
         R2 n1 B mod R=-1.5k TC1=0.001\n\
         C1 n1 0 -3f\n\
         C2 A B 2f\n\
         R3 A B 10\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let elements = &sf.subcircuits[0].elements;

    // Negative resistance keeps the element, taking its magnitude.
    approx(elements[0].value.unwrap(), 250.0);
    // Model/param form goes through the same gate.
    approx(elements[1].value.unwrap(), 1500.0);
    assert_eq!(elements[1].model, "mod");
    // Negative capacitance is commented out, keeping the original line visible.
    assert!(elements[2].is_text_only());
    assert!(
        elements[2].raw_line.starts_with('*'),
        "{}",
        elements[2].raw_line
    );
    assert!(
        elements[2]
            .raw_line
            .contains("negative capacitance removed"),
        "{}",
        elements[2].raw_line
    );
    assert!(
        elements[2].raw_line.contains("-3f"),
        "{}",
        elements[2].raw_line
    );
    // Positive values are untouched.
    approx(elements[3].value.unwrap(), 2e-15);
    approx(elements[4].value.unwrap(), 10.0);

    assert_eq!(sf.negatives.len(), 3);
    let names: Vec<&str> = sf.negatives.iter().map(|n| n.name.as_str()).collect();
    assert_eq!(names, ["R1", "R2", "C1"]);
    assert!(sf.negatives[0].describe().contains("magnitude"));
    assert!(sf.negatives[2].describe().contains("commented out"));
}

#[test]
fn a_clean_netlist_reports_no_negatives() {
    let sf = parse_file(testdata("simple_rc_chain.subckt")).unwrap();
    assert!(sf.negatives.is_empty());
}

#[test]
fn a_commented_out_negative_capacitor_stays_a_comment_on_reread() {
    let path = temp_file("neg-roundtrip.subckt");
    fs::write(
        &path,
        ".SUBCKT cell A B\nCbad A B -3f\nR1 A B 10\n.ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(&path).unwrap();
    assert_eq!(sf.negatives.len(), 1);

    let out = temp_file("neg-roundtrip-out.subckt");
    write_file(&sf, &out).unwrap();
    let text = fs::read_to_string(&out).unwrap();
    assert!(
        text.contains("* negative capacitance removed: Cbad A B -3f"),
        "{text}"
    );

    // Reading the result back must not resurrect it as an element.
    let again = parse_file(&out).unwrap();
    assert!(
        again.negatives.is_empty(),
        "comment must not re-parse as a capacitor"
    );
    let caps = again.subcircuits[0]
        .elements
        .iter()
        .filter(|e| e.element_type == "C")
        .count();
    assert_eq!(caps, 0);
}

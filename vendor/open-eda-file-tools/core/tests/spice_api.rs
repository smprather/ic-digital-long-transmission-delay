use open_eda_file_tools_core::spice::{Dialect, parse_text};

#[test]
fn parses_title_subckt_instances_and_nested_directives() {
    let text = "RC lowpass\n\
        .subckt inv a y vdd vss w=1u\n\
        M1 y a vss vss nch w=1u\n\
        .model nch nmos level=1\n\
        .ends\n\
        X1 in out vdd vss inv\n\
        .end\n";
    let file = parse_text(text, None).unwrap();
    assert_eq!(file.title.as_deref(), Some("RC lowpass"));
    assert_eq!(file.dialect, Dialect::Hspice);
    assert_eq!(file.subckts.len(), 1);
    let sub = &file.subckts[0];
    assert_eq!(sub.name, "inv");
    assert_eq!(sub.ports, ["a", "y", "vdd", "vss"]);
    assert_eq!(sub.params[0].name, "w");
    assert_eq!(sub.params[0].value, "1u");
    assert_eq!(sub.instances.len(), 1);
    assert_eq!(sub.instances[0].positional, ["y", "a", "vss", "vss", "nch"]);
    assert_eq!(sub.instances[0].nodes, ["y", "a", "vss", "vss"]);
    assert_eq!(sub.instances[0].params[0].name, "w");
    assert_eq!(sub.instances[0].params[0].value, "1u");
    assert_eq!(sub.instances[0].model_or_value.as_deref(), Some("nch"));
    assert_eq!(sub.directives.len(), 1);
    assert_eq!(sub.directives[0].name, "model");
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "X1");
    assert_eq!(file.instances[0].model_or_value.as_deref(), Some("inv"));
    assert!(
        file.directives
            .iter()
            .any(|directive| directive.name == "end")
    );
}

#[test]
fn skips_control_and_protected_blocks_and_stops_at_end() {
    let text = "* deck\n\
        .control\nrun\n.endc\n\
        .protect\nRsecret a b 1k\n.unprotect\n\
        R1 a b 1k\n.end\nR2 c d 2k\n";
    let file = parse_text(text, None).unwrap();
    assert!(file.title.is_none());
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "R1");
    let names: Vec<_> = file.directives.iter().map(|d| d.name.as_str()).collect();
    assert_eq!(names, ["control", "endc", "protect", "unprotect", "end"]);
}

#[test]
fn keeps_mismatched_ends_name() {
    let file = parse_text(".subckt inv a y\n.ends foo\n", None).unwrap();
    assert_eq!(file.subckts[0].ends_name.as_deref(), Some("foo"));
}

#[test]
fn distinguishes_ends_card_from_eof() {
    let text = ".subckt a x y\nR1 x y 1\n.ends\n+ a\n.subckt b x y\nR2 x y 2";
    let file = parse_text(text, None).unwrap();
    let [closed, open] = file.subckts.as_slice() else {
        panic!("expected both subcircuits");
    };
    assert_eq!((closed.ends_line, closed.end_line), (Some(3), 4));
    assert_eq!((open.ends_line, open.end_line), (None, 6));
    assert_eq!(
        (closed.ends_name.as_deref(), open.ends_name.as_deref()),
        (None, None)
    );
}

#[test]
fn title_continuation_stays_with_the_title() {
    let file = parse_text("RC low\n+ pass\n.subckt inv a y\n.ends\n", None).unwrap();
    assert_eq!(file.title.as_deref(), Some("RC low pass"));
}

#[test]
fn keeps_full_positional_tokens_for_a_five_terminal_mos() {
    let file = parse_text(".subckt x d g s b t\nM1 d g s b t nch w=1u\n.ends\n", None).unwrap();
    let device = &file.subckts[0].instances[0];
    assert_eq!(device.positional, ["d", "g", "s", "b", "t", "nch"]);
    assert_eq!(device.nodes, ["d", "g", "s", "b"]);
    assert_eq!(device.model_or_value.as_deref(), Some("t"));
}

#[test]
fn directive_names_are_lowercased() {
    let text = ".SUBCKT inv a y\n.MODEL nch nmos level=1\n.PARAM x=1\n.ENDS\n.END\n";
    let file = parse_text(text, None).unwrap();
    assert_eq!(file.subckts[0].directives[0].name, "model");
    assert_eq!(file.subckts[0].directives[1].name, "param");
    assert_eq!(file.directives[0].name, "end");
}

#[test]
fn spaced_equals_params_are_merged() {
    for card in [
        "M1 d g s b nch w = 1u l=0.1u",
        "M1 d g s b nch w= 1u l=0.1u",
        "M1 d g s b nch w =1u l=0.1u",
    ] {
        let text = format!(".subckt inv d g s b\n{card}\n.ends\n");
        let file = parse_text(&text, None).unwrap();
        let params: Vec<_> = file.subckts[0].instances[0]
            .params
            .iter()
            .map(|param| (param.name.as_str(), param.value.as_str()))
            .collect();
        assert_eq!(params, [("w", "1u"), ("l", "0.1u")], "card: {card}");
    }
}

#[test]
fn slash_comments_and_orphan_continuations_are_not_instances() {
    let file = parse_text("demo\n// ripple note\nR1 a b 1k\n.end\n", None).unwrap();
    assert_eq!(file.title.as_deref(), Some("demo"));
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "R1");
    assert_eq!(file.instances[0].line, 3);

    let file = parse_text("* note\n+ orphan\nR1 a b 1k\n.end\n", None).unwrap();
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "R1");
}

#[test]
fn simulator_lang_lines_are_not_instances() {
    for first in ["simulator lang=spectre", "simulator lang = spectre"] {
        let text = format!("{first}\nM1 (d g s b) nch\n");
        let file = parse_text(&text, None).unwrap();
        assert!(file.title.is_none(), "first line: {first}");
        assert_eq!(file.instances.len(), 1, "first line: {first}");
        assert_eq!(file.instances[0].name, "M1");
    }
}

#[test]
fn control_block_with_unterminated_subckt_recovers_after_endc() {
    let text = ".control\n.subckt s a b\nR1 a b 1k\n.endc\nR2 a b 1k\n";
    let file = parse_text(text, None).unwrap();
    assert!(file.subckts.is_empty());
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "R2");
    assert_eq!(file.instances[0].line, 5);
    let names: Vec<_> = file.directives.iter().map(|d| d.name.as_str()).collect();
    assert_eq!(names, ["control", "endc"]);
}

#[test]
fn unterminated_control_block_is_an_error() {
    let err = parse_text(".control\nrun\n", None).unwrap_err();
    assert!(err.to_string().contains("unterminated"), "{err}");
    let err = parse_text(".subckt inv a y\n.control\nrun\n.ends\n", None).unwrap_err();
    assert!(err.to_string().contains("unterminated"), "{err}");
}

#[test]
fn empty_subckt_name_is_an_error() {
    let err = parse_text(".subckt\n.ends\n", None).unwrap_err();
    assert!(err.to_string().contains("empty .subckt name"), "{err}");
    assert!(err.to_string().contains("line 1"), "{err}");
}

#[test]
fn spectre_paren_nodes_are_clean() {
    let text = "simulator lang=spectre\nM1 (d g s b) nch w=1u\n";
    let file = parse_text(text, None).unwrap();
    let device = &file.instances[0];
    assert_eq!(device.nodes, ["d", "g", "s", "b"]);
    assert_eq!(device.positional, ["d", "g", "s", "b", "nch"]);
    assert_eq!(device.model_or_value.as_deref(), Some("nch"));

    let text = "simulator lang=spectre\nM1 ( d g s b ) nch w=1u\n";
    let file = parse_text(text, None).unwrap();
    assert_eq!(file.instances[0].positional, ["d", "g", "s", "b", "nch"]);
}

#[test]
fn parses_spectre_subckt_definitions_and_parameters_line() {
    let text = "// x\n\
simulator lang=spectre\n\
subckt INV (A Y VDD VSS)\n\
parameters w=1u l = 0.1u\n\
  M1 (Y A VSS VSS) nch w=1u\n\
ends INV\n";
    let file = parse_text(text, Some(Dialect::Spectre)).unwrap();
    assert!(file.title.is_none());
    assert_eq!(file.subckts.len(), 1);
    let sub = &file.subckts[0];
    assert_eq!(sub.name, "INV");
    assert_eq!(sub.ports, ["A", "Y", "VDD", "VSS"]);
    assert_eq!(
        sub.params
            .iter()
            .map(|p| (p.name.as_str(), p.value.as_str()))
            .collect::<Vec<_>>(),
        [("w", "1u"), ("l", "0.1u")]
    );
    assert_eq!(sub.instances.len(), 1);
    assert_eq!(sub.instances[0].name, "M1");
    assert_eq!((sub.line, sub.end_line), (3, 6));
    assert_eq!(sub.ends_line, Some(6));
    assert_eq!(sub.ends_name, None);
}

#[test]
fn parses_spectre_continuations_comments_inline_and_mixed_sections() {
    let cases = [
        ("subckt INV A Y \\\n  VDD VSS\nends INV\n", Dialect::Spectre),
        ("subckt INV A Y \\\n  VDD VSS\nends INV\n", Dialect::Hspice),
        (
            "subckt INV A Y // comment\n+ VDD VSS\nends INV\n",
            Dialect::Spectre,
        ),
        (
            "inline subckt INV A Y VDD VSS\nends INV\n",
            Dialect::Spectre,
        ),
    ];
    for (text, dialect) in cases {
        let file = parse_text(text, Some(dialect)).unwrap();
        let sub = file
            .subckts
            .iter()
            .find(|s| s.name.eq_ignore_ascii_case("INV"))
            .unwrap_or_else(|| panic!("missing INV for case: {text:?}"));
        assert_eq!(sub.ports, ["A", "Y", "VDD", "VSS"], "case: {text:?}");
    }

    let text = "simulator lang=spice\n\
.subckt INV A Y\n\
+ VDD VSS\n\
.ends INV\n\
simulator lang=spectre\n\
subckt BUF (A Y VDD VSS) w=2u\n\
ends BUF\n";
    let file = parse_text(text, None).unwrap();
    assert_eq!(
        file.subckts
            .iter()
            .map(|s| (s.name.clone(), s.ports.clone()))
            .collect::<Vec<_>>(),
        [
            (
                "INV".to_string(),
                vec!["A".to_string(), "Y".into(), "VDD".into(), "VSS".into()]
            ),
            (
                "BUF".to_string(),
                vec!["A".to_string(), "Y".into(), "VDD".into(), "VSS".into()]
            ),
        ]
    );
}

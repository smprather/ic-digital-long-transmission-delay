use rcreduce::parser::parse_file;
use rcreduce::ports::{ResistorShorts, detect_body_connected_ports, short_fet_bodies_to_ports};
use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;

fn temp_file(name: &str) -> PathBuf {
    std::env::temp_dir().join(format!("rcreduce-ports-{}-{name}", std::process::id()))
}

#[test]
fn detects_ports_connected_to_fet_bodies_through_resistors() {
    let path = temp_file("body.subckt");
    fs::write(
        &path,
        ".SUBCKT cell VDD VSS IN OUT BULK\n\
         Rvdd VDD vdd_int 1\n\
         Rvss VSS vss_int 1\n\
         Cbulk BULK vdd_int 1P\n\
         Xmp OUT IN VDD vdd_int pmos W=1U L=100N\n\
         Xmn OUT IN VSS vss_int nmos W=1U L=100N\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let detected = detect_body_connected_ports(&sf.subcircuits[0]);
    assert!(detected.contains("VDD"));
    assert!(detected.contains("VSS"));
    assert!(!detected.contains("BULK"));
    assert!(!detected.contains("IN"));
    assert!(!detected.contains("OUT"));
}

#[test]
fn detects_raw_m_body_ports() {
    let path = temp_file("m-body.subckt");
    fs::write(
        &path,
        ".SUBCKT cell VDD IN OUT\n\
         Rbody VDD b1 1\n\
         M1 OUT IN VDD b1 PMOS W=1U L=100N\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let detected = detect_body_connected_ports(&sf.subcircuits[0]);
    assert_eq!(detected, ["VDD".to_string()].into_iter().collect());
}

#[test]
fn ignores_three_port_x_instance_with_model_and_params() {
    let path = temp_file("three-port-x.subckt");
    fs::write(
        &path,
        ".SUBCKT cell A B C\n\
         RA A a1 1\n\
         XU1 a1 B C INV M=1\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let detected = detect_body_connected_ports(&sf.subcircuits[0]);
    assert!(detected.is_empty());
}

#[test]
fn shorts_fet_bodies_to_the_supply_port_they_are_tied_to() {
    let path = temp_file("body-short.subckt");
    fs::write(
        &path,
        ".SUBCKT cell A Y VPWR VGND VPB VNB\n\
         Rp VPB VPB.t1 900\n\
         Rn VNB VNB.t1 700\n\
         XMP Y A VPWR VPB.t1 pfet W=1U L=15N\n\
         XMN Y A VGND VNB.t1 nfet W=0.6U L=15N\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let subckt = &sf.subcircuits[0];
    let mut shorts = ResistorShorts::new(subckt);
    let supplies = BTreeSet::from(["VPB".to_string(), "VNB".to_string()]);
    let shorted = short_fet_bodies_to_ports(subckt, &mut shorts, &supplies);

    let fets: Vec<_> = shorted
        .elements
        .iter()
        .filter(|e| e.element_type == "X")
        .collect();
    assert_eq!(fets[0].nodes[3], "VPB");
    assert_eq!(fets[1].nodes[3], "VNB");
    // The raw line is what gets written back out, so it must move too.
    assert!(
        fets[0].raw_line.contains("VPWR VPB pfet"),
        "{}",
        fets[0].raw_line
    );
    assert!(
        fets[1].raw_line.contains("VGND VNB nfet"),
        "{}",
        fets[1].raw_line
    );
    // Drain/gate/source and the model params are untouched.
    assert_eq!(fets[0].nodes[..3], ["Y", "A", "VPWR"]);
    assert!(fets[0].raw_line.contains("W=1U L=15N"));
}

#[test]
fn body_shorting_leaves_bodies_with_no_supply_of_their_own_alone() {
    let path = temp_file("body-float.subckt");
    fs::write(
        &path,
        ".SUBCKT cell A Y VPWR VGND\n\
         XMP Y A VPWR floatwell pfet W=1U L=15N\n\
         .ENDS cell\n",
    )
    .unwrap();

    let sf = parse_file(path).unwrap();
    let subckt = &sf.subcircuits[0];
    let mut shorts = ResistorShorts::new(subckt);
    let supplies = BTreeSet::from(["VPWR".to_string(), "VGND".to_string()]);
    let shorted = short_fet_bodies_to_ports(subckt, &mut shorts, &supplies);

    assert_eq!(shorted.elements[0].nodes[3], "floatwell");
}

#[test]
fn body_shorting_ignores_unknown_four_pin_wrappers_and_uses_the_local_tap() {
    let path = temp_file("local-tap.subckt");
    fs::write(
        &path,
        ".SUBCKT cell d g s VDD VSS\n\
         X1 d g s b child\n\
         M1 d g s b NMOS\n\
         R1 b VSS 1\n\
         R2 VDD VSS 10k\n\
         .ENDS\n",
    )
    .unwrap();
    let parsed = parse_file(path).unwrap();
    let subckt = &parsed.subcircuits[0];
    let mut shorts = ResistorShorts::new(subckt);
    let supplies = BTreeSet::from(["VDD".to_string(), "VSS".to_string()]);
    let result = short_fet_bodies_to_ports(subckt, &mut shorts, &supplies);
    assert_eq!(result.elements[0].nodes[3], "b");
    assert_eq!(result.elements[1].nodes[3], "VSS");
}

#[test]
fn body_shorting_leaves_two_local_rail_paths_ambiguous() {
    let path = temp_file("ambiguous-tap.subckt");
    fs::write(
        &path,
        ".SUBCKT cell d g s VDD VSS\n\
         M1 d g s b NMOS\n\
         R1 b vSs 1\n\
         R2 b VDD 2\n\
         .ENDS\n",
    )
    .unwrap();
    let parsed = parse_file(path).unwrap();
    let subckt = &parsed.subcircuits[0];
    let mut shorts = ResistorShorts::new(subckt);
    let supplies = BTreeSet::from(["VDD".to_string(), "VSS".to_string()]);
    let result = short_fet_bodies_to_ports(subckt, &mut shorts, &supplies);
    assert_eq!(result.elements[0].nodes[3], "b");
}

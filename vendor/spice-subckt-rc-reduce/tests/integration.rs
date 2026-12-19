use rcreduce::graph::{from_subcircuit, to_subcircuit};
use rcreduce::merge::reduce_merge;
use rcreduce::parser::{parse_file, write_file};
use rcreduce::ticer::{TicerOptions, reduce_ticer, reduce_ticer_with_options};
use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

fn testdata(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("testdata")
        .join(name)
}

fn temp_file(name: &str) -> PathBuf {
    std::env::temp_dir().join(format!(
        "rcreduce-integration-{}-{name}",
        std::process::id()
    ))
}

#[test]
fn cli_accepts_argparse_compatible_forms() {
    let out = temp_file("cli-equals.subckt");
    let status = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(testdata("rc_pi.subckt"))
        .arg(format!("--output={}", out.display()))
        .arg("--algorithm=merge")
        .arg("--tau=5e-12")
        .arg("--power-ports=VDD,AVDD")
        .arg("--ground-ports=VSS,AVSS")
        .status()
        .unwrap();
    assert!(status.success());
    assert!(out.exists());

    // A value starting with '-' is consumed as the option's value, not
    // mistaken for another option. Negative thresholds are then rejected on
    // their own merits, which is what the error text confirms.
    let out = temp_file("cli-negative.subckt");
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(testdata("rc_pi.subckt"))
        .arg("-o")
        .arg(&out)
        .arg("--tau")
        .arg("-1e-12")
        .output()
        .unwrap();
    assert!(!result.status.success());
    let stderr = String::from_utf8(result.stderr).unwrap();
    assert!(stderr.contains("--tau must not be negative"), "{stderr}");
}

#[test]
fn cli_rejects_non_numeric_thresholds() {
    let out = temp_file("cli-nan.subckt");
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(testdata("rc_pi.subckt"))
        .arg("-o")
        .arg(&out)
        .arg("--tau")
        .arg("nan")
        .output()
        .unwrap();
    assert!(!result.status.success());
    let stderr = String::from_utf8(result.stderr).unwrap();
    assert!(stderr.contains("--tau must be a number"), "{stderr}");
}

#[test]
fn cli_defaults_power_and_ground_ports_to_auto() {
    let input = temp_file("cli-auto-input.subckt");
    let output = temp_file("cli-auto-output.subckt");
    fs::write(
        &input,
        ".SUBCKT cell VDD VSS IN OUT\n\
         Rvdd VDD vdd_int 1\n\
         Rvss VSS vss_int 1\n\
         Xmp OUT IN VDD vdd_int pmos W=1U L=100N\n\
         Xmn OUT IN VSS vss_int nmos W=1U L=100N\n\
         Cvdd IN VDD 1P\n\
         .ENDS cell\n",
    )
    .unwrap();

    let output_text = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg("-o")
        .arg(&output)
        .arg("-v")
        .output()
        .unwrap();
    assert!(output_text.status.success());
    let stdout = String::from_utf8(output_text.stdout).unwrap();
    assert!(stdout.contains("Auto P/G: VDD,VSS"));
    assert!(output.exists());
}

#[test]
fn merge_pipeline_writes_valid_spice() {
    for file in ["simple_rc_chain.subckt", "rc_pi.subckt"] {
        let mut sf = parse_file(testdata(file)).unwrap();
        let subckt = sf.subcircuits[0].clone();
        let original_ports: BTreeSet<_> = subckt.ports.iter().cloned().collect();
        let mut graph = from_subcircuit(&subckt, None);
        let n_before = graph.elements.len();
        reduce_merge(&mut graph, 0.0);
        if file == "rc_pi.subckt" {
            assert!(graph.elements.len() < n_before);
        }

        let result = to_subcircuit(&graph, &subckt);
        assert_eq!(
            result.ports.iter().cloned().collect::<BTreeSet<_>>(),
            original_ports
        );

        let out = temp_file(file);
        sf.subcircuits[0] = result;
        write_file(&sf, &out).unwrap();
        let sf2 = parse_file(out).unwrap();
        assert_eq!(sf2.subcircuits.len(), 1);
        assert_eq!(sf2.subcircuits[0].ports, subckt.ports);
    }
}

#[test]
fn merge_preserves_passthrough() {
    let mut sf = parse_file(testdata("passthrough.subckt")).unwrap();
    let subckt = sf.subcircuits[0].clone();
    let mut graph = from_subcircuit(&subckt, None);
    let n_passthrough = graph.passthrough_elements.len();
    reduce_merge(&mut graph, 0.0);

    let result = to_subcircuit(&graph, &subckt);
    let passthrough_lines: Vec<_> = result
        .elements
        .iter()
        .filter(|elem| elem.value.is_none())
        .map(|elem| elem.raw_line.as_str())
        .collect();
    assert_eq!(passthrough_lines.len(), n_passthrough);
    assert!(passthrough_lines.iter().any(|line| line.contains("M1")));

    let out = temp_file("passthrough-merge.subckt");
    sf.subcircuits[0] = result;
    write_file(&sf, &out).unwrap();
    let content = fs::read_to_string(out).unwrap();
    assert!(content.contains("M1"));
    assert!(content.contains("PMOS"));
}

#[test]
fn ticer_pipeline_writes_valid_spice() {
    let mut sf = parse_file(testdata("simple_rc_chain.subckt")).unwrap();
    let subckt = sf.subcircuits[0].clone();
    let original_ports: BTreeSet<_> = subckt.ports.iter().cloned().collect();
    let mut graph = from_subcircuit(&subckt, None);
    let n_before = graph.elements.len();
    reduce_ticer(&mut graph, 1e-6, 6);
    assert!(graph.elements.len() <= n_before);

    let result = to_subcircuit(&graph, &subckt);
    assert_eq!(
        result.ports.iter().cloned().collect::<BTreeSet<_>>(),
        original_ports
    );
    let out = temp_file("simple-ticer.subckt");
    sf.subcircuits[0] = result;
    write_file(&sf, &out).unwrap();
    let sf2 = parse_file(out).unwrap();
    assert_eq!(sf2.subcircuits[0].ports, subckt.ports);
}

#[test]
fn approximate_ticer_reduces_star_and_large_mesh() {
    let mut sf = parse_file(testdata("rc_star.subckt")).unwrap();
    let subckt = sf.subcircuits[0].clone();
    let mut graph = from_subcircuit(&subckt, None);
    reduce_ticer_with_options(
        &mut graph,
        TicerOptions {
            tau_threshold: 1.0,
            max_fill: 6,
            approximate: true,
            explain: false,
        },
    );
    assert!(!graph.nodes.contains("center"));
    assert!(graph.nodes.contains("p1"));
    assert!(graph.nodes.contains("p2"));
    assert!(graph.nodes.contains("p3"));

    let out = temp_file("star-ticer.subckt");
    sf.subcircuits[0] = to_subcircuit(&graph, &subckt);
    write_file(&sf, &out).unwrap();
    let sf2 = parse_file(out).unwrap();
    assert_eq!(sf2.subcircuits[0].ports, ["p1", "p2", "p3"]);

    let mut sf = parse_file(testdata("large_mesh.subckt")).unwrap();
    let subckt = sf.subcircuits[0].clone();
    let mut graph = from_subcircuit(&subckt, None);
    let n_before = graph.elements.len();
    reduce_ticer_with_options(
        &mut graph,
        TicerOptions {
            tau_threshold: 1e-6,
            max_fill: 6,
            approximate: true,
            explain: false,
        },
    );
    assert!(graph.elements.len() < n_before);

    let out = temp_file("large-ticer.subckt");
    sf.subcircuits[0] = to_subcircuit(&graph, &subckt);
    write_file(&sf, &out).unwrap();
    let sf2 = parse_file(out).unwrap();
    assert_eq!(sf2.subcircuits.len(), 1);
    assert_eq!(sf2.subcircuits[0].ports, subckt.ports);
}

#[test]
fn ticer_preserves_passthrough() {
    let mut sf = parse_file(testdata("passthrough.subckt")).unwrap();
    let subckt = sf.subcircuits[0].clone();
    let mut graph = from_subcircuit(&subckt, None);
    reduce_ticer(&mut graph, 1e-6, 6);

    let out = temp_file("passthrough-ticer.subckt");
    sf.subcircuits[0] = to_subcircuit(&graph, &subckt);
    write_file(&sf, &out).unwrap();
    let content = fs::read_to_string(out).unwrap();
    assert!(content.contains("M1"));
    assert!(content.contains("Xbuf"));
}

#[test]
fn ports_are_preserved() {
    for file in [
        "simple_rc_chain.subckt",
        "rc_pi.subckt",
        "rc_star.subckt",
        "passthrough.subckt",
        "large_mesh.subckt",
    ] {
        let sf = parse_file(testdata(file)).unwrap();
        let subckt = &sf.subcircuits[0];
        let original_ports: BTreeSet<_> = subckt.ports.iter().cloned().collect();
        let mut graph = from_subcircuit(subckt, None);
        reduce_ticer(&mut graph, 1e-6, 6);
        assert!(original_ports.is_subset(&graph.nodes));
    }

    for file in [
        "simple_rc_chain.subckt",
        "rc_pi.subckt",
        "rc_star.subckt",
        "passthrough.subckt",
    ] {
        let sf = parse_file(testdata(file)).unwrap();
        let subckt = &sf.subcircuits[0];
        let original_ports: BTreeSet<_> = subckt.ports.iter().cloned().collect();
        let mut graph = from_subcircuit(subckt, None);
        reduce_merge(&mut graph, 0.0);
        assert!(original_ports.is_subset(&graph.nodes));
    }
}

/// Runs the binary over `netlist` and returns the reduced text.
fn reduce_text(name: &str, netlist: &str, extra: &[&str]) -> String {
    let input = temp_file(&format!("{name}-in.subckt"));
    let output = temp_file(&format!("{name}-out.subckt"));
    fs::write(&input, netlist).unwrap();
    let status = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg("-o")
        .arg(&output)
        .args(extra)
        .status()
        .unwrap();
    assert!(status.success());
    fs::read_to_string(output).unwrap()
}

#[test]
fn cli_protects_ground_without_detectable_supply_ports() {
    // No transistors means no auto-detected supplies, but net 0 must still be
    // treated as ground rather than as an ordinary eliminable node.
    let text = reduce_text(
        "ground",
        ".SUBCKT amp in out\n\
         R1 in n1 100\n\
         C1 n1 0 1f\n\
         R2 n1 out 100\n\
         Rsub 0 sub 1\n\
         Csub sub 0 1f\n\
         .ENDS amp\n",
        &[],
    );

    for line in text.lines().filter(|l| l.starts_with(['R', 'C'])) {
        let nodes: Vec<&str> = line.split_whitespace().skip(1).take(2).collect();
        assert_ne!(nodes[0], nodes[1], "self loop in output: {line}");
    }
}

#[test]
fn cli_keeps_nodes_used_by_a_transmission_line() {
    let text = reduce_text(
        "tline",
        ".SUBCKT amp in out\n\
         R1 in n1 100\n\
         C1 n1 0 1f\n\
         R2 n1 out 100\n\
         T1 n1 0 nt 0 Z0=50 TD=1n\n\
         .ENDS amp\n",
        &[],
    );

    assert!(text.contains("T1 n1 0 nt 0"));
    let referenced_elsewhere = text
        .lines()
        .filter(|l| l.starts_with(['R', 'C']))
        .any(|l| l.split_whitespace().skip(1).take(2).any(|n| n == "n1"));
    assert!(referenced_elsewhere, "n1 was eliminated:\n{text}");
}

#[test]
fn cli_preserves_comments_and_original_element_order() {
    let text = reduce_text(
        "order",
        ".SUBCKT amp in out\n\
         * mid node commentary\n\
         R1 in n1 100\n\
         C1 n1 0 1p\n\
         R2 n1 out 100\n\
         .ENDS amp\n",
        &[],
    );

    assert!(text.contains("* mid node commentary"));
    let r1 = text.find("R1 ").expect("R1 kept");
    let c1 = text.find("C1 ").expect("C1 kept");
    let r2 = text.find("R2 ").expect("R2 kept");
    assert!(r1 < c1 && c1 < r2, "element order churned:\n{text}");
}

#[test]
fn cli_reports_an_unreadable_rc_value() {
    let input = temp_file("badvalue-in.subckt");
    let output = temp_file("badvalue-out.subckt");
    fs::write(
        &input,
        ".SUBCKT amp in out\nR1 in n1 {expr}\nR2 n1 out 100\n.ENDS amp\n",
    )
    .unwrap();

    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg("-o")
        .arg(&output)
        .output()
        .unwrap();
    assert!(result.status.success());
    let stderr = String::from_utf8(result.stderr).unwrap();
    assert!(stderr.contains("R1"), "{stderr}");
}

#[test]
fn parallel_reduction_matches_sequential_byte_for_byte() {
    // Subcircuits share no state, so worker count must not change the result.
    let mut netlist = String::new();
    for cell in 0..8 {
        netlist.push_str(&format!(".SUBCKT cell{cell} in out\n"));
        let mut prev = "in".to_string();
        for seg in 0..40 {
            netlist.push_str(&format!("R{seg} {prev} n{seg} {}\n", 10 + seg));
            netlist.push_str(&format!("C{seg} n{seg} 0 1f\n"));
            prev = format!("n{seg}");
        }
        netlist.push_str(&format!("Rend {prev} out 10\n.ENDS cell{cell}\n"));
    }

    let input = temp_file("jobs-in.subckt");
    fs::write(&input, &netlist).unwrap();

    let mut outputs = Vec::new();
    for jobs in ["1", "2", "8"] {
        let output = temp_file(&format!("jobs-{jobs}.subckt"));
        let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
            .arg(&input)
            .arg("-o")
            .arg(&output)
            .arg("--jobs")
            .arg(jobs)
            .arg("--tau")
            .arg("1e-9")
            .output()
            .unwrap();
        assert!(result.status.success());
        outputs.push(fs::read_to_string(&output).unwrap());
    }

    assert_eq!(outputs[0], outputs[1]);
    assert_eq!(outputs[0], outputs[2]);
    assert!(outputs[0].matches(".SUBCKT").count() == 8);
}

#[test]
fn cli_rejects_a_zero_job_count() {
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(testdata("rc_pi.subckt"))
        .arg("-o")
        .arg(temp_file("jobs-zero.subckt"))
        .arg("--jobs=0")
        .output()
        .unwrap();
    assert!(!result.status.success());
    let stderr = String::from_utf8(result.stderr).unwrap();
    assert!(
        stderr.contains("--jobs must be a positive integer"),
        "{stderr}"
    );
}

fn cell_netlist(prefix: &str, cells: usize) -> String {
    let mut text = String::new();
    for cell in 0..cells {
        text.push_str(&format!(".SUBCKT {prefix}_{cell} A Y VDD VSS\n"));
        let mut prev = "A".to_string();
        for seg in 0..10 {
            text.push_str(&format!("R{seg} {prev} n{seg} {}\n", 5 + seg));
            text.push_str(&format!("C{seg} n{seg} VSS 0.4f\n"));
            prev = format!("n{seg}");
        }
        text.push_str(&format!("Rend {prev} Y 5\n"));
        text.push_str("XM1 Y A VDD VDD pch_mac W=1U L=30N\n");
        text.push_str(&format!(".ENDS {prefix}_{cell}\n"));
    }
    text
}

#[test]
fn reduces_many_files_in_one_invocation() {
    let dir = temp_file("batch-in");
    let out = temp_file("batch-out");
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&out);
    fs::create_dir_all(&dir).unwrap();

    for file in 0..4 {
        fs::write(
            dir.join(format!("lib{file}.subckt")),
            cell_netlist(&format!("c{file}"), 5),
        )
        .unwrap();
    }

    let inputs: Vec<_> = (0..4).map(|f| dir.join(format!("lib{f}.subckt"))).collect();
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .args(&inputs)
        .arg("--output-dir")
        .arg(&out)
        .arg("--tau")
        .arg("1e-11")
        .output()
        .unwrap();
    assert!(result.status.success());

    for file in 0..4 {
        let text = fs::read_to_string(out.join(format!("lib{file}.subckt"))).unwrap();
        assert_eq!(text.matches(".SUBCKT").count(), 5);
        assert!(text.contains("XM1"));
    }
}

#[test]
fn a_bad_file_does_not_abandon_the_rest_of_the_batch() {
    let dir = temp_file("batch-mixed-in");
    let out = temp_file("batch-mixed-out");
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&out);
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join("good.subckt"), cell_netlist("g", 2)).unwrap();
    fs::write(dir.join("bad.subckt"), "not a netlist\n").unwrap();

    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(dir.join("bad.subckt"))
        .arg(dir.join("good.subckt"))
        .arg("--output-dir")
        .arg(&out)
        .output()
        .unwrap();

    assert!(!result.status.success(), "batch with a bad file must fail");
    assert!(out.join("good.subckt").exists(), "good file still written");
}

#[test]
fn refuses_to_overwrite_inputs_and_mixed_output_flags() {
    let dir = temp_file("batch-guard-in");
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    let input = dir.join("cell.subckt");
    fs::write(&input, cell_netlist("g", 1)).unwrap();

    let overwrite = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg("--output-dir")
        .arg(&dir)
        .output()
        .unwrap();
    assert!(!overwrite.status.success());
    assert!(
        String::from_utf8_lossy(&overwrite.stderr).contains("would overwrite the input"),
        "{}",
        String::from_utf8_lossy(&overwrite.stderr)
    );

    let both = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg("-o")
        .arg(temp_file("guard.subckt"))
        .arg("--output-dir")
        .arg(temp_file("guard-dir"))
        .output()
        .unwrap();
    assert!(!both.status.success());

    let many_with_single_output = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg(&input)
        .arg("-o")
        .arg(temp_file("guard2.subckt"))
        .output()
        .unwrap();
    assert!(!many_with_single_output.status.success());
    assert!(
        String::from_utf8_lossy(&many_with_single_output.stderr).contains("--output-dir"),
        "error should point at --output-dir"
    );
}

#[test]
fn short_body_to_rail_frees_body_nodes_without_changing_port_loading() {
    let netlist = ".SUBCKT cell A Y VPWR VGND VPB VNB\n\
         Rp VPB VPB.t1 900\n\
         Rp2 VPB.t1 VPB.t2 900\n\
         Rn VNB VNB.t1 700\n\
         Ra A A.t1 40\n\
         Cy Y VNB.t1 2f\n\
         Cb VPB.t2 VNB 1f\n\
         XMP Y A.t1 VPWR VPB.t2 pfet W=1U L=15N\n\
         XMN Y A.t1 VGND VNB.t1 nfet W=0.6U L=15N\n\
         .ENDS cell\n";

    let plain = reduce_text("bodyplain", netlist, &["--tau", "1e-9"]);
    let shorted = reduce_text(
        "bodyshort",
        netlist,
        &["--tau", "1e-9", "--short-body-to-rail"],
    );

    // Bodies now name the ports directly.
    assert!(shorted.contains("VPWR VPB pfet"), "{shorted}");
    assert!(shorted.contains("VGND VNB nfet"), "{shorted}");
    // And the well tap nodes they were pinning are gone.
    assert!(!shorted.contains("VPB.t2"), "{shorted}");

    let count = |t: &str, p: &str| t.lines().filter(|l| l.starts_with(p)).count();
    assert!(
        count(&shorted, "R") + count(&shorted, "C") <= count(&plain, "R") + count(&plain, "C"),
        "body shorting should not add elements\nplain:\n{plain}\nshorted:\n{shorted}"
    );
    // Both FETs survive intact.
    assert_eq!(count(&shorted, "X"), 2);
}

#[test]
fn no_negative_passive_ever_reaches_the_output() {
    let input = temp_file("neg-in.subckt");
    let output = temp_file("neg-out.subckt");
    fs::write(
        &input,
        ".SUBCKT cell A B\n\
         R1 A n1 -250\n\
         R2 n1 n2 100\n\
         C1 n1 0 -3f\n\
         C2 n2 0 1f\n\
         R3 n2 B 50\n\
         Cc A B -0.5f\n\
         .ENDS cell\n",
    )
    .unwrap();

    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(&input)
        .arg("-o")
        .arg(&output)
        .arg("--tau")
        .arg("1e-9")
        .output()
        .unwrap();
    assert!(result.status.success());

    let stderr = String::from_utf8(result.stderr).unwrap();
    assert!(stderr.contains("NEGATIVE VALUES REWRITTEN"), "{stderr}");
    assert!(stderr.contains("R1"), "{stderr}");

    for line in fs::read_to_string(&output).unwrap().lines() {
        let fields: Vec<&str> = line.split_whitespace().collect();
        if fields.len() >= 4 && matches!(&fields[0][..1], "R" | "C") {
            assert!(
                !fields[3].starts_with('-'),
                "negative passive reached the output: {line}"
            );
        }
    }
}

#[test]
fn rejects_colliding_batch_destinations_and_writes_unrelated_inputs() {
    let dir = temp_file("batch-collision");
    fs::create_dir_all(dir.join("second")).unwrap();
    let one = dir.join("cell.sp");
    let two = dir.join("second/cell.sp");
    let independent = dir.join("other.sp");
    for path in [&one, &two, &independent] {
        fs::write(path, ".subckt cell a b\nR1 a b 100\n.ends\n").unwrap();
    }
    let output = dir.join("output");
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .args([&one, &two, &independent])
        .arg("--output-dir")
        .arg(&output)
        .output()
        .unwrap();
    assert!(!result.status.success());
    assert!(!output.join("cell.sp").exists());
    assert!(output.join("other.sp").exists());
}

#[cfg(unix)]
#[test]
fn rejects_output_aliases_of_source_files() {
    let dir = temp_file("batch-alias");
    let source = dir.join("source");
    fs::create_dir_all(&source).unwrap();
    let input = source.join("cell.sp");
    let original = ".subckt cell a b\nR1 a b -100\n.ends\n";
    fs::write(&input, original).unwrap();
    let alias = dir.join("alias");
    std::os::unix::fs::symlink(&source, &alias).unwrap();
    let hardlink = dir.join("hardlink.sp");
    fs::hard_link(&input, &hardlink).unwrap();
    for (flag, destination) in [("--output-dir", alias), ("-o", hardlink)] {
        let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
            .arg(&input)
            .arg(flag)
            .arg(destination)
            .output()
            .unwrap();
        assert!(!result.status.success());
        assert_eq!(fs::read_to_string(&input).unwrap(), original);
    }
}

#[test]
fn generated_element_names_avoid_case_insensitive_passthrough_names() {
    let output = reduce_text(
        "generated-names",
        ".subckt cell a b\n\
         cRED_0001 a b {cap}\n\
         R1 a x 1\n\
         C1 x 0 1f\n\
         .ends\n",
        &[],
    );
    assert_eq!(output.to_ascii_lowercase().matches("cred_0001 ").count(), 1);
    assert!(output.contains("Cred_0002 "), "{output}");
}

#[test]
fn cli_explains_retained_nodes_and_body_ties() {
    let input = temp_file("explain-input.subckt");
    let output = temp_file("explain-output.subckt");
    fs::write(
        &input,
        ".subckt cell a b VSS\nR1 a x 1\nR2 x b 1\nC1 x 0 1f\n\
         M1 a b VSS bulk NMOS\nR3 bulk VSS 1\n.ends\n",
    )
    .unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(input)
        .arg("-o")
        .arg(output)
        .args(["--short-body-to-rail", "--explain"])
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let stdout = String::from_utf8(result.stdout).unwrap();
    assert_eq!(stdout.lines().count(), 1);
    assert!(stdout.contains("\"subcircuit\":\"cell\""), "{stdout}");
    assert!(stdout.contains("\"node\":\"x\""), "{stdout}");
    assert!(stdout.contains("\"device\":\"M1\""), "{stdout}");
    assert!(stdout.contains("\"rail\":\"VSS\""), "{stdout}");
}

#[test]
fn lump_mode_keeps_device_taps_as_resistors_without_losing_power_coupling() {
    let output = reduce_text(
        "lump-lpe",
        ".subckt cell A Y VPWR VGND\n\
         X1 y1 a1 p1 g1 pfet W=1U\n\
         R1 A a1 3\nR2 Y y1 5\nR3 VPWR p1 7\nR4 VGND g1 9\n\
         C1 a1 p1 1f\nC2 A VPWR 2f\nC3 p1 g1 4f\nC4 p1 0 5f\n\
         .ends\n",
        &["-a", "lump"],
    );
    let path = temp_file("lump-lpe-verify.sp");
    fs::write(&path, &output).unwrap();
    let file = parse_file(path).unwrap();
    let elements = &file.subcircuits[0].elements;
    let resistors: Vec<_> = elements
        .iter()
        .filter(|element| element.element_type == "R")
        .collect();
    assert_eq!(resistors.len(), 4, "{output}");
    for (left, right, expected) in [
        ("A", "a1", 3.0),
        ("Y", "y1", 5.0),
        ("VPWR", "p1", 7.0),
        ("VGND", "g1", 9.0),
    ] {
        let found = resistors
            .iter()
            .find(|resistor| {
                resistor.nodes.iter().any(|node| node == left)
                    && resistor.nodes.iter().any(|node| node == right)
            })
            .unwrap_or_else(|| panic!("{output}"));
        assert!((found.value.unwrap() - expected).abs() < 1e-9, "{output}");
    }
    let caps: Vec<_> = elements
        .iter()
        .filter(|element| element.element_type == "C")
        .collect();
    assert_eq!(caps.len(), 4, "{output}");
    for (left, right, expected) in [
        ("a1", "p1", 1e-15),
        ("A", "VPWR", 2e-15),
        ("p1", "g1", 4e-15),
        ("p1", "0", 5e-15),
    ] {
        let found = caps
            .iter()
            .find(|cap| {
                cap.nodes.iter().any(|node| node == left)
                    && cap.nodes.iter().any(|node| node == right)
            })
            .unwrap_or_else(|| panic!("{output}"));
        assert!((found.value.unwrap() - expected).abs() < 1e-27, "{output}");
    }
    assert!(output.contains("X1 y1 a1 p1 g1 pfet W=1U"), "{output}");
}

#[test]
fn lump_mode_keeps_a_two_pin_feedthrough_as_a_pi() {
    let output = reduce_text(
        "lump-feedthrough",
        ".subckt cell A Y\nR1 A tap 20\nR2 tap Y 30\nC1 tap 0 10f\n.ends\n",
        &["--algorithm=lump"],
    );
    let path = temp_file("lump-feedthrough-verify.sp");
    fs::write(&path, &output).unwrap();
    let file = parse_file(path).unwrap();
    let elements = &file.subcircuits[0].elements;
    let resistors: Vec<_> = elements
        .iter()
        .filter(|element| element.element_type == "R")
        .collect();
    assert_eq!(resistors.len(), 1, "{output}");
    assert!(
        (resistors[0].value.unwrap() - 50.0).abs() < 1e-10,
        "{output}"
    );
    assert!(
        resistors[0].nodes.contains(&"A".to_string())
            && resistors[0].nodes.contains(&"Y".to_string())
    );
    let shunts: Vec<_> = elements
        .iter()
        .filter(|element| element.element_type == "C")
        .collect();
    assert_eq!(shunts.len(), 2, "{output}");
    assert!((shunts.iter().map(|cap| cap.value.unwrap()).sum::<f64>() - 10e-15).abs() < 1e-26);
}

#[test]
fn ticer_and_merge_keep_resistors_used_as_current_sensors() {
    for algorithm in ["ticer", "merge"] {
        let output = reduce_text(
            &format!("sensed-{algorithm}"),
            ".subckt cell a out\n\
             R1 a x 1\nR2 x 0 1\nB1 out 0 V=i(r1)\n\
             .ends\n",
            &["-a", algorithm],
        );
        assert!(output.contains("R1 a x 1"), "{output}");
    }
}

#[test]
fn body_shorting_preserves_a_global_body_node() {
    let output = reduce_text(
        "global-body",
        ".global well\n.subckt cell d g s VDD\n\
         M1 d g s WELL NMOS\nR1 well VDD 100\n\
         .ends\n",
        &["--short-body-to-rail"],
    );
    assert!(output.contains("M1 d g s WELL NMOS"), "{output}");
}

#[cfg(unix)]
#[test]
fn atomic_output_preserves_existing_permissions_and_refuses_symlink_destinations() {
    use std::os::unix::fs::{PermissionsExt, symlink};

    let dir = temp_file("atomic-output");
    fs::create_dir_all(&dir).unwrap();
    let input = dir.join("input.sp");
    let target = dir.join("target.sp");
    let link = dir.join("link.sp");
    fs::write(&input, ".subckt cell a b\nR1 a b 1\n.ends\n").unwrap();
    fs::write(&target, "").unwrap();
    fs::set_permissions(&target, fs::Permissions::from_mode(0o600)).unwrap();
    let binary = env!("CARGO_BIN_EXE_rc-reduce");
    let result = Command::new(binary)
        .arg(&input)
        .arg("-o")
        .arg(&target)
        .output()
        .unwrap();
    assert!(result.status.success());
    assert_eq!(
        fs::metadata(&target).unwrap().permissions().mode() & 0o777,
        0o600
    );

    symlink(&target, &link).unwrap();
    let result = Command::new(binary)
        .arg(&input)
        .arg("-o")
        .arg(&link)
        .output()
        .unwrap();
    assert!(!result.status.success());
    assert!(fs::symlink_metadata(link).unwrap().is_symlink());
}

#[test]
fn threshold_shorting_of_device_taps_is_opt_in_and_reports_the_survivor() {
    let input = temp_file("threshold-device-input.sp");
    fs::write(
        &input,
        ".subckt cell A Y VSS\n\
         X1 Y A.t0 VSS VSS nfet\nX2 Y remote VSS VSS nfet\n\
         Rfast a A.t0 20\nRslow A.t0 remote 100\n\
         C1 A.t0 VSS 1f\nC2 A VSS 2f\n.ends\n",
    )
    .unwrap();
    let run = |name: &str, extra: &[&str]| {
        let output = temp_file(name);
        let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
            .arg(&input)
            .arg("-o")
            .arg(&output)
            .args(["-a", "merge", "--r-threshold", "50"])
            .args(extra)
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        (
            fs::read_to_string(output).unwrap(),
            String::from_utf8(result.stdout).unwrap(),
        )
    };
    let (safe, _) = run("threshold-device-safe.sp", &[]);
    assert!(safe.contains("Rfast "), "{safe}");

    let (shorted, verbose) = run(
        "threshold-device-verbose.sp",
        &["--short-device-resistors", "-v"],
    );
    assert!(!shorted.contains("Rfast "), "{shorted}");
    assert!(shorted.contains("Rslow A remote 100"), "{shorted}");
    assert!(shorted.contains("X1 Y A VSS VSS nfet"), "{shorted}");
    assert!(verbose.contains("Merged group: A <- A, A.t0"), "{verbose}");

    let (_, json) = run(
        "threshold-device-explain.sp",
        &["--short-device-resistors", "--explain"],
    );
    assert!(
        json.contains("\"merged_groups\":[{\"survivor\":\"A\",\"members\":[\"A\",\"A.t0\"]}]"),
        "{json}"
    );
}

#[test]
fn lump_verbose_reports_star_details() {
    let input = temp_file("lump-star-input.sp");
    let output = temp_file("lump-star-output.sp");
    fs::write(
        &input,
        ".subckt cell A B C\nR1 A x 10\nR2 B x 20\nR3 C x 30\n.ends\n",
    )
    .unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(input)
        .arg("-o")
        .arg(output)
        .args(["-a", "lump", "-v"])
        .output()
        .unwrap();
    assert!(result.status.success());
    let stdout = String::from_utf8(result.stdout).unwrap();
    assert!(stdout.contains("Star: 3 endpoints"), "{stdout}");
    assert!(stdout.contains("unmatched capacitance"), "{stdout}");
}

#[test]
fn lump_verbose_reports_the_members_and_survivor() {
    let input = temp_file("lump-group-input.sp");
    let output = temp_file("lump-group-output.sp");
    fs::write(
        &input,
        ".subckt cell IN OUT\nR1 in t 5\nC1 t OUT 1p\n.ends\n",
    )
    .unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_rc-reduce"))
        .arg(input)
        .arg("-o")
        .arg(output)
        .args(["-a", "lump", "-v"])
        .output()
        .unwrap();
    assert!(result.status.success());
    let stdout = String::from_utf8(result.stdout).unwrap();
    assert!(stdout.contains("Merged group: IN <- IN, t"), "{stdout}");
}

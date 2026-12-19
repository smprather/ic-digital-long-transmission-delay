//! Exercise SPEF/DSPF from the same API available to downstream Rust crates.

use std::fs::File;
use std::io::{ErrorKind, Write};
use std::path::PathBuf;

use flate2::{Compression, write::GzEncoder};
use open_eda_file_tools_core::{Error, pex};
use pex::SummaryMode;

const SPEF: &str = r#"*SPEF "IEEE 1481-1999"
*DESIGN "tiny"
*DELIMITER :
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 OHM
*NAME_MAP
*1 clk
*2 u1
*PORTS
*P *1 I
*D_NET *1 0.5
*CONN
*P *1 I
*I *2:A I *D buf *C 10 20
*CAP
1 *1 0.125
2 *1 *2:A 0.375
*RES
1 *1 *2:A 3.5
2 *2:A *2:B 1.5
*END
*R_NET next 0.25
*END
"#;

const DSPF: &str = r#"*DSPF "1.0"
*DESIGN "zip"
*C_UNIT 1 FF
*D_NET w 0.75 $ layer=M1
*CONN
*I instance:A I *C 1.5 2.5
*CAP
1 w 0.25
2 w instance:A 0.5 $ layer=M2
*RES
1 w instance:A 7 $ layer=M1
*END
"#;

fn scratch_path(name: &str) -> PathBuf {
    std::env::temp_dir().join(format!("pex_api_{}_{}", std::process::id(), name))
}

#[test]
fn spef_metadata_and_per_net_rc() {
    let path = scratch_path("tiny.spef");
    std::fs::write(&path, SPEF).unwrap();

    let header = pex::header(&path).unwrap();
    assert_eq!(header.standard, "IEEE 1481-1999");
    assert_eq!(header.design, "tiny");
    assert_eq!(header.c_unit, "1 PF");
    assert_eq!(header.r_unit, "1 OHM");
    assert_eq!(header.ports, [("clk".to_owned(), "I".to_owned())]);

    let parsed = pex::parse(&path, true).unwrap();
    assert_eq!(parsed.header, header);
    let net = &parsed.nets[0];
    assert_eq!(net.name, "clk");
    assert_eq!(net.conns[1].name, "u1:A");
    assert_eq!(net.caps[0].node2, None);
    assert_eq!(net.caps[1].node2.as_deref(), Some("u1:A"));
    assert_eq!(net.res[1].node2, "u1:B");

    let summaries = pex::summaries(&path, SummaryMode::Parallel).unwrap();
    assert_eq!(
        pex::summaries(&path, SummaryMode::Stream).unwrap(),
        summaries
    );
    let names: Vec<_> = summaries.iter().map(|net| net.name.as_str()).collect();
    assert_eq!(names, ["clk", "next"]);
    let rc = &summaries[0];
    assert_eq!(
        (rc.total_cap, rc.ground_cap, rc.coupling_cap),
        (0.5, 0.125, 0.375)
    );
    assert_eq!((rc.cap_count, rc.res_count, rc.res_total), (2, 2, 5.0));

    let histogram = pex::histogram(&path, 2, SummaryMode::Stream).unwrap();
    assert_eq!(histogram.bounds, [0.25, 0.375, 0.5]);
    assert_eq!(histogram.counts, [1, 1]);

    std::fs::remove_file(path).unwrap();
}

#[test]
fn gzipped_dspf_keeps_extensions() {
    let path = scratch_path("tiny.dspf.gz");
    let file = File::create(&path).unwrap();
    let mut encoder = GzEncoder::new(file, Compression::default());
    encoder.write_all(DSPF.as_bytes()).unwrap();
    encoder.finish().unwrap();

    let header = pex::header(&path).unwrap();
    assert_eq!(header.standard, "1.0");
    assert_eq!(header.design, "zip");

    let parsed = pex::parse(&path, true).unwrap();
    let net = &parsed.nets[0];
    assert_eq!(net.ext.as_deref(), Some("layer=M1"));
    assert_eq!((net.conns[0].x, net.conns[0].y), (Some(1.5), Some(2.5)));
    assert_eq!(net.caps[1].ext.as_deref(), Some("layer=M2"));
    assert_eq!(net.res[0].value, 7.0);

    let summary = &pex::summaries(&path, SummaryMode::Stream).unwrap()[0];
    assert_eq!(
        (summary.total_cap, summary.coupling_cap, summary.res_total),
        (0.75, 0.5, 7.0)
    );
    let parsed = pex::parse(&path, false).unwrap();
    let net = &parsed.nets[0];
    assert_eq!(
        (net.total_cap, net.ground_cap, net.coupling_cap),
        (0.75, 0.25, 0.5)
    );
    assert!(net.conns.is_empty() && net.caps.is_empty() && net.res.is_empty());
    assert_eq!(pex::parse_streaming(&path).unwrap(), parsed);

    std::fs::remove_file(path).unwrap();
}

#[test]
fn reports_missing_file_and_unterminated_net() {
    let missing = scratch_path("missing.spef.gz");
    let err = pex::header(&missing).unwrap_err();
    assert!(matches!(&err, Error::Io(err) if err.kind() == ErrorKind::NotFound));
    assert!(err.to_string().contains(&missing.display().to_string()));

    let path = scratch_path("malformed.spef");
    std::fs::write(&path, "*DESIGN d\n*D_NET n 1\n").unwrap();
    assert_eq!(pex::header(&path).unwrap().design, "d");
    for mode in [SummaryMode::Parallel, SummaryMode::Stream] {
        let err = pex::summaries(&path, mode).unwrap_err();
        assert!(
            err.to_string()
                .contains("unterminated net block (missing *END)")
        );
    }
    std::fs::remove_file(path).unwrap();
}

#[test]
fn rc_triplets_supply_the_typical_corner() {
    let path = scratch_path("triplets.spef");
    std::fs::write(
        &path,
        "*D_NET n 0.1:0.2:0.3\n*CAP\n1 n 0:0.05:0.1\n2 n q 0.1:0.15:0.2\n\
         *RES\n1 n q 1:2:3\n2 q r +0e1\n*END\n*R_NET other 0.4\n*END\n",
    )
    .unwrap();
    let parsed = pex::parse(&path, true).unwrap();
    let net = &parsed.nets[0];
    assert_eq!(net.total_cap, 0.2);
    assert_eq!((net.caps[0].value, net.caps[1].value), (0.05, 0.15));
    assert_eq!((net.res[0].value, net.res[1].value), (2.0, 0.0));
    for mode in [SummaryMode::Parallel, SummaryMode::Stream] {
        let rows = pex::summaries(&path, mode).unwrap();
        let row = &rows[0];
        assert_eq!(
            (row.total_cap, row.ground_cap, row.coupling_cap),
            (0.2, 0.05, 0.15)
        );
        assert_eq!((row.cap_count, row.res_count, row.res_total), (2, 2, 2.0));
        let histogram = pex::histogram(&path, 2, mode).unwrap();
        assert_eq!((histogram.min, histogram.max), (0.2, 0.4));
        assert_eq!(histogram.counts, [1, 1]);
    }
    std::fs::remove_file(path).unwrap();
}

#[test]
fn malformed_required_rc_values_report_net_record_and_token() {
    let path = scratch_path("invalid-rc.spef");
    let cases = [
        ("*D_NET n 1:2\n*END\n", "*D_NET", "1:2"),
        ("*D_NET n\n*END\n", "*D_NET", "missing"),
        ("*D_NET n 1\n*CAP\n1 n q 0:2:bad\n*END\n", "*CAP", "0:2:bad"),
        ("*D_NET n 1\n*CAP\n1 n q bad 0\n*END\n", "*CAP", "bad"),
        (
            "*D_NET n 1\n*RES\n1 n q 10\n2 n q bogus\n*END\n",
            "*RES",
            "bogus",
        ),
        ("*D_NET n 1\n*RES\n1 n q NaN\n*END\n", "*RES", "NaN"),
        ("*D_NET n 1\n*RES\n1 n q\n*END\n", "*RES", "missing"),
    ];
    for (input, record, token) in cases {
        std::fs::write(&path, input).unwrap();
        let errors = [
            pex::parse(&path, true).unwrap_err(),
            pex::parse_streaming(&path).unwrap_err(),
            pex::summaries(&path, SummaryMode::Parallel).unwrap_err(),
            pex::summaries(&path, SummaryMode::Stream).unwrap_err(),
        ];
        for error in errors {
            let error = error.to_string();
            assert!(
                error.contains("net \"n\"") && error.contains(record) && error.contains(token),
                "{error}"
            );
        }
    }
    std::fs::remove_file(path).unwrap();
}

#[test]
fn ports_resolve_after_header_collection() {
    let path = scratch_path("ports.spef");
    std::fs::write(
        &path,
        "*PORTS\n*2 I *C 0 1\nA[0] B\n*P *1 O\n*NAME_MAP\n*1 out\n*2 in\n\
         *D_NET n 0\n*CONN\n*P local I\n*END\n",
    )
    .unwrap();
    let header = pex::header(&path).unwrap();
    assert_eq!(
        header.ports,
        ["in", "A[0]", "out"]
            .into_iter()
            .zip(["I", "B", "O"])
            .map(|(name, direction)| (name.to_owned(), direction.to_owned()))
            .collect::<Vec<_>>()
    );
    for mode in [SummaryMode::Parallel, SummaryMode::Stream] {
        let (summary_header, rows) = pex::summaries_with_header(&path, mode).unwrap();
        assert_eq!(summary_header, header);
        assert_eq!(rows[0].name, "n");
    }
    std::fs::remove_file(path).unwrap();
}

#[test]
fn multi_batch_parallel_and_stream_agree_across_1t_and_4t_with_physical_nets() {
    use std::fmt::Write as _;

    // Build a > 5 MiB SPEF so both parallel chunk splitting (> 64 KiB) and
    // bounded 4 MiB streaming batches (including a > 4 MiB chunk boundary cut)
    // are thoroughly exercised alongside *D_PNET physical nets, *R_NET, triplets,
    // and `$` DSPF extensions.
    let n_nets = 10_000usize;
    let mut text = String::with_capacity(7 * 1024 * 1024);
    text.push_str(
        "*SPEF \"IEEE 1481-1999\"\n*DESIGN \"chip\"\n*DIVIDER /\n*DELIMITER :\n*NAME_MAP\n",
    );
    for i in 1..=n_nets {
        let _ = writeln!(text, "*{i} top/u_{}/net_{i}", i % 32);
    }
    text.push_str("*PORTS\n*1 I\n");
    for i in 1..=n_nets {
        if i % 500 == 0 {
            let _ = writeln!(text, "*D_PNET *{i} 1.0\n*CAP\n1 *{i}:1 1.0\n*END");
            continue;
        }
        let kind = if i % 7 == 0 { "*R_NET" } else { "*D_NET" };
        let _ = writeln!(
            text,
            "{kind} *{i} 0.1:{:.3}:0.9 $ lvl={}",
            0.25 + (i % 5) as f64 * 0.1,
            i % 4
        );
        text.push_str("*CONN\n");
        let _ = writeln!(text, "*I *{i}:Y O *C 1.5 2.5 *D BUF");
        text.push_str("*CAP\n");
        for k in 1..=10 {
            if k % 3 == 0 {
                let _ = writeln!(text, "{k} *{i}:{k} *1:1 0.01 $ M2");
            } else {
                let _ = writeln!(text, "{k} *{i}:{k} 0.02");
            }
        }
        text.push_str("*RES\n");
        for k in 1..=10 {
            let _ = writeln!(text, "{k} *{i}:{k} *{i}:{} 1.5 $ M1", k + 1);
        }
        text.push_str("*END\n");
    }
    assert!(text.len() > 5 * 1024 * 1024);

    let path = scratch_path("multi_batch.spef");
    std::fs::write(&path, &text).unwrap();

    open_eda_file_tools_core::threads::set_threads(Some(1)).unwrap();
    let par_1t = pex::summaries(&path, SummaryMode::Parallel).unwrap();
    let str_1t = pex::summaries(&path, SummaryMode::Stream).unwrap();

    open_eda_file_tools_core::threads::set_threads(Some(4)).unwrap();
    let par_4t = pex::summaries(&path, SummaryMode::Parallel).unwrap();
    let str_4t = pex::summaries(&path, SummaryMode::Stream).unwrap();
    let full_4t = pex::parse(&path, true).unwrap();

    open_eda_file_tools_core::threads::set_threads(None).unwrap();

    let expected_electrical = n_nets - (n_nets / 500);
    assert_eq!(par_1t.len(), expected_electrical);
    assert_eq!(par_1t, str_1t);
    assert_eq!(par_1t, par_4t);
    assert_eq!(par_1t, str_4t);
    assert_eq!(full_4t.nets.len(), expected_electrical);
    assert_eq!(full_4t.nets[0].name, "top/u_1/net_1");
    assert_eq!(full_4t.nets[0].ext.as_deref(), Some("lvl=1"));
    assert_eq!(full_4t.nets[0].caps.len(), 10);
    assert_eq!(full_4t.nets[0].res.len(), 10);

    // Unterminated block in a later streaming batch must still fail with UNTERMINATED_NET.
    let mut bad = text;
    bad.push_str("*D_NET *1 0.5\n*CAP\n1 *1:1 0.5\n");
    let bad_path = scratch_path("multi_batch_bad.spef");
    std::fs::write(&bad_path, &bad).unwrap();
    for mode in [SummaryMode::Parallel, SummaryMode::Stream] {
        let err = pex::summaries(&bad_path, mode).unwrap_err().to_string();
        assert!(
            err.contains("unterminated net block (missing *END)"),
            "{err}"
        );
    }

    std::fs::remove_file(&path).unwrap();
    std::fs::remove_file(&bad_path).unwrap();
}

use super::*;
use flate2::{Compression, write::GzEncoder};
use std::fs;
use std::io::BufWriter;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

struct Scratch(std::path::PathBuf);

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn fixture(directory: &Path) -> (std::path::PathBuf, std::path::PathBuf, CellFilter) {
    let plain = directory.join("perf.lib");
    let gzip = directory.join("perf.lib.gz");
    let mut writer = BufWriter::new(File::create(&plain).unwrap());
    writeln!(writer, "library (perf) {{").unwrap();
    let mut state = 91u64;
    // Variable table data sustains both scanning and inflation work. Keep
    // only ten cells so building the result cannot hide reader overhead.
    for i in 0..16_000 {
        let name = if i < 10 { "BUF" } else { "OTHER" };
        writeln!(
            writer,
            "cell ({name}{i}) {{ area : 1; pin(Y) {{ timing() {{ cell_rise (t) {{ values("
        )
        .unwrap();
        for row in 0..18 {
            write!(writer, "\"").unwrap();
            for column in 0..64 {
                state = state.wrapping_mul(6364136223846793005).wrapping_add(1);
                write!(
                    writer,
                    "0.{:06}{}",
                    (state >> 32) % 1_000_000,
                    if column == 63 { "" } else { ", " }
                )
                .unwrap();
            }
            writeln!(writer, "\"{}", if row == 17 { "" } else { "," }).unwrap();
        }
        writeln!(writer, "); }} }} }} }}").unwrap();
    }
    writeln!(writer, "}}").unwrap();
    writer.flush().unwrap();
    let mut encoder = GzEncoder::new(File::create(&gzip).unwrap(), Compression::fast());
    io::copy(&mut File::open(&plain).unwrap(), &mut encoder).unwrap();
    encoder.finish().unwrap();
    (plain, gzip, CellFilter::regex(r"^BUF[0-9]+$").unwrap())
}

#[test]
#[ignore = "release-mode performance test; run it explicitly on Liberty parser changes"]
fn selective_digest_performance() {
    let _limit_lock = crate::threads::TEST_LIMIT_LOCK.lock().unwrap();
    let timestamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let directory = Scratch(std::env::temp_dir().join(format!("open-eda-liberty-{timestamp}")));
    fs::create_dir(&directory.0).unwrap();
    let (plain, gzip, filter) = fixture(&directory.0);
    let threads = crate::threads::budget();
    assert!(
        threads > 1,
        "the parallel reader benchmark needs two or more CPUs"
    );

    for path in [plain, gzip] {
        let label = path.file_name().unwrap().to_str().unwrap();
        let expected = crate::input::format_digest(
            blake3::Hasher::new()
                .update_reader(File::open(&path).unwrap())
                .unwrap()
                .finalize(),
        );
        let measure = |digest: bool, separate: bool| {
            let start = Instant::now();
            let document = parse_file_document_inner(
                path.to_str().unwrap(),
                Some(&filter),
                TableLoading::raw(),
                None,
                digest,
                None,
                super::MemoryMode::Fast,
                None,
            )
            .unwrap();
            // Match the complete result of a same-read parse using the old
            // workflow: reopen the file and hash a second buffer, with the
            // same algorithm and the same CPU budget.
            let second_digest = separate.then(|| {
                let raw = fs::read(&path).unwrap();
                crate::threads::install(|| {
                    crate::input::format_digest(blake3::Hasher::new().update_rayon(&raw).finalize())
                })
            });
            let elapsed = start.elapsed();
            assert_eq!(document.cells.len(), 10);
            assert_eq!(
                document.digest.as_ref().or(second_digest.as_ref()),
                (digest || separate).then_some(&expected)
            );
            elapsed
        };
        let _ = measure(false, false);
        let _ = measure(true, false);
        let _ = measure(false, true);
        let mut base = Vec::new();
        let mut hashed = Vec::new();
        let mut separate = Vec::new();
        for i in 0..7 {
            // Rotate order to balance the effects of runner load and cache
            // state across the three measurements.
            for offset in 0..3 {
                match (i + offset) % 3 {
                    0 => base.push(measure(false, false)),
                    1 => hashed.push(measure(true, false)),
                    _ => separate.push(measure(false, true)),
                }
            }
        }
        let median = |times: &mut [Duration]| {
            times.sort_unstable();
            times[times.len() / 2].as_secs_f64()
        };
        let baseline = median(&mut base);
        let with_digest = median(&mut hashed);
        let separate_digest = median(&mut separate);
        let overhead = with_digest / baseline;
        println!(
            "{label} ({threads} threads): {baseline:.3} s without digest, {with_digest:.3} s in the same read ({:+.1}%), {separate_digest:.3} s with a second read",
            (overhead - 1.0) * 100.0
        );
        // The plain/gzip no-digest overhead is reported for visibility. Gate
        // on the cost recovered from the equivalent second-read workflow so
        // the comparison accounts for hashing and I/O speeds on this runner.
        assert!(
            with_digest <= baseline + 0.75 * (separate_digest - baseline)
                && with_digest < separate_digest,
            "{label}: same-read hashing must eliminate at least 25% of the separate digest cost"
        );

        let cells = (0..10).map(|i| format!("BUF{i}")).collect();
        let progress = ParseProgress::default();
        crate::threads::set_threads(Some(1)).unwrap();
        let selected = parse_file_document_filtered(
            path.to_str().unwrap(),
            Some(&CellFilter::Names(cells)),
            true,
            Some(&progress),
        );
        crate::threads::set_threads(None).unwrap();
        let selected = selected.unwrap();
        assert_eq!(selected.cells.len(), 10);
        assert_eq!(selected.digest.as_deref(), Some(expected.as_str()));
        assert_eq!(
            selected.render_source_text().unwrap().len(),
            selected.source_len
        );
        if path.extension().is_some_and(|ext| ext == "lib") {
            let mut source = fs::OpenOptions::new().write(true).open(&path).unwrap();
            source.write_all(b"L").unwrap();
            assert!(matches!(
                selected.render_source_text(),
                Err(WriteError::Changed(_))
            ));
        }
    }
}

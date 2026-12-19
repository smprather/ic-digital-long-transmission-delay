# Combined DEF instance and power-grid extraction

`def::read_def_instances_and_pdn` opens the DEF once. It builds each batch's
owned instance boxes in its parser workers and merges chunks in DEF order.
With one worker, it parses the batch directly. All strategies below produced
the same ordered result for each design, including wire attributes, via
placements, and polygon vertices.

The four-worker change reduced the CVA6 median from 99 to 78 ms for plain DEF
and from 108 to 91 ms for gzip. The million-instance gzip went from 352 to
289 ms. The bounded overlap prototype reached 252 ms on the latter, with
about 19 MiB more peak RSS. It was slower on CVA6 and raised RSS there by
about 13 MiB. The reader uses worker-local box construction with sequential
batch framing.

## Measurements

Each cell reports the median time in ms, observed time range, and median
whole-process peak RSS in MiB. Runs used warm input on a local NVMe filesystem,
Rust 1.100.1, and the workspace release profile and lockfile. Each process was
restricted to CPU IDs 2–5 on an AMD Ryzen 9 5900X, four distinct physical cores.
Each case had one warm-up, followed by nine CVA6 or five generated-design runs
with shuffled strategy order. Both readers in the concurrent control shared the
same four-core affinity mask. Cold-storage performance was outside this run.

| Strategy | CVA6 plain | CVA6 gzip | 1M instances plain | 1M instances gzip |
| --- | ---: | ---: | ---: | ---: |
| Baseline combined, 1 worker | 141.6 (140.1–157.6), 99.5 | 151.7 (145.6–175.0), 103.0 | 391.6 (365.4–403.8), 282.2 | 483.8 (480.4–527.5), 280.5 |
| Worker-local boxes, 1 worker | 139.4 (136.3–161.9), 92.8 | 152.0 (142.6–160.3), 96.6 | 365.5 (346.8–400.5), 276.2 | 466.6 (435.1–481.0), 276.4 |
| Baseline combined, 4 workers | 98.8 (93.3–111.3), 103.9 | 108.2 (102.3–121.6), 106.9 | 239.2 (232.9–281.1), 287.4 | 351.7 (327.9–386.4), 285.9 |
| Worker-local boxes, 4 workers | 78.1 (74.2–91.2), 101.4 | 91.4 (84.9–102.6), 101.5 | 193.9 (191.6–228.2), 284.3 | 289.0 (286.0–317.8), 284.3 |
| Scanner overlap alone, 4 workers | 97.1 (90.8–117.4), 115.9 | 106.9 (96.1–118.6), 116.4 | 211.4 (208.7–249.5), 305.7 | 287.7 (265.0–317.2), 304.0 |
| Worker-local boxes and overlap, 4 workers | 86.1 (82.9–93.1), 115.2 | 100.1 (90.3–111.1), 114.5 | 197.2 (196.8–209.4), 302.9 | 251.9 (246.0–273.4), 302.8 |
| Separate calls in sequence, 4 workers | 114.5 (108.3–128.0), 113.5 | 134.4 (128.1–156.5), 115.0 | 324.0 (301.1–342.7), 293.7 | 425.8 (418.8–435.7), 293.8 |
| Separate calls concurrently, 4 workers | 91.2 (84.2–108.2), 120.8 | 104.0 (94.3–125.3), 117.4 | 245.1 (238.0–248.1), 297.2 | 314.3 (285.5–368.3), 297.0 |

CVA6 produced 301,550 boxes, 12,096 wires, and 58,752 via placements. The
generated DEF produced 1,000,000 boxes and 2,396 wires. Neither result had
unresolved vias.

## Reproduction

Build and run `core/examples/def_pdn_bench.rs` with identical compiler and
library inputs in the baseline (`61027ff`) and comparison checkouts. Copy the
same example into the baseline checkout. The first field is elapsed seconds
from opening the DEF to materializing both results. The remaining fields are
counts and an ordered fingerprint. The program parses the LEF before timing
and performs comparison hashing, printing, and destruction afterward. Compare
fingerprints from builds using the same toolchain.

```bash
uv run python -m tests.gen.design_gen -o /tmp/eda-review-million -n 1000000 -s 1
gzip -dc /tmp/eda-review-million/design.def.gz > /tmp/eda-review-million/design.def
cargo build --release --offline --locked -p open-eda-file-tools-core --example def_pdn_bench
taskset -c 2-5 target/release/examples/def_pdn_bench combined 4 \
  /tmp/eda-review-million/design.def.gz /tmp/eda-review-million/design.lef
```

For the routed benchmark, use `cva6.def.gz` with `sg13g2_tech.lef` and
`sg13g2_stdcell.lef` in that order. Derive the plain DEF from the same gzip.
Run each case in a fresh process, using `wait4` or an equivalent per-process
peak RSS counter. The `separate` and `parallel` modes use two DEF opens.

The overlap variants used `for_each_batch` and `threads::install_for` around
the combined reader's `COMPONENTS` batches. The feeder recorded the end
marker and deferred a scanner error until the preceding complete records were
parsed. The scanner occupied one CPU in the worker budget. Both variants
passed the same batch-boundary and file-order error tests before measurement.

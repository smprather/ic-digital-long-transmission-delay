# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RC reduction tool for SPICE subcircuit (`.subckt`) models. Parses parasitic RC networks from IC layout extraction (PEX), reduces them using TICER, merge, or LPE lump reduction, and outputs simplified `.subckt` files.

## Development Environment

- Rust 1.96+
- Build/test tool: Cargo

## Commands

- **Run:** `cargo run -- <input.subckt> -o <output.subckt> [options]`
- **Batch:** `cargo run -- <inputs...> --output-dir <dir> [options]`
- **Test:** `cargo test`
- **Lint:** `cargo clippy --all-targets` and `cargo fmt --check` — both must be
  clean; the tree is kept warning-free.
- **Build:** `cargo build --release`

No external crates. Keep it that way unless there is a strong reason —
parallelism is built on `std::thread`, not rayon.

## Architecture

- `src/main.rs` — CLI, batch driver, parallel subcircuit scheduling
- `src/value.rs` — SPICE engineering notation parser/formatter
- `src/parser.rs` — `.subckt` file parsing and writing
- `src/graph.rs` — RC network graph representation
- `src/ticer.rs` — TICER reduction algorithm
- `src/merge.rs` — Series and parallel reduction
- `src/lump.rs` — LPE island contraction and feedthrough π and T models
- `src/ports.rs` — Body-tap paths and supply detection
- `src/device_merge.rs` — Parallel-FET merging: strict, keyed (`--merge-key-params`) and bucketed
- `src/explain.rs` — `--explain` JSON report rendering

## Domain Context

SPICE subcircuit models (`.subckt`) define circuit components with resistor-capacitor (RC) networks. RC reduction simplifies these networks while preserving electrical behavior, reducing simulation time.

### Element formats

Resistors and capacitors may use either simple or model/param format:
- `R1 n1 n2 100`
- `R6 n1 n2 res_mod R=1125.3 TC1=0.0001 TC2=0.0000006`

Merge and TICER use effective resistance, including supported instance
multipliers. They hold unsupported or modeled passives in place and propagate
simple numeric temperature coefficients only where supported.

Values may carry trailing unit text (`1.5pF`, `1kohm`, `10nH`); letters after
the SPICE scale suffix are ignored. A bare `F` is femto, not farads, and `A` is
atto. A tail containing anything but letters (`1u*2`, `2r_poly`) makes
`parse_value` fail: expressions and digit-led model names must stay
non-numeric, or distinct values compare equal and devices merge wrongly. Atto
is parsed but never emitted; sub-femto values print in scientific notation.

`format_value` never emits the milli suffix: `M` is milli in SPICE but reads as
mega to most engineers and to some simulators, and case-insensitivity means `m`
cannot disambiguate it. `FORMAT_TABLE` therefore carries a separate match
threshold and divisor so the unsuffixed band spans `0.001`–`999.9` and prints
plain decimals. Do not "simplify" that back into one column, and do not re-add
a milli row. Parsing still accepts `M`/`m` on input.

### Node protection and body shorting

TICER and merge hold ports, named rails, globals and nodes seen by devices or
voltage expressions. Graph identities are ASCII case-insensitive. Preserve
raw device records and reserve generated names against every original
instance, including opaque passives.

Full lump mode treats every intrinsic non-RC element terminal as an island
endpoint: ports, MOS and diode terminals, voltage sources, and held
capacitors. Intrinsic means the element type's node count, not
`Element::nodes`, because the parser appends `V(...)` probe references
there. Probe-only nodes stay observed. Threshold mode keeps the older
boundary rule. Device record spellings are rewritten to the canonical node
name when a terminal is retargeted.

Supply detection follows bounded passive resistor paths from declared pins
to recognized MOS bodies. Other pins end the search. Body shorting is opt-in
and requires a unique reachable declared rail. Update both parsed nodes and
the raw instance text when rewriting device terminals.

### Negative passives

When parsing numeric passives, negative R becomes `|R|`,
negative C is turned into a text-only element whose `raw_line` is the original
line commented out, and each rewrite is recorded in `SpiceFile::negatives` and
printed by `report_negatives` under a `!!!` banner. Do not make this quiet or
optional — simulators disagree about negative passives and the input that
produced one is an extraction bug.

Keeping the magnitude during parsing preserves the element's original
connectivity. Explicit lumping uses the same connectivity rules for the
corrected resistor as for the rest of its island. The capacitor comment
retains the input value and stays a comment on a second pass.

TICER retains nodes touching non-positive resistances and checks that all
replacement values are finite before modifying the graph.

### Capacitance redistribution

Default TICER projects capacitor energy through the DC elimination weights
and retains nodes whose projection cannot be expressed with positive
capacitors. Approximate TICER uses conductance-weighted redistribution.
Every named rail is an independent capacitor endpoint. Lump projects each
capacitor through its terminals' harmonic weights onto the island endpoints
and reports the unrepresentable remainder per star island. Two-pin
feedthroughs use a π model with one DC-equivalent resistor. Islands with
three or more endpoints become a star: the
elimination supplies the exact terminal conductance matrix, and
`star::fit_spokes` minimises the relative squared error of `r_i + r_j`
against the effective resistances with `r >= 0`. A fitted zero spoke is
emitted as `1e-6` so every simulator sees a positive resistor.

### Batch handling

`run` loops over `args.inputs` sequentially and calls `run_one` per file, so
peak memory is bounded by the largest file rather than the batch. A failing
file is counted and skipped, never aborting the batch; the process still exits
non-zero. Validate all output paths before reducing a batch, reject collisions
and input aliases, and atomically replace a destination after the write.

Exactly one of `-o` / `--output-dir` is required, and `-o` rejects more than one
input rather than silently writing every result to the same path.

### Parallelism

`reduce_all` in `main.rs` reduces subcircuits on a worker pool (`std::thread`,
no external crate) fed by a shared `AtomicUsize` cursor — subcircuit sizes vary
by orders of magnitude, so fixed chunking load-balances badly. `reduce_one`
takes `&Subcircuit` and returns owned elements, which is what lets workers share
the input immutably. Results are sorted back into input order, so `--jobs` never
changes the output. There is a test asserting exactly that; keep it passing.

Peak memory scales with worker count because each in-flight subcircuit holds a
whole graph. `--jobs` is the knob.

TICER's own loop is **not** parallelisable as written: it is a tau-ordered
greedy elimination whose every step mutates its neighbours' edges. Connected-
component decomposition does not rescue it either — coupling capacitors fuse
the whole netlist into one component. Making the kernel parallel needs
distance-2 independent-set batching, which changes elimination order and
therefore results.

### Output fidelity

Comments and blank lines inside a `.SUBCKT` are parsed as text-only elements
(`Element::is_text_only`) so they survive rewriting. `to_subcircuit` keeps
surviving elements in their original file position and appends newly created
ones, so reduced netlists diff cleanly against their source.

Non-fatal parse problems go into `SpiceFile::warnings`, which `main` prints to
stderr. An R or C whose value cannot be read becomes a passthrough — that
silently blocks reduction, so it must always warn. Real sky130 extraction does
hit this: `res_generic_m5` resistors carry `w=`/`l=` geometry with no `R=`, so
their value is only knowable from the model.

Use `validation/port-response.py` to compare DC and complex AC admittance,
including coupling. `validation/charge-conservation.py` measures the settled
charge after subtracting DC conduction. Both tools apply the reducer to the
full extraction before stripping devices from the simulated RC kernels.

### Performance characteristics

`elements_between` scans the lower-degree endpoint. This is not a micro-
optimisation: ground carries an edge to nearly every node, and scanning it once
per neighbour made `merge` O(N^2) — 12 s at 8k nodes, and it did not finish at
100k. Keep the smaller-side scan.

Hot read paths use the borrowed iterators (`iter_elements_at`,
`iter_of_type_at`), not the cloning `elements_at` / `resistors_at` family. An
`RcElement` owns four `String`s plus a param map; `compute_tau` runs once per
node and again per neighbour of every elimination, so cloning there dominated
the profile.

The remaining ceiling is `String`-keyed `BTreeMap`s — about a third of kernel
time is `memcmp` on keys, and allocator contention caps parallel scaling near
4x. Interning node and element names to `u32` indices is the next real win and
would lift both single-thread speed and the parallel ceiling.

`ResistorShorts` builds the resistor adjacency once per subcircuit and caches
bounded paths from each port for supply detection and body shorting.

## Workflow

- Keep `README.md` in sync with any changes to configuration, CLI options,
  usage, or behavior.
- Help text lives in `usage()` in `main.rs`. It uses a leading `\` and literal
  newlines — never line continuations, because a trailing `\` inside a Rust
  string literal eats the following line's indentation and silently flattens
  the help output.
- Claims about performance or behaviour in the docs are measured, not
  estimated. If you change one, re-measure it.

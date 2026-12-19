# rc-reduce

Reduces parasitic RC networks in SPICE subcircuit (`.subckt`) models produced by
IC layout extraction (PEX), so they simulate faster while preserving electrical
behaviour where it matters.

Post-layout netlists are dominated by interconnect parasitics: a cell that
contains four transistors can carry hundreds of extracted resistors and
capacitors. Most of those internal nodes have time constants far below anything
the simulation resolves. This tool removes them and folds their effect into the
nodes that remain.

- **Three reduction modes** for accuracy-sensitive extraction, algebraic
  simplification, and fast lumped standard-cell simulation.
- **Preserved netlist structure** including ports, device instances, comments,
  and library corner sections.
- **Batch-capable** — many files per invocation, subcircuits reduced in
  parallel, byte-identical results regardless of thread count.
- **No dependencies** — pure `std`, single static binary.

## Installation

Requires Rust 1.96+ and Cargo.

```
cargo build --release
```

The binary lands at `target/release/rc-reduce`.

## Quick start

One file:

```
rc-reduce cell.subckt -o cell_reduced.subckt -v
```

A whole library in one invocation, one output per input:

```
rc-reduce cells/*.subckt --output-dir reduced/
```

## Options

| Option | Description | Default |
|---|---|---|
| `-o, --output <FILE>` | Output file. Single input only. | — |
| `--output-dir <DIR>` | Output directory, one file per input. Created if absent. | — |
| `-a, --algorithm <NAME>` | `ticer`, `merge`, `lump`, or `ideal-cell` | `ticer` |
| `--tau <VALUE>` | TICER elimination threshold, seconds | `1e-14` |
| `--max-fill <N>` | TICER max fill-in edges per elimination | `6` |
| `--r-threshold <R>` | Merge: collapse resistors below this value | `0` (off) |
| `--short-device-resistors` | Apply the merge threshold across device terminals | off |
| `--power-ports <LIST>` | `auto` or comma-separated port names | `auto` |
| `--ground-ports <LIST>` | `auto` or comma-separated port names | `auto` |
| `--subckt <NAME>` | Reduce only the named subcircuit | all |
| `--short-body-to-rail` | Tie recognized FET bodies to a unique local rail | off |
| `--body-max-resistance <R>` | Maximum body-to-port path resistance in ohms | `2500` |
| `--fet-models <LIST>` | Additional four-terminal FET wrapper names | empty |
| `--merge-devices` | Combine compatible parallel MOSFETs by summing `m` | on for `lump` and `ideal-cell` |
| `--no-merge-devices` | Keep parallel devices as separate instances | — |
| `--merge-key-params <LIST>` | Only these parameters must match to merge; other numeric ones are `m`-weighted averaged | all must match |
| `--merge-bucket <N>` | Merge at most `N` fingers into each instance | no cap |
| `--merge-sort-param <NAME>` | Sort each group by this parameter before bucketing (needs `--merge-bucket`) | input order |
| `--approximate` | Allow approximate TICER capacitance redistribution | off |
| `--explain` | Emit one JSON report per subcircuit to stdout | off |
| `-j, --jobs <N>` | Subcircuits reduced in parallel | CPU count |
| `-v, --verbose` | Print reduction statistics | off |

Exactly one of `-o` / `--output-dir` is required. Options accept both
`--tau 1e-9` and `--tau=1e-9` forms.

### Examples

```
# Lump extracted standard-cell routing and keep coupling between nets
rc-reduce cell.pex_rc.spice -o cell_lumped.spice -a lump

# Inspect conservative TICER decisions in a JSON report
rc-reduce cell.pex_rc.spice -o cell_reduced.spice --explain

# Algebraic series and parallel reduction
rc-reduce block.subckt -o block_reduced.subckt -a merge

# Short extracted resistors below 50 ohms, including device taps
rc-reduce cell.pex_rc.spice -o cell_partial.spice \
    -a merge --r-threshold 50 --short-device-resistors -v

# Standard-cell flow: release body nodes for elimination
rc-reduce cell.pex_rc.spice -o cell_r.spice --short-body-to-rail

# Name the supplies explicitly instead of auto-detecting
rc-reduce block.subckt -o out.subckt --power-ports VDD,VDDIO --ground-ports VSS

# Batch a cell library, bounded to 8 workers
rc-reduce lib/*.subckt --output-dir reduced/ --jobs 8
```

## How reduction works

### TICER (default)

TICER eliminates internal nodes in increasing order of local time constant
`τ = C_node / Σg`. It keeps declared pins, global and named supply nets, and
nodes referenced by active devices or understood voltage expressions. Net
identity is case-insensitive.

TICER forms the resistive Schur complement and projects capacitance through
the eliminated node's DC voltage. This preserves the DC term and first
frequency-dependent term of port admittance at nominal temperature. A node
stays when the projection would require a negative capacitor or the
replacement cannot be formed safely. Capacitors keep their original coupling
endpoints, including distinct power and ground nets. `--max-fill` caps
potential resistor replacements for stars of degree three or greater.

`--approximate` enables conductance-weighted redistribution without requiring
the first admittance term to match. Use the port-response tool to choose a
threshold for the frequency range and error budget of your simulation.

### Merge

Merge combines compatible series and parallel passives. Resistor multiplicity
is included in the effective value. Modeled passives and unsupported instance
parameters are kept. Simple numerical temperature coefficients are propagated
where supported. `--r-threshold` optionally shorts small compatible resistors.
Add `--short-device-resistors` to apply that threshold to extracted device taps
as well. The opt-in pass checks effective input resistance and retargets
terminals on contracted groups. A group that would short distinct boundary
pins stays intact. The usual equivalent series and parallel merges run
afterward.

### Lump for LPE standard cells

`-a lump` replaces resistor-connected routing islands with compact models.
An endpoint is any intrinsic terminal of a non-RC element: a subcircuit pin,
a transistor or diode terminal, a voltage source, or the node of a held
capacitor. This applies to signal, power, and ground routing. It emits one
summed linear capacitor per pair of coupled terminals, including
supply-to-supply and supply-to-ground pairs. Caps whose plates become
equipotential are recorded in comments. Modeled or symbolic capacitors
retain their own instance semantics.

An island touching one endpoint contracts to it. An island touching two
becomes a feedthrough: a π model with one DC-equivalent resistor. An island
touching three or more becomes a star: one center node with one spoke
to every endpoint, fitted so that each pair's spoke sum best matches the
island's exact effective resistance. The fit is exact for three endpoints
and a relative least-squares approximation above that. Each star reports its
endpoint count, worst resistance error, and unmatched capacitance in a
comment and under `-v`.

Capacitance is projected through each terminal's DC voltage weights and any
reduction in its summed value is recorded in a comment. Islands whose
resistance has no readable value, that span a voltage source, or that
reference an interior node stay intact. Ideal voltage-source terminals are
kept distinct. Lump mode is intended for fast functional simulation where
internal wire delay and supply droop can be approximated by a compact
resistive network.

### Ideal wiring for static CMOS cells

Use `-a ideal-cell` when extracted resistors represent cell wiring you want
to treat as ideal:

```sh
rc-reduce extracted.spice -o compact.spice -a ideal-cell
```

This shorts numeric linear wiring resistors, including device taps and
internal signal wiring. It rejects resistor islands that join distinct
protected nodes, as well as resistors whose value or current measurement
cannot be reduced. It sums parallel linear caps and combines series caps
whose shared node connects only those two caps. The default MOSFET merge
then combines compatible fingers, including four-pin MOSFET subcircuit
instances. Use `--fet-models` for wrappers with custom model names. Distinct
models, connections or device parameters can require separate instances.
Use this mode for ideal-wire cell views when internal wire delay and supply
droop can be omitted.

### Parallel MOSFET merging

`lump` and `ideal-cell` run this pass after reducing the routing resistors. The pass
combines compatible primitive MOSFETs and recognized four-terminal wrappers
that share the same terminal connections, model, and electrical parameters.
The resulting instance retains the sum of the input multiplicities in `m`.
Explicit positive junction areas and perimeters are weighted by input
multiplicity. Individual current measurements protect the named devices.

A four-pin `X` instance counts as a FET when its model is a recognized MOS
wrapper or is listed in `--fet-models`. Otherwise it needs both a FET-like
model name (a token starting with `nmos`, `pmos`, `nfet`, `pfet`, `nch` or
`pch`, such as `nch_svt_mac` or `sg13_lv_nmos`) and FET geometry (`l` with `w`
or `nfin`). Other four-pin subcircuits are never given an `m`.

Fingers written with drain and source reversed are merged by swapping the
paired parameters (`ad`/`as`, `pd`/`ps`, `nrd`/`nrs`, `sa`/`sb`, `rbpd`/`rbps`,
`rbdb`/`rbsb`). The swap is only made when every parameter is known to be
symmetric under it. `geomod`, `rgeo` and `swjunasy` allow it only when zero.
Fingers with any other parameter keep their orientation, and still merge with
fingers that have the same orientation.

Use `--no-merge-devices` to retain all device instances, or
`--merge-devices` to request merging with another reduction algorithm.

#### Keyed and bucketed merging

By default every parameter except `m` and the junction areas and perimeters
must match. Extracted cells usually give each finger different layout
parameters, so strict matching often merges nothing. Three options relax it.
None of them names a PDK parameter; which parameters are electrically inert
depends on the model, so the site supplies the list.

- `--merge-key-params w,l,nfin,...` groups fingers that agree on the listed
  parameters, compared case-insensitively. Listing one of a drain/source pair
  (`sa`, `nrd`, `rbpd`, ...) also keys its partner. Other finite numeric
  parameters are replaced by their `m`-weighted mean, so their first moment
  over the merged fingers is preserved. A value every finger shares keeps its
  original spelling. Other symbolic parameters must still match, and every
  averaged parameter must be present on all fingers. Junctions left out of the
  list keep the default positive-value averaging; listed junctions must match.
  Integer mode selectors are averaged like any other number, so list them.
- `--merge-bucket N` splits each group into consecutive runs of at most `N`
  fingers. `1` merges nothing; a value at least the group size merges it whole.
- `--merge-sort-param NAME` sorts each group by that numeric parameter before
  bucketing, so each instance spans a narrow range of it. Ties keep input
  order. Name the parameter explicitly: an inert one with sentinel values
  would sort meaninglessly.

Each merged instance keeps the name and position of its earliest input finger.
`--no-merge-devices` disables merging even when these options are given.

### Body shorting for standard cells

`--short-body-to-rail` retargets a recognized MOS body to its unique declared
rail when a local resistor path meets `--body-max-resistance`. Paths stop at
other pins. Bodies already on a boundary, with ambiguous rail paths, or
outside the resistance limit are kept. Supply auto-detection uses the same
bounded paths. Use `--power-ports` and `--ground-ports` to give explicit names.

Raw MOS devices and recognized four-terminal wrappers, including sky130
MOS wrappers, are eligible. Use `--fet-models model1,model2` for additional
wrappers with drain, gate, source, and body order. Enable body shorting for
standard cells whose body tap resistance can be discarded.

## Input handling

Resistors and capacitors may use the simple or the model/parameter form:

```
R1 n1 n2 100
R6 n1 n2 res_mod R=1125.3 TC1=0.0001 TC2=0.0000006
C1 n1 0 1.5pF
```

- `+` continuation lines are folded into the line they extend.
- Values may carry unit text: `1.5pF`, `1kohm`, `10nH` all parse. Letters
  after the SPICE scale suffix are ignored. As in SPICE, a bare `F` means femto
  and `A` means atto (`100a` is `1e-16`).
- A value whose tail is not just letters is not a number. `1u*2`, `1f+2f` and
  `2r_poly` are treated as expressions or model names and left unchanged, so
  they never compare equal to a different value.
- `MEG` is megohms; `M` on input is milli.

## Negative passives

The tool never emits a negative resistance or capacitance, and never creates
one. Reduction is Gaussian elimination on a positive-conductance network, whose
Schur complement stays positive — a Y-to-Δ or star-to-mesh step computes
`R_ij = g_sum / (g_i * g_j)`, which cannot change sign. Verified across 118,684
resistors in the reduced sky130 library, and by a randomised stress test over
conductances spanning eleven decades.

Negative values **in the input** are rewritten, loudly:

| input | action | why |
|---|---|---|
| negative R | replaced by its magnitude | the sign is the artifact; the magnitude is the series resistance the extractor computed. Shorting instead would merge the two nodes, which can silently join two device terminals. |
| negative C | commented out | these come from over-subtraction when an extractor decomposes coupling, so the physical value is at or near zero. Taking the magnitude would add charge that was never there, and a zero-valued capacitor is just clutter. |

A removed capacitor stays in the file as a comment, so the artifact is still
visible at the line where it occurred and the original value is recoverable:

```
* negative capacitance removed: C31 VPB VGND -0.02123f
```

Every rewrite is also reported on stderr under a `!!! NEGATIVE VALUES
REWRITTEN` banner naming each element and its original value. They are extraction bugs
worth chasing, not something to let pass quietly. Three cells in the sky130 HD
library trip it, all with negative capacitors.

TICER retains nodes attached to non-positive resistances. Explicit shorting
modes apply their documented connectivity rules.

## Validate a reduction

The validation scripts run ngspice on the extracted passive network. They
reduce the full input before removing active devices from the measurement
decks so terminal protection and body retargeting are exercised. They accept
flat RC extractions with direct MOS devices or recognized wrappers. Flatten
hierarchy and select the library corner before measurement.

```bash
# Check settled switched charge with DC conduction subtracted.
validation/charge-conservation.py --binary target/release/rc-reduce \
    --flag=--short-body-to-rail cells/*.pex_rc.spice

# Select the smallest passing TICER candidate over a 100 kHz to 10 GHz band.
validation/port-response.py --binary target/release/rc-reduce \
    --start-hz 1e5 --stop-hz 1e10 --tolerance 0.01 --flag=--approximate \
    --tau-candidates 0,1e-15,1e-14,1e-13 --output-dir reduced/ cells/*.pex_rc.spice

# Score the lumped approximation over the same band.
validation/port-response.py --binary target/release/rc-reduce \
    --start-hz 1e5 --stop-hz 1e10 --flag=--algorithm=lump cell.pex_rc.spice

# Benchmark a passive multiport model on a synthetic coupled RC mesh.
validation/passive-macromodel.py --binary target/release/rc-reduce
```

The port-response tool measures DC and the complex AC admittance matrix,
including off-diagonal coupling and the frequency-dependent response after
subtracting DC conductance. It reports the worst port pair and frequency.
`--device-terminals` can additionally inspect unchanged drain, gate, and
source taps. The passive macromodel is a benchmark of a PRIMA-style
projection and reports model size, response error and ngspice run time.

### Checked-in sky130 example

The extraction contains 946 RC elements. Against the 0.1% relative port
budget with a 1 pS absolute floor:

| Mode | RC elements | Measured comparison |
|---|---:|---|
| TICER with body shorting | 942 | External pins and D/G/S taps pass through 1 GHz |
| Approximate TICER, `τ = 1e-14` | 751 | External pins pass through 10 GHz. The D/G/S comparison fails. |
| Lump | 468 | Worst error 2.6% at 10 GHz (VNB/X); fails the 0.1% port budget. 12 stars, 240 spokes, 228 capacitors. |

These measurements isolate extracted RC. An external-pin comparison alone
can miss changes at transistor taps.

## Output guarantees

- **Comments, blank lines, and library corner sections retain their order.**
  Surviving elements stay in place and synthesized elements are appended.
- **The milli suffix is never written.** `M` means milli in SPICE but reads as
  mega to most engineers and to some simulators, and since the language is
  case-insensitive, `m` cannot disambiguate it. Values from `0.001` to `999.9`
  are written as plain decimals — `0.6`, never `600M`. `M` is still accepted on
  input.
- **The atto suffix is never written** either, since not every simulator
  accepts it. Values below femto use scientific notation, such as `3e-16`.
- **Written numeric passives round-trip** at the precision used by the reducer.

## Diagnostics and exit status

Non-fatal problems go to stderr as `warning:` lines rather than passing
silently — an R or C whose value cannot be read (it becomes a passthrough,
which quietly blocks reduction), or a `.SUBCKT` with no `.ENDS` (recovered, not
discarded).

In a batch, a file that fails is reported and skipped; the remaining files are
still processed. Exit status is `0` on success, `1` if any file failed, `2` for
a command-line error. Output paths are checked against all input files and
colliding destinations are rejected. The reducer atomically replaces regular
files and preserves their permissions.

`--explain` writes JSON Lines with before/after counts, detected rails, retained
nodes and their reasons, merged node groups with their survivor names, merged
devices (`merged_devices`: survivor, members and resulting `m`), and body-tie
outcomes. The `-v` text report also lists each merged node group and each
device merge with its survivor.
Batch records follow input order.

## Performance

A 100k-node, 204k-element netlist reduces in about 2.7 s on a single core —
roughly 40k nodes/s. Subcircuits are reduced in parallel; because they share no
state, output is byte-identical to a single-threaded run whatever `--jobs` is
set to. A library of 40 subcircuits of that same total size drops from 1.5 s to
0.5 s across 24 cores.

Files in a batch are processed in sequence, so peak memory is bounded by the
largest single file rather than the batch. Each in-flight subcircuit holds its
own graph, so memory scales with worker count — lower `--jobs` to trade
throughput back for memory.

A netlist that is one enormous subcircuit does not benefit from threads: TICER
is a τ-ordered greedy elimination in which every step mutates its neighbours,
so the kernel is inherently sequential.

## Development

```
cargo test          # 145 tests
cargo clippy --all-targets
cargo fmt --check
```

Source layout:

| file | role |
|---|---|
| `src/main.rs` | CLI, batch driver, parallel subcircuit scheduling |
| `src/parser.rs` | `.subckt` reading and writing |
| `src/value.rs` | SPICE engineering-notation parse and format |
| `src/graph.rs` | RC network graph |
| `src/ticer.rs` | TICER elimination |
| `src/lump.rs` | LPE island contraction, feedthrough π model, and star wiring |
| `src/star.rs` | Effective resistances and the nonnegative star spoke fit |
| `src/merge.rs` | Merge-rule reduction |
| `src/ports.rs` | Supply/ground detection via resistor shorts |

## License

MIT. See [LICENSE](LICENSE).

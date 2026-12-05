# longhaul

longhaul computes how many repeaters (buffer stages) a long ASIC route needs,
and the resulting delay. It builds an ngspice deck of the route on the IHP
SG13CMOS5L standard cells (buffer chain, distributed RC wire, via and supply
resistance), simulates it, and searches for the smallest stage count N whose
worst stage transition is within a maximum limit. Wire capacitance comes from
Magic extraction. Results are cached, so repeated queries are fast.

## Prerequisites

- [uv](https://docs.astral.sh/uv/)
- A sibling checkout of `open-eda-file-tools` (the project depends on it as an
  editable path dependency, `../open-eda-file-tools`; the shipped config
  expects it at `~/open-eda-file-tools`)
- ngspice 46
- Magic 8.3
- The IHP Open PDK at `~/pdk`
- The OSDI files in `~/SG13CMOS5L-custom-cells/tech/osdi`
- Rust and cargo, unless `[spice.lpe.reduce] algorithm = "none"`
  (see [LPE netlists and RC reduction](#lpe-netlists-and-rc-reduction))

After pulling `~/open-eda-file-tools`, rebuild its compiled extension:

```
uv sync --reinstall-package open-eda-file-tools
```

## Install

```
uv sync
```

## Usage

All commands take `--config`; the shipped config is
`configs/sg13cmos5l_slow.toml`.

```
# Check that the tools, PDK and OSDI files are found
uv run longhaul check --config configs/sg13cmos5l_slow.toml

# Solve for the repeater count of a 3000 um route
uv run longhaul solve --config configs/sg13cmos5l_slow.toml --set length_um=3000

# Override any route input (repeatable), set the limit, get JSON
uv run longhaul solve --config configs/sg13cmos5l_slow.toml \
  --set length_um=5000 --set layer=Metal5 --max-tran-ns 0.4 --json

# Sweep route parameters and plot the results
uv run longhaul sweep --config configs/sg13cmos5l_slow.toml --sweep my-sweep.toml

# Open the GUI
uv run longhaul gui --config configs/sg13cmos5l_slow.toml
```

### GUI

- Cell controls choose the threshold-voltage flavour, cell family and drive
  strength of the repeater.
- Sliders snap to a quantum, with a tick at every quantum and a value label
  under the major ticks (wire width and spacing factors, capacitance
  multiplier, supply-pin resistance and the max transition). The quanta are
  the `step` keys in the config and `solve.max_tran_step_ns`. Arrow keys move
  one quantum and PageUp/PageDown move one label. Each continuous slider has
  an editable max box next to it, which snaps to the grid, to widen or narrow
  its range.
- Via-cut radio buttons choose the number of via cuts.
- The end-load checkbox switches the load on the last stage on or off.

Each change cancels the running solve and starts a new one after a short
debounce, so dragging a slider does not queue up simulations.

The results area has three tabs:

- **Results**: a grouped panel (timing, repeaters, energy, wire, polarity) whose
  every value is formatted through the output registry (below). A value the
  result does not carry is left out, and the polarity group appears only when
  the solve applied, or tried to apply, a polarity fix. A result belonging to
  an older route is marked stale: a line above the greyed values, and greyed
  charts.
- **Stage transitions**: one bar per stage, the worse of its rise and fall
  transitions, against the limit. At a restorer end the last bar is the
  restorer's own output.
- **End-of-line waveform**: both edges against time in ns, with the VDD/2 and
  `[measure] delay_target_swing_pct` levels marked and each delay annotated at
  the input's threshold crossing plus the delay, where its trace crosses the
  swing level.

**Copy results** puts the panel's text rendering and the full result JSON on the
clipboard, in that order.

The **Sweep** tab runs the same sweeps as `longhaul sweep`:

- Pick the x axis and up to three group-by parameters, each with values or a
  range. The fixed-values table holds every parameter the sweep does not vary;
  **Copy from main tab** fills it from the Solve tab (it also fills when the
  tab is first opened).
- **Plan** previews the routes, points, cache hits and time. **Run** starts the
  sweep on a worker thread and **Cancel** stops it, keeping the finished points.
  The status line reads `running: k of M points`, then `done`, `cancelled after
  k of M points` or `error`.
- One plot per ticked output fills in live (redrawn at most every 200 ms), with
  one legend above. Click a plot to open it enlarged in its own window.
- The run is recorded under the cache directory's `sweeps` folder, like the CLI.
- **Save** and **Load** write and read a sweep file; **Export** copies
  `points.csv` and `sweep.toml` and writes a PNG per output and `index.html`.
- The Solve tab pauses while a sweep runs, shows "sweep running", and solves
  any edit made meanwhile once the sweep ends.

### Output registry

`src/longhaul/outputs.py` defines one vocabulary — name, label, unit, group and
a function from a `SolveResult` to a value — that the results panel, the CLI
summary, the JSON and (later) the sweep tool all read. That keeps the three from
disagreeing about what a number means. Every name is a flat top-level key in
`longhaul solve --json`, so a script never parses the summary text. The panel-only
entries (Elmore estimate, wire R/C, worst-transition stage and edge, polarity) are
marked `plottable = False`.

### Polarity

An inverting cell flips the edge once per stage, so an odd stage count arrives
inverted at point B. When the smallest passing N is odd, `[polarity] policy`
chooses a fix:

- `auto` evaluates both fixes and keeps the lower delay;
- `even` uses the smallest passing even count above the odd one;
- `restorer` places a restorer cell at point B (it replaces the end load and
  drives `restore_fanout` copies of itself).

The restorer's own output transition must also meet the max transition; when it
does not, that fix is discarded and a warning naming `[polarity]` is reported (in
the status line, the CLI output and the result's `warnings`). The restorer probe
is an extra probe at the odd N and never drives the N search. When no fix is
available the result stays `met` with `polarity_fix = "none"` and a warning.

### What each deck measures

Besides `delay` (the input threshold crossing to the last node's delay-target
level), each deck measures the transition `tr_k` at every stage end and the
per-stage delay `d_k`: `d_1` runs from the input to stage end 1, and `d_k` from
stage end k-1 to stage end k, each end read at the `delay_target_swing_pct`
level for its own arrival edge. They are not derated, and `sum(d_k) = delay`
up to ngspice's six printed digits. A restorer end adds `tr` and `d` for its
output. Every standard-cell output node also gets a `.nodeset` at its settled pre-edge
level (0 V for a node that will rise, VDD for one that will fall) to help the
operating point converge. It guides the solve without biasing its solution, and
the transient runs without `uic`. `result.json` and `probes.jsonl` carry the
per-stage delays as `stage_delay_rise_s` and `stage_delay_fall_s`.

### Energy

Each deck carries two ideal supplies with 0 V sense sources: a **route** rail
for the drive cell and repeaters (and the restorer), and a **load** rail for the
end-load cell (or the restorer's fanout). Route energy integrates the route rail
only, so the load cell's own supply is never counted:

```
E = VDD * q_route - VDD * (i_init_this + i_init_other) / 2 * (t_settle - t_edge)
```

`q_route` is the charge the route rail delivers from the input edge to
`t_settle` (99% of the swing); `i_init` is the mean route-rail current over the
quiet interval before the edge (the deck's DC operating point), and the leakage
term subtracts the mean of this deck's initial current and the other edge's,
because that deck starts in this deck's final state. `ideal_ratio` compares the
cycle energy to `c_sw * VDD^2`, where `c_sw` counts every input a route cell
drives. On this hardware a 1–10 mm route measures about 1.03–1.2× ideal and a
very short one 3–4×, because the driver cell's own switching charge dominates when the
wire is negligible; see the ledger ruling R7.

### End-of-line waveform

Each deck writes the full end-of-line waveform (`wrdata` with the input and the
delay-target node), and `probe` keeps the first and last sample of at most 2000
rows, writing `<edge>_wave.dat` and deleting the full file. A published probe
directory holds `rise.sp`, `fall.sp`, the logs, the decimated `rise_wave.dat` and
`fall_wave.dat`, and `result.json`; it never holds a `_wave_full.dat`. A missing
or unparsable waveform leaves the decimated file absent; it does not fail the
probe, and the GUI's waveform tab says "no waveform recorded".

### LPE netlists and RC reduction

Every cell has one netlist source: longhaul extracts one netlist per cell at
runtime with Magic from `[spice.lpe] gds` (using `[rc] magicrc`), reorders the
`.subckt` ports to the schematic order, and caches it under `lpe/`. The PDK ships
no LPE netlists. `[spice] netlists` only supplies the catalog's cells and their
port order; decks never include it. The old `[spice] netlist_source` key was
removed in 0.4.0 and is refused.

The reduction is the only netlist setting. `[spice.lpe.reduce] algorithm` reduces
each extracted netlist with the vendored reducer before the deck includes it.
`lump` is the shipped default and the most reduced:

- `none` uses the extracted netlist untouched and never needs the binary;
- `ticer` (`tau`, `max_fill`) and `merge` (`r_threshold`) are the classical
  reductions. On a standard cell neither changes the netlist at the shipped
  settings: every node of a cell extraction is a port or a device terminal,
  which TICER keeps, and merge is off at `r_threshold = 0`;
- `lump` (the shipped default) shorts every resistor and keeps one lumped
  capacitor per net pair, coupling kept as coupling. It ignores `tau`,
  `max_fill` and `r_threshold`. On `sg13cmos5l_buf_4` it takes 44 R and 23 C to
  0 R and 10 C.

The netlist sensitivity study
(`docs/superpowers/reports/2026-12-05-netlist-sensitivity.md`) found `lump`
within about 1.5% of the unreduced extraction on worst delay, with the same
stage count.

The reducer is a git subtree pinned in `vendor/PINNED.md`. Build it once (it is
git-ignored) before using any algorithm but `none`:

```
cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml
```

A missing or non-executable binary raises a `ConfigError` naming
`spice.lpe.reduce.binary` and the build command; a failed reduction carries the
reducer's stderr. Reduced netlists are cached under `lpe_reduced/`, keyed on the
source content, the settings and the sha256 of the binary.

### Transient step

`[solve] tran_step` is either `"auto"` or a fixed step in ps. `"auto"` sizes the
step from the fastest stage's estimated transition as
`clamp(estimate / 20, 1 ps, 10 ps)`, so a short, fast route gets 1–3 ps and a long
one keeps the 10 ps cap. `[solve] tran_step_scale` multiplies the result after
the clamp; only the convergence tests change it.

## Sweeps

`longhaul sweep` solves a grid of routes and draws one plot per output.

```
uv run longhaul sweep --config configs/sg13cmos5l_slow.toml --sweep my-sweep.toml \
  [--max-points N] [--out DIR] [--html] [--strict]
```

### Sweep file

```toml
[sweep]
name = "drive-vs-length"   # names the run directory
max_points = 200           # route budget; --max-points overrides it
x = { param = "length_um", from = 1000.0, to = 20000.0 }
group_by = [               # one curve per combination
  { param = "drive", values = [1, 4, 16] },
  { param = "layer", values = ["Metal3", "TopMetal1"] },
]
plane = "one_below"        # ground plane rule, used when layer varies
over = "top"               # over-layer rule, used when layer varies
outputs = "all"            # or a list of output names, e.g. ["delay_worst_s", "n_stages"]

[sweep.fixed]              # anything omitted takes the config default
family = "buf"
max_tran_ns = 0.5
```

Any `RouteInputs` field, and `max_tran_ns`, can be the x axis or a group-by
parameter, but not both. Output names are the field names of `longhaul solve
--json`, so the CSV columns, the sweep file and the plots share one vocabulary.

When `layer` varies, `ground_plane` and `over_layer` cannot be swept as well:
they follow the layer through `plane` and `over`. `plane` is `one_below` (the
highest layer below), `fox`, or a layer name that applies where it is valid.
`over` is `top`, `none`, `one_above`, or a layer name. A `(vth, family, drive)`
combination missing from the catalog is skipped and listed under `skipped:`.

### Budget

`max_points` limits the number of distinct routes solved; max-tran values cost
nothing, because probes are cached per route and stage count. The curve count
is the product of the group-by value counts (a numeric group-by range takes
`count` values, default 5). If it exceeds the budget the plan is refused, and
the message names the two fixes: raise the budget or group by fewer values. A
numeric x axis gets `min(grid size, max_points // curves)` values spread evenly
over its range, endpoints included, snapped to the slider grid. A categorical x
axis is never thinned. Before running, the command prints the plan with the
number of cached points and an estimated time.

### Exit codes

- 0: every point finished as `met` or `cannot_meet`
- 1: at least one point failed
- 2: a sweep file, config or plan error, an `--out` directory that already
  holds a `points.csv`, or `--strict` refusing a changed replay
- 130: Ctrl-C; the run is cancelled and the partial results are written

### The run directory

Without `--out` the run goes to `<cache>/sweeps/<timestamp>-<name>/`. The
directory name is the run's `sweep_id`, which every solve record carries.

- `sweep.toml`: the sweep as run, with a `[provenance]` table (config path,
  version, setting digests, x values, curves, skipped points)
- `points.csv`: one row per point, written as each point finishes
- `<output>.png`: one plot per output
- `index.html`: all plots on one interactive page (`--html`)

### Replays

A `sweep.toml` from a run directory is itself a sweep file. On a replay the
recorded setting digests are compared with the current ones; a difference
prints `warning: settings changed since this sweep was recorded: ...`, and
`--strict` turns that warning into exit 2. A plot draws at most 32 curves.

## Cache

Simulation results live in `$XDG_CACHE_HOME/longhaul/`, or
`~/.cache/longhaul/` when that is unset, empty or relative. It holds:

- `probes.jsonl`: one line per newly simulated probe (route, settings, N,
  delays, transitions, energy)
- `solves.jsonl`: one line per solve that returns, including cancelled and
  failed ones (route, limit, status, settings, and the key of every probe used
  and whether it came from cache). A route rejected as invalid, or a solve that
  **raises** before returning (for example a Magic timeout during the warm-up),
  is not recorded.
- `probes/<key>/`: the run directory of each probe, with `probes/failed/` for
  rejected runs and unreadable entries
- `magic/<key>.json`: extracted wire capacitances
- `lpe/<key>.spice`: LPE cell netlists extracted by Magic, one per cell
- `lpe_reduced/<key>.spice`: the same netlists after RC reduction

The settings recorded with each probe and solve are the config-only inputs,
one digest of the input files, the tool identities and the config path.

A probe's cache key hashes:

- the route and N, and the end structure (open, end load or restorer), because
  each writes a different deck;
- the rise and fall decks as generated, with the stop time left out, which
  covers the config-only settings, the extracted wire capacitance, the sense
  sources, the measurements, the waveform line and the auto transient step;
- **the content of every netlist the deck includes**, so an LPE or reduced
  netlist that changes invalidates the probe that used it;
- the content of the Liberty, LEF, netlist, OSDI and Magic tech files, and of
  the model libraries with everything they include;
- the ngspice build with its spinit and `~/.spiceinit`, the Magic build, and
  the longhaul version.

The max-transition limit is never part of it, so changing the limit reuses
earlier probes.

## Tests

```
uv run pytest -m "not slow"   # fast; needs no ngspice or Magic
uv run pytest                 # includes slow tests (ngspice, Magic, the PDK)
```

The slow convergence tests check that results do not change by more than 0.5%
when the pi-segment length or the transient time step is refined, at a long
point (`buf_4`, 3000 um) and a short one (`inv_4`, 50 um). `tests/test_energy.py`
checks the energy sanity bounds on real ngspice: positive energies that add up,
the ideal ratio on a short and a long route, the leakage magnitude, and that
`t_settle` is after each delay.

## Known limitations

- `[experimental] pull_ohms` is an experiment hook that adds a pull resistor
  from each stage's ground to true ground. It is off (0) by default and is not
  validated.
- The first transient stop time is an estimate: the wire's RC plus the
  driver's Liberty resistance charging each stage. When a measurement is
  missing, the probe doubles the stop time, up to 64 times the estimate; the
  retry carries the correctness, and a probe is accepted only when all delays
  and transitions are finite and the transitions positive.
- Wire capacitance comes from Magic extraction of a three-wire test structure,
  so it models a wire with neighbours on both sides, not an isolated one.
- Every solve needs a built reducer binary (`[spice.lpe.reduce] algorithm`
  other than `none`). A fresh clone has no `target/`; build the subtree once, as
  shown above, before it will solve.

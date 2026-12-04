# Long-haul route delay tool: design

Date: 2026-12-04. Status: draft for approval.
Config this design is written against: `configs/sg13cmos5l_slow.toml`.

## 1. Intent

A tool that computes the delay of a long, repeated digital route on an ASIC
by simulating it with real standard cells. The user sets the route up with
sliders and other controls. Every change writes SPICE decks, runs ngspice,
and finds how many repeater stages the route needs to meet a
maximum-transition limit. The tool then reports the delay from the route's
input to its far end.

Why: the user's end goal is a response surface model (RSM) of route delay,
fitted to thousands of SPICE runs. The GUI is the interactive front end to
the same simulation engine the RSM sweeps will drive, for exploring how cell
choice, routing layer, wire geometry and parasitics trade off. The user has
not said more about the decisions the numbers feed.

User: one ASIC engineer, on a Linux (CachyOS) workstation with ngspice and
the IHP open PDK installed.

## 2. Goals

- Delay and stage count for a route from controls the user can move, using
  transistor-level standard cells, the PDK's own interconnect data and
  ngspice.
- Everything about a technology lives in one TOML config. Liberty, LEF,
  SPICE models and RC data are found from it, and it sets the defaults and
  ranges of the controls.
- A simulation engine separate from the GUI, callable from a batch command
  as well, so RSM sweeps run exactly the same model as the GUI.
- Every input that affects the result is an explicit, named parameter, so
  RSM sweeps can see it.

## 3. Non-goals (for this version)

- Fitting the RSM or designing its sweeps. That comes later and will build
  on the batch command and the results store.
- Sign-off accuracy against extracted layouts. This is a planning model.
- Crosstalk and noise analysis. Neighbor capacitance only loads the wire.
- More than one PVT corner per config. One config is one corner.
- Mixed repeater cells or uneven repeater spacing within a route.

## 4. Anti-goals: failures even if it technically works

- A delay that depends on modeling resolution (pi segment size or time
  step) rather than on the route. The RSM would learn the artifact.
- Silently mixing Liberty files from different corners, voltages or
  temperatures.
- A GUI that freezes, or shows stale numbers as current, while ngspice runs.
- Results that cannot be traced back to the exact inputs and files that
  produced them.

## 5. Constraints

- Python 3.14 or newer with `uv`. Liberty and cell LEF access goes through
  `open-eda-file-tools` (`liberty_tools`, `lef_tools`), which needs 3.14.
  The user maintains that library: request enhancements there rather than
  working around it (see section 9).
- ngspice 46, run in batch mode.
- IHP SG13CMOS5L from `~/pdk/IHP-Open-PDK`. Its PSP103 compact models must
  be loaded as compiled OSDI; the compiled files come from
  `~/SG13CMOS5L-custom-cells/tech/osdi`. The PDK checkout is never
  modified.
- Code is indented with spaces only, never tabs: 4 spaces in Python, 2 in
  YAML and Markdown.

## 6. Approaches considered

**GUI toolkit.**

- NiceGUI in the browser, as in the user's `parity-plot`: Plotly charts and
  remote access over SSH, at the cost of a local web server and a websocket
  between the controls and the engine.
- PyQt6 desktop, as in the user's `grid-analysis-viewer`: native widgets
  and a worker thread for solves, at the cost of being tied to a desktop
  display and having plainer plots.
- Dropped: Tkinter (weak widgets and plots) and Streamlit (it reruns the
  whole script on every change, a poor fit for multi-second, cancellable
  solves).

Picked: **PyQt6, with matplotlib embedded for plots.** The user delegated
the choice and asked for the toolkit the builder is most efficient in. Both
are large, stable APIs with few surprises between versions.

**Where wire R and C come from.**

- Magic's extraction rules in the PDK
  (`libs.tech/magic/ihp-sg13cmos5l-extract.tech`). These are the PDK's own
  numbers, already used for layout extraction in `~/SG13CMOS5L-custom-cells`.
  They give area and fringe capacitance from every layer to every layer
  below it (substrate included), sidewall coupling as a function of spacing,
  sheet and via resistance, and five RC corners. Fringe shielding is
  approximate.
- A 2D field solver over the ITF stack (`libs.tech/parasitics/itf`): the
  most accurate, but no solver is installed, so it would have to be written
  and validated first.
- The PDK's OpenRCX rules: unusable. The file declares 7 layers for a
  5-metal process, its coupling is zero beyond minimum spacing, and spacing
  stops at 2.52 um.

Picked: **Magic's rules**, by the builder (the user did not object).

**How ngspice is run.**

- One `ngspice -b` subprocess per deck, from a worker pool: simple, runs in
  parallel, and a crash cannot take down the app.
- ngspice as a shared library: saves process start-up, but allows one
  circuit per process and a crash takes the host down.

Picked: **subprocesses**. Start-up overhead can be revisited for RSM sweeps.

## 7. Design

### 7.1 Components

```
config (TOML) ──► Tech ─────────────────────────┐
                  catalog, layer stack, RC data │
                                                ▼
GUI (PyQt6) ──► RouteInputs ──► solve() ──► simulate(N) ──► decks ──► ngspice pool
batch CLI   ──►                    │                                    │
                                   ◄────────── measurements ◄───────────┘
                                   └──► SolveResult ──► results store
```

- **Tech**: built once from the config. It holds the cell catalog, the
  routing-layer stack, per-layer and per-via RC data at the configured RC
  corner and temperature, and the PVT.
- **RouteInputs**: one complete set of control values (section 7.8).
- **simulate(N)**: builds and runs the decks for one stage count and
  returns the measurements.
- **solve()**: finds the stage count (section 7.7).
- **Results store**: every probe's inputs and results, saved together
  (section 7.9).

### 7.2 Configuration

The config file is the reference: `configs/sg13cmos5l_slow.toml`. Every key
is commented there. In summary:

| Section | Holds |
|---|---|
| `[liberty]` | search paths; `[[liberty.sources]]` path regexes, each tagged with a Vth; `pvt_regex` reading corner, voltage and temperature from the library name; corner name map (`typ`/`fast`/`slow` to TT/FF/SS) |
| `[cells]` | name regex that sets which cells are selectable; optional named groups `family`, `drive`, `vth` |
| `[path]` | default route length; longest pi segment (50 um during development, 5 um later) |
| `[wire]` | default routing layer, ground plane and over layer; via-cut choices; width and spacing factors; capacitance multiplier |
| `[experimental]` | `pull_ohms` (0, i.e. off) |
| `[rc]` | Magic tech file and RC corner (`hrhc`); LEF-to-Magic layer and via name maps; metal TC1 and its reference temperature |
| `[supply]` | supply-pin resistance |
| `[solve]` | max-transition default; `max_stages`; transient step |
| `[measure]` | how much of its swing the target completes when delay is measured |
| `[end_load]` | final loading buffer: on or off by default, family and drive |
| `[lef]` | tech LEF, then cell LEFs |
| `[spice]` | cell netlists, OSDI files, model libraries with a `{corner}` section template |

Continuous controls carry `default`, `min` and `max`. Paths expand `~` and
`$VARS`.

**Startup validation.** Each failure stops the tool with a message naming
the file and the value involved.

- At least one Liberty file matches.
- `pvt_regex` matches every library name, and the voltage and temperature
  in the name equal `nom_voltage` and `nom_temperature`.
- Every library agrees on corner, voltage and temperature. Vth may differ.
- The cell regex matches at least one usable cell.
- Every usable cell has a LEF macro and a `.subckt` in the netlists.
- Every layer named in the config exists in the LEF, and in the Magic maps.

The checks were prototyped in
`/tmp/claude-1000/s/249140189354/scratchpad/check/check_config.py`. With
this config it finds exactly one library (SS, 1.08 V, 125 C) and 10 cells,
`buf` and `inv` at drives 1, 2, 4, 8 and 16. It rejects a regex that also
matches the 1.35 V slow library.

### 7.3 Cell catalog

For each matched library, a cell enters the catalog when:

- its name matches `[cells] regex`;
- it has exactly one input and one output pin, and the output is not
  three-state;
- the output's `function` is the input or its negation (`A`, `!A`, `!(A)`);
  this decides whether the cell inverts;
- the LEF macro has exactly one power and one ground pin (`USE POWER`,
  `USE GROUND`), since the IHP Liberty has no `pg_pin` groups;
- the netlists have its `.subckt`. Ports are mapped by name, never by
  position.

A cell that matches the regex but fails one of the first three rules is
dropped with a warning. Failing either of the last two is a startup error.

Attributes:

- `family` comes from the regex group, otherwise from `cell_footprint`;
- `drive` comes from the regex group, otherwise from the trailing number
  of the name;
- `vth` comes from the regex group, otherwise from the source's tag.

The catalog is keyed by `(vth, family, drive)`; a duplicate key is an
error. Each entry also records the pin layers (from the LEF port rects:
Metal1 for every SG13CMOS5L buffer and inverter), the cell width and
height, the input-to-output delay tables, and the input pin capacitance.

### 7.4 Wire and via electrical model

Each stage is one wire run of length `L_stage = length / N`.

- **Width** is `W = width_factor x minimum width`, the LEF `WIDTH` of the
  routing layer.
- **Spacing** to each neighbor is `S = spacing_factor x minimum spacing`.
  The minimum spacing is looked up in the layer's LEF `SPACINGTABLE` at
  width `W` with a long parallel run (the last `PARALLELRUNLENGTH` column);
  a plain `SPACING` is used when the layer has no table. On Metal4 that is
  0.21 um at minimum width, 0.24 um from 0.39 um wide and 0.60 um from
  10 um wide.
- **Neighbors** are two same-layer wires, one on each side, with the same
  width as the route. They are always present.
- **Layers in between** the route and P, and the route and O, are empty.
  P and O are solid sheets.

**Resistance.** The pi-segment resistance is

`R_seg = Rsq(layer, rc_corner) x (1 + TC1(layer) x (T - T0)) x L_seg / W`

- `Rsq` is Magic's `resist` value (mOhm/sq) in the variant block for the
  RC corner.
- `T` is the libraries' temperature, and `T0 = tc_reference_c` (26.85 C).
- At 125 C, Metal4 resistance is 1.344 times its room-temperature value.

**Capacitance per um**, all to ground and all multiplied by
`cap_multiplier`:

- *Down to the ground plane P*: Magic `defaultoverlap <layer> <P>` x `W`,
  plus fringe from both edges (`defaultsideoverlap <layer> <P>`). For FOX,
  use `defaultareacap` and `defaultperimeter` (the substrate).
- *Up to the over layer O* (unless it is "none"): `defaultoverlap <O>
  <layer>` x `W`, plus fringe from both edges (`defaultsideoverlap <layer>
  <O>`).
- *Coupling to the two neighbors*: Magic `defaultsidewall <layer>`, which
  gives coupling falling with spacing as `cap / (S + offset)`, once per
  side.
- *Fringe shielding*: the neighbors shield part of the fringe to P and O.
  Reproduce Magic 8.3's own treatment, including its `sidehalo` of 8 um.

**How the capacitance is computed (revised during planning).** The engine
does not reimplement these rules. It runs Magic's own extraction at runtime,
once per combination of layer, P, O, `W`, `S` and RC corner, and caches the
capacitance per um. The planning-time check below showed that coupling
follows `cap / (S + offset)` exactly, but fringe shielding does not reduce
to the documented rules. Magic's result for the fringe to the plane fits
`(2/pi) x atan(S / 0.676)` capped at the 8 um halo, with a constant whose
origin is unknown, and a stray capacitance to substrate appears beyond the
halo.

- **Test structure.** Three parallel wires on the routing layer: the route
  in the center and a neighbor on each side at spacing `S`, all of width
  `W`. P and O are solid sheets extending 20 um beyond the outer wires.
  FOX means no sheet below.
- **Per um.** Extract at lengths of 100 um and 200 um; the difference over
  100 um cancels the end effects.
- **Corner.** Extraction style `ngspice(<rc_corner>)`.
- **Speed.** About 65 ms per extraction with Magic 8.3.710.
- **Pinned values** (Metal4, `W` = 0.2, `S` = 0.21, `hrhc`, Metal3 below):
  coupling 253.9 aF/um per side, down 35.7 aF/um. At `S` = 2.1: coupling
  31.84 aF/um per side, down 102.2 aF/um.

**Pi segments.** A stage's wire is split into
`ceil(L_stage / max_pi_segment_um)` equal pieces. Each piece is a pi:
`C_seg/2`, then `R_seg`, then `C_seg/2`.

**Via stacks.**

- The driver's output goes up from its pin layer to the routing layer, and
  the wire comes back down to each receiving input pin.
- A stack is one lumped resistor: the sum over its via levels of
  `R_cut(level, rc_corner) / cuts`. `R_cut` is Magic's `contact <via>`
  value (in mOhm), found through `[rc.magic_vias]`.
- Vias have no capacitance and no temperature scaling; the spec gives no via
  TC.
- `cuts` is the selected radio value, raised when needed to the LEF
  `MINIMUMCUT` for width `W` on the routing layer. Metal1 to Metal4 need 2
  cuts from 1.4 um wide. The GUI disables any lower choice.
- When the routing layer is the pin layer, there are no vias.

Per-cut values: Via1, Via2 and Via3 are 9, 20 and 5 ohm (typical, high-R,
low-R); TopVia1 is 2.2, 4 and 1 ohm. One-cut stacks to Metal4 at `hrhc`
add 60 ohm going up and 60 ohm coming down per stage.

**Experimental pull resistance.** When `pull_ohms > 0`, every capacitor in
a stage connects to that stage's own node `G_k` instead of ground, and
`G_k` goes to ground through `pull_ohms`. It is 0 and not in the GUI. It
exists for a later experiment on whether it changes delay.

### 7.5 Circuit

```
            VDD_ideal                          VDD_ideal
              │ Rs                                │ Rs
 ramp ──► [drive cell] ─ vias up ─●─R─●─R─ … ─●─ vias down ─► [repeater 2] ─► … ─► [end load buf_4]
              │ Rs                │   │       │                    (stage 2 …)          (B)
              ⏚                   C   C       C
                                  ⏚   ⏚       ⏚      C = (C_down + C_up + C_couple) x cap_multiplier
```

- **N stages.** Stage k is a cell plus its wire run, which ends at the next
  cell's input pin. The drive cell at A is stage 1's cell. Repeaters 2 to N
  are the same catalog cell. Polarity does not matter: an odd number of
  inverters is allowed.
- **Last stage.** It ends at the end-load cell's input, after the
  down-vias. When the end load is off, it ends at the open wire end on the
  routing layer.
- **End-load cell.** Found by family and drive (`buf`, 4) at the selected
  Vth; when that Vth has no such cell, it is a startup error. Its output is
  left open. It gets supply resistors too.
- **Supplies.** Every cell, the end load included, has its own power and
  ground resistors of `supply.pin_ohms`, from the ideal VDD source and to
  ground. When the value is 0, connect directly rather than through a
  0-ohm resistor. There is no decoupling capacitance.
- **Input.** An ideal piecewise-linear source drives the drive cell's
  input.
- **Deck header.** `pre_osdi` for each OSDI file inside a `.control` block,
  so no `.spiceinit` is needed. Then `.option TEMP=<T>`, each model `.lib`
  with `{corner}` filled in lower case (`mos_ss`), `.include` of the
  netlists, and VDD at the libraries' voltage.

### 7.6 Stimulus and measurements

Every probe, `simulate(N)`, launches two separate ngspice runs in parallel,
one deck with a rising input and one with a falling input. A probe counts
only when both finish and pass the measurement check below.

**Input ramp.**

- The slew is the smallest value on the `input_net_transition` axis of the
  selected cell's delay table for that edge: the table of the output edge
  that the input edge produces (`cell_rise` or `cell_fall`). Find the axis
  by role (`table.axis_roles()`), never by position.
- The 0 to 100% ramp time is
  `slew x slew_derate_from_library / ((upper_pct - lower_pct) / 100)`,
  using that edge's Liberty slew thresholds.
- For SG13CMOS5L that is 0.0186 ns x 1 / 0.6, which is 31 ps.
- The ramp starts after a short quiet period, so the circuit settles from
  its operating point first.

**Edge direction.** At any node it follows from the number of inverting
cells before that node.

**Transition time** at the end of every stage, which is the receiving pin
or the open end:

- Measure the time between the Liberty lower and upper slew thresholds for
  the edge arriving there, then divide by `slew_derate_from_library`. That
  puts it in Liberty table units, the units of the max-transition slider.
- Every stage end is measured in both decks.

**Delay**, from A to the target:

- The start is the input ramp crossing 50% of VDD.
- The end is the first crossing at the target (the end-load input pin, or
  the open end) at `delay_target_swing_pct` of its swing in the direction
  it arrives: X% of VDD on a rising edge, (100 - X)% on a falling edge.
  X = 50 by default.
- Reported separately for a rising input and a falling input.

**Measurement check.** ngspice exits with status 0 even when a `meas` finds
no crossing; it only logs the failure. This was seen in both the
reviewer's checks and the builder's. So a probe is accepted only when all
of these are present and finite:

- the rise delay and the fall delay;
- all 2N stage-end transition times, N per deck.

The exit status is never taken as success.

**Run time.**

- `.tran <tstep> <tstop> 0 <tmax>`, with `tstep` and `tmax` both set
  explicitly to `tran_step_ps` (10 ps). The internal step cap then stays
  fixed when the stop time changes.
- The stop time must cover the slowest edge. Estimate it. When the
  measurement check fails, rerun that deck with the stop time doubled, a
  bounded number of times.
- A probe that still fails the check is a failed simulation. It is reported
  with its logs, never as a number, and never cached as usable.

### 7.7 Stage-count solve

The route passes at N when every stage-end transition time, in both decks,
is at or below the max-transition value. The solver returns the
**smallest** passing N.

**Worst transition is not monotonic in N**, so the search cannot skip
counts. Measured at SS with `inv_4` on a 10 um route, end load off, the
worst slew at N = 1 to 6 was 8.2, 18.0, 28.3, 25.3, 28.8 and 25.6 ps.
Reasons:

- stage 1 alone is driven by the ideal ramp;
- an open end loads less than a cell input;
- inverters alternate rising and falling edges, which differ.

Long routes fall steeply with N, but reversals appear near the floor and
can straddle the limit.

**Search: an upward scan in parallel batches.** This is the user's "start
with 1 stage and work your way up", made parallel.

1. With B = max(1, workers ÷ 2) (each probe runs two decks), probe N = 1
   to B at once, then B+1 to 2B, and so on.
2. A batch is complete only when every probe in it has finished.
3. Stop at the first batch that contains a pass. The answer is the
   smallest passing N in it; every smaller N has already failed.
4. "Cannot meet" is returned only after every N up to `max_stages` has
   failed, together with the best (lowest) worst-transition value found
   and its N.

**Costs.**

- A limit below the floor (roughly the cell's own output edge) scans
  everything up to `max_stages`. That is why `max_stages` defaults to 64
  for interactive use. RSM sweeps can raise it.
- Probe results do not depend on the limit (section 7.9). So moving the
  max-transition slider re-evaluates cached probes and simulates only
  counts not yet seen.

### 7.8 Engine interface

```python
@dataclass(frozen=True)
class RouteInputs:         # everything that changes a simulation
    vth: str
    family: str            # "buf" | "inv" here
    drive: int
    length_um: float
    layer: str             # routing layer (LEF name)
    ground_plane: str      # a layer below `layer`, or "FOX"
    over_layer: str        # a layer above `layer`, or "none"
    width_factor: float
    spacing_factor: float
    cap_multiplier: float
    via_cuts: int
    supply_pin_ohms: float
    end_load: bool

def load_tech(config_path) -> Tech: ...
def simulate(tech, route, n_stages, cancel=None) -> ProbeResult: ...
def solve(tech, route, max_tran_ns, cancel=None, progress=None) -> SolveResult: ...
```

The max-transition limit is not part of `RouteInputs`. It changes which N
is chosen, not what a simulation produces, so cached probes serve any
limit.

The settings that change a simulation but come only from the config
(`pull_ohms`, `delay_target_swing_pct`, `max_pi_segment_um`,
`tran_step_ps`, the RC corner) are part of `Tech` and of every probe's
cache key. `max_stages` only bounds the search.

`ProbeResult` holds raw measurements only, with no pass or fail:

- the stage count and stage length;
- rise and fall delay;
- every stage-end transition time for both decks;
- the deck and log paths, the run time, and the cache key.

`SolveResult` holds:

- the route, the limit, and the chosen N with its probe's results;
- status: met, cannot meet (with the best value found), failed or
  cancelled;
- the cache keys of every probe it used, whether each was simulated or
  served from cache, the ngspice run count and the wall time;
- the cell count and total cell area (from LEF macro size), both useful as
  RSM outputs.

`cancel` is checked between batches, and kills running ngspice processes.

### 7.9 Runs, caching and the results store

- **Run directories.** Each probe gets a directory under
  `$XDG_CACHE_HOME/longhaul/probes/` (default `~/.cache/longhaul/`), named
  by its cache key. It holds the two decks, their ngspice logs and
  `result.json` with the raw measurements.
- **Probe cache key.** A hash of:
  - `RouteInputs` and N. The max-transition limit is not included.
  - The simulation-affecting config-only settings.
  - The content hashes of every file the simulation reads: Liberty, LEF,
    netlists, the Magic tech file, the OSDI files, and the model libraries
    together with every file they pull in through `.include` and `.lib`,
    followed recursively with relative paths resolved. The `mos_ss` section
    alone pulls in `sg13g2_moslv_mod.lib`, which pulls in
    `sg13g2_moslv_parm.lib`.
  - The ngspice build: its `--version` text and a hash of the real binary.
    The `ngspice` on the PATH is a wrapper script and must be resolved to
    the binary behind it.
  - The tool version.
- **Atomic publish.** A probe is written into a temporary directory on the
  same filesystem and renamed into place only after it passes the
  measurement check. If the target already exists (the GUI and a batch run
  computed the same probe), keep the existing one and discard the new one:
  the same key means the same content. Failed probes are kept under
  `failed/` with their logs, for diagnosis, and are never served as cache
  hits.
- **Results store.** Two append-only files sit beside the run directories,
  and each append takes a file lock:
  - `probes.jsonl`: one record per newly simulated probe (route, settings,
    raw measurements, cache key).
  - `solves.jsonl`: one record per solve request, even when every probe
    came from cache. It holds the full `SolveResult`: route, limit, chosen
    N, delays, status, and the cache keys of the probes it used.

  The RSM training reads `solves.jsonl` and follows the keys into
  `probes.jsonl` when it needs per-stage detail.
- **Process pool.** ngspice runs as subprocesses from a thread pool sized
  to the CPU count.

### 7.10 GUI

One window. Controls sit on the left, results on the right or below. The
title shows the PDK and corner from the libraries.

```
┌ Long-haul delay · SG13CMOS5L · SS 1.08 V 125 C ──────────────────────────────┐
│ Cell      Vth [std ▾]   Family (•) buf ( ) inv   Drive ●──○──○──○──○  x4      │
│ Length    [ 5000 ] um                                                         │
│ Max tran  ─────●────────────  0.500 ns            max [ 2.5074 ]              │
│ Layer     ○──○──○──●──○  Metal4   Plane [Metal3 ▾]   Over [TopMetal1 ▾]       │
│ Width     ●───────────────  1.0 x min             max [ 10.0 ]                │
│ Spacing   ●───────────────  1.0 x min             max [ 10.0 ]                │
│ Cap mult  ──●─────────────  1.10                  max [ 2.0 ]                 │
│ Supply R  ────●───────────  50 ohm                max [ 200 ]                 │
│ Via cuts  (•) 1  ( ) 2          [x] End load (buf_4)                          │
├───────────────────────────────────────────────────────────────────────────────┤
│ 7 stages · 714 um each · delay rise 1.234 ns / fall 1.301 ns                  │
│ worst transition 0.487 ns (stage 1, fall) · 7 cells, 27 um^2                  │
│ [bar chart: worst transition per stage, with the max-transition line]         │
│ solving N=8 … (9 ngspice runs, 4.2 s)                                         │
└───────────────────────────────────────────────────────────────────────────────┘
```

**Controls**

- *Discrete sliders.* Drive steps through the drives that exist for the
  chosen Vth and family; on a family or Vth change it snaps to the nearest
  existing drive. Layer steps through the LEF routing layers, Metal1 to
  TopMetal1.
- *Plane* offers the layers below the routing layer plus FOX. When the
  routing layer moves below the current plane, the plane drops to the
  nearest layer below.
- *Over* offers the layers above the routing layer plus "none"; the config
  value "top" means the topmost. It becomes "none" when the routing layer is
  the top layer.
- *Continuous sliders* (max tran, width, spacing, cap multiplier, supply R)
  each show their value and a **max entry box** beside them. Editing the box
  changes the slider's range, and the value is clamped into it. Defaults,
  minimums and starting maximums come from the config.
- *Max transition* runs from the selected cell's smallest to its largest
  input-slew table index (18.6 ps to 2.5074 ns for every SG13CMOS5L cell).
- *Via cuts* are radio buttons from `[wire.via_cuts] choices`; values below
  the LEF `MINIMUMCUT` for the current width are disabled.
- *Length* is an entry box in um.

**Solving**

- Any change waits a short quiet period, then cancels the running solve and
  starts a new one on a worker thread.
- While it runs, the previous results stay visible but are marked stale.
  The status line shows the current probe.
- A finished solve replaces them.
- Errors from ngspice show in the status line with a link to the log.

**Startup failures** (section 7.2) show in a dialog, are printed, and the
tool exits non-zero.

### 7.11 Command line

- `longhaul gui --config X.toml`
- `longhaul check --config X.toml`: runs startup validation and prints the
  PVT, the catalog and the layer stack. This is the prototype check script,
  made permanent.
- `longhaul solve --config X.toml [--set key=value ...] [--json]`: one
  solve with config defaults, overridden by `--set`.

A sweep command for the RSM comes later. It will call `solve()` in a loop
and lean on the results store.

### 7.12 Testing

**Unit tests, no ngspice:**

- Config validation: PVT mismatch rejected, missing `.subckt` and missing
  LEF macro rejected, tristate and multi-input cells dropped with a
  warning.
- Magic tech parsing: Metal3 `resist` resolves to 88, 103 and 73 mOhm/sq at
  typical, `hrhc` and `lrhc`; `via1` to 9 and 20 ohm.
- Slew-to-ramp conversion.
- Deck building: segment count is the ceiling, segment sums equal the
  stage totals, via-stack sums are right, `MINIMUMCUT` is enforced, ports
  map by name, the `{corner}` section resolves.
- The solver against a fake simulator:
  - a non-monotonic worst-slew curve (like the measured one in section
    7.7) returns the smallest passing N;
  - batch boundaries;
  - cannot-meet only after every N up to `max_stages`;
  - cancellation;
  - reuse of cached probes when the limit changes.
- Measurement check: ngspice output with a missing `meas` value, or a
  non-finite one, rejects the probe even when the exit status is 0.
- Cache: the key changes when a file pulled in through `.include` changes,
  and does not change when the limit changes. A concurrent publish of the
  same key leaves one complete directory.

**Integration tests, marked slow, needing ngspice and the PDK:**

- 1-stage and multi-stage solves return delays, and both runs of each probe
  complete.
- A stop time that is too short is caught by the measurement check and
  fixed by the retry.
- Convergence, with the production (Magic) wire RC, at fixed N near a pass
  boundary. Halving `max_pi_segment_um`, and separately halving
  `tran_step_ps` with `tmax` held to it, changes the worst stage
  transition and both delays by under 0.5%. The chosen N stays the same
  for limits more than that tolerance away from the boundary. (The chosen
  N is a step function: a limit placed exactly on a boundary can flip under
  any numerical change.)
- Magic extraction returns the pinned values in section 7.4.

**GUI:** a smoke test that the window builds from the config and a solve
round-trips through the worker. The tool is left to the builder.

## 8. Measured so far

Prototype decks, SG13CMOS5L, `buf_4` repeaters, placeholder wire RC:

- Segment size barely matters. On a 10 mm route at SS, 50 um and 5 um pi
  segments gave delays within 0.1 ps of each other.
- The time step drives run time. 1 ps took 3.6 s and 10 ps took 0.55 s,
  with the delay moving 0.4 ps.
- At SS, `inv_4` → 1 mm of wire → `inv_4` gave 337 ps for a rising input
  and 387 ps for a falling input.
- Worst slew is not monotonic in N on short routes (section 7.7). With
  `inv_4` at SS on a 10 um route, it was 8.2 to 28.8 ps over N = 1 to 6,
  with or without the end load.
- On a 5 mm route at N = 1 to 4, a stop time that was too short left every
  `meas` without a crossing, and ngspice still exited 0.

## 9. Dependencies on open-eda-file-tools

- **Today.** `liberty_tools` and `lef_tools` cover Liberty (PVT,
  thresholds, functions, tables with axis roles) and cell LEF (pins, supply
  use, pin layers, macro size).
- **[#25](https://github.com/smprather/open-eda-file-tools/issues/25)**:
  Python access to tech-LEF layers and vias. Being implemented.
- **[#27](https://github.com/smprather/open-eda-file-tools/issues/27)**:
  `SPACINGTABLE` and `MINIMUMCUT` parsing, with lookups.
- **Until both land**, a small local reader gets the routing-layer data from
  the tech LEF text: order, `WIDTH`, `SPACINGTABLE` or `SPACING`,
  `MINIMUMCUT`, and cut layer names. It sits behind one interface, so
  switching to `lef_tools` later touches one module. Further needs go to
  that repo as issues, and the user is told when its agent needs a poke.

## 10. Calls made by the builder, for review

- PyQt6 and matplotlib, as the toolkit the builder is most fluent in.
- Magic's rules as the source of R and C, at `hrhc` for this slow config.
- Neighbors are the same width as the route and always present.
- Uniform repeaters: same cell, equal spacing.
- Stage search: an upward scan in parallel batches, returning the smallest
  passing N; `max_stages = 64`.
- Two separate ngspice runs per probe, one per input edge, in parallel.
- Transition time reported in Liberty table units (measured ÷ derate).
- `tran_step_ps = 10`, and `default_max_tran_ns = 0.5` (placeholder).
- Defaults: Metal4 over a Metal3 plane under TopMetal1, end load on, one
  via cut.
- Via stacks are lumped resistors, without capacitance or temperature
  scaling.
- Capacitance comes from runtime Magic extraction, cached per geometry.
- The layers between the route and each plane are empty.
- Cache and results store under `~/.cache/longhaul/`.
- OSDI comes from `~/SG13CMOS5L-custom-cells/tech/osdi`.

## 11. Left to the builder

- Package layout and names (the CLI is `longhaul` here).
- Widget details, the quiet-period length, and slider step resolution.
- How the stop time is estimated.
- The cache file format beyond `result.json` and `results.jsonl`.
- The GUI test tool.

## 12. Later

- The RSM: a sweep command, sampling design and model fitting.
- The pull-resistance experiment (`[experimental] pull_ohms`).
- More corners and PDKs, one config each.
- Waveform plots in the GUI.

## 13. Revisions

- **2026-12-04: design review**
  ([feedback](2026-12-04-long-haul-delay-feedback.md)). Each point was
  checked before it was applied. The builder reproduced the non-monotonic
  slew and the silent `meas` failure, and confirmed the model-library
  include chain.
  - The stage search changed from doubling and bisection to an upward scan
    in parallel batches, which guarantees the smallest passing N.
    `max_stages` went from 256 to 64.
  - Probes are accepted only when both delays and all 2N transition times
    are present and finite. `tmax` is set explicitly in `.tran`.
  - Convergence tests now cover worst transition and chosen N near a pass
    boundary, with production RC.
  - The probe cache key covers files pulled in through `.include` and the
    ngspice build, and leaves out the max-transition limit. Probes are
    published atomically, and failed probes are never served from cache.
  - `solves.jsonl` records every solve request, linked to its probes, for
    the RSM.
  - User clarification: each probe runs its rising and falling decks as two
    separate ngspice runs in parallel.
- **2026-12-04: planning.** Capacitance now comes from runtime Magic
  extraction instead of reimplemented formulas, which was the documented
  fallback. Fringe shielding does not reduce to the documented rules
  (section 7.4). The config gains `[rc] magicrc` and `magic_style`, and a
  default cell (`[cells] default_family`, `default_drive`).

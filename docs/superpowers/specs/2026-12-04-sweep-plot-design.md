# Sweep and plot tool: design

Builds on the [long-haul delay design](2026-12-04-long-haul-delay-design.md)
and [addendum 1](2026-12-04-long-haul-delay-addendum-1.md). The user decided
the items marked *(user)*. The items marked *(call)* are the builder's calls,
stated so they can be corrected.

**Status:** approved by the user on 2026-12-05 ("do the sweep and plot plan
next, then implement it"), with one ruling that reaches this spec: each cell
has a single netlist source, the layout extraction, and the only netlist
setting that varies is the reduction (`lump` the most reduced). There is no
schematic-vs-LPE choice left to sweep, and no check against silicon. The plan
is `../plans/2026-12-05-sweep-plot.md`.

## 1. Intent

The user wants to see how every result moves as one input sweeps across its
range, with a family of curves for the inputs they group by. *(user)* Each
sweep point is an ordinary solve, recorded in `solves.jsonl`, so sweeps also
produce training data for the later RSM. The RSM will in turn bridge the
quantized gaps for a future optimizer.

## 2. Goals, non-goals, anti-goals

- **Goals:**
  - 2D plots only. Pick one x-axis parameter and zero or more group-by
    parameters; each group-by combination is one curve. *(user)*
  - A maximum point count. The tool thins the ranges to stay under it.
    *(user)*
  - One plot per output value. *(user)*
  - A GUI tab and a headless CLI that share one engine. The GUI saves a sweep
    file and the CLI replays it. *(user: option C)*
- **Non-goals for this version:**
  - 3D, surface and contour plots.
  - The optimizer and the RSM itself.
  - Sweeping config-level settings (reduction, `pull_ohms`, swing %).
    There is one netlist source per cell, so it is not a setting. Each sweep runs against one config. See §11 for the extension.
- **Anti-goals:**
  - Running more solves than the budget allows.
  - A plotted point that can't be traced back to its exact inputs.
  - A sweep that blocks the GUI.
  - Stale or cancelled points drawn as current.

## 3. Approaches considered

| Option | Trade-off | Outcome |
|---|---|---|
| A. A GUI tab only | Interactive, but long or RSM sweeps can't run headless. | Rejected |
| B. A CLI only, driven by a sweep file | Scriptable, but setting up a sweep has no UI. | Rejected |
| C. Both, sharing one engine | The GUI builds and saves the sweep file; `longhaul sweep` replays it. | Chosen *(user)* |

## 4. Parameters

- **Sweepable** *(call)*: every `RouteInputs` field plus `max_tran_ns`.
  - Numeric: `length_um`, `width_factor`, `spacing_factor`,
    `cap_multiplier`, `supply_pin_ohms`, `max_tran_ns`.
  - Categorical: `vth`, `family`, `drive`, `layer`, `ground_plane`,
    `over_layer`, `via_cuts`, `end_load`.
- **Grids.** Numeric values snap to the slider grid, so repeated sweeps hit
  the cache. *(call)*
  - `Range` parameters use `min + k·step`, anchored at the `Range.min` from
    the config.
  - `length_um` uses multiples of the new `[path] length_step_um = 100.0`,
    anchored at 0. It must be > 0 and has no maximum.
  - `max_tran_ns` uses multiples of `max_tran_step_ns`, anchored at 0. Its
    valid span is each point's cell bounds, snapped as in the GUI. A max-tran
    value outside a point's span is skipped for that point and listed in the
    summary.
  - A `from` or `to` that is off-grid snaps to the nearest grid point inside
    the valid range.
  - A categorical parameter sweeps its full choice list, or a subset the user
    picks. A categorical x is never thinned (see §5).
  - A parameter can't be both x and a group-by. Such a plan is refused.
- **Dependent choices.** When `layer` varies, `ground_plane` and `over_layer`
  are given as rules rather than fixed values. *(call)*
  - `plane = "one_below" | "fox" | "<layer>"`: a fixed layer applies only
    where it is valid; otherwise the GUI's rule applies (the highest allowed
    layer below).
  - `over = "top" | "none" | "one_above" | "<layer>"`.
  - When `width_factor` varies and a point needs more via cuts than the fixed
    choice, the point uses the smallest feasible count (the model already does
    this) and records it.
  - A `(vth, family, drive)` combination missing from the catalog is skipped
    and listed in the run summary.
- **Fixed values.** Every parameter that isn't swept takes a fixed value. In
  the GUI that is a snapshot of the main tab's controls when Run is pressed.
  In a sweep file it comes from `[sweep.fixed]`, with the config defaults for
  anything omitted.

## 5. Budget and how the ranges are thinned

- **What is counted.** `max_points` limits the number of distinct routes
  solved. *(call)* Max-tran values cost nothing: probes are cached per route
  and N, not per limit, so every max-tran value reuses the same probes.
  Cached routes still count toward the budget, which keeps a plan's size
  predictable; they simply finish at once. The summary reports how many
  points were simulated and how many were cached.
- **Allocation** *(call)*:
  1. `curves` is the product of the group-by value counts. A group-by value
     list is honored in full. A numeric group-by range takes `count` values
     (default 5), spaced evenly on its grid with both endpoints included.
  2. If `curves` exceeds `max_points`, the plan is refused with a message
     naming both numbers and the two fixes: raise the budget, or group by
     fewer values.
  3. A numeric x-axis gets `n_x = min(grid size of the x range, floor(max_points / curves))`.
     A plan with `n_x < 2` is refused the same way.
  4. The numeric x values are `n_x` grid indices spaced evenly across the
     range, with both endpoints included, rounded to the nearest grid index
     and de-duplicated.
  5. A categorical x is honored in full. If `curves × len(x)` exceeds
     `max_points`, the plan is refused.
  6. `max_tran_ns` is free in either role, x or group-by. It never counts
     toward `curves` or the budget, which counts only distinct routes. If x
     is `max_tran_ns`, every grid value in the x range is plotted. For each
     route the engine solves the tightest limit first, so the looser limits
     are pure cache hits.
- **Preview.** "Plan" shows the x values, the curve count, the total points,
  the number already cached, and an estimated time. The estimate is the median
  seconds per solve from `solves.jsonl` for similar routes, with a fallback
  of 2 s per point.

## 6. Outputs: one plot per value

Every output the solver reports gets its own plot. *(user)* Some come from
addendum 1. *(call: the list and grouping)*

| Group | Outputs |
|---|---|
| Timing | delay rise, delay fall, worst delay, delay per length (ps/µm), signal velocity (mm/ns), worst transition |
| Repeaters | stages N (drawn as steps), repeaters, stage length, cells, area, area per mm |
| Energy | E(0→1), E(1→0), energy per cycle, power per toggle rate (W/GHz), energy per mm, ×ideal, leakage power |

- **Output registry.** A new module, `src/longhaul/outputs.py`, is the
  single vocabulary for the GUI results panel, the CLI summary, the sweep
  CSV, the sweep file's `outputs` list and the plot titles. It is built as
  part of addendum 1's results-panel work. *(call)*
  - Each entry is a name, a label, an SI base unit and a function from a
    `SolveResult` to a value. Derived values are computed there.
  - The names: `delay_rise_s`, `delay_fall_s`, `delay_worst_s`,
    `delay_per_um_s`, `velocity_m_per_s`, `worst_tran_s`, `n_stages`,
    `repeaters`, `stage_length_um`, `cells`, `area_um2`, `area_per_mm_um2`,
    `energy_rise_j`, `energy_fall_j`, `energy_cycle_j`, `power_per_ghz_w`,
    `energy_per_mm_j`, `ideal_ratio`, `leakage_w`.
- **Polarity fix** (inverters only) is categorical, so it is not a plot.
  Every output, N, cells, area and energy included, is the chosen
  candidate's value. Each point's marker shape records which fix was chosen:
  one shape for even, another for the restorer. *(call)*
- **Axes.**
  - A numeric x parameter uses a linear axis. `length_um` uses a linear axis
    in mm.
  - A categorical x parameter uses evenly spaced labelled ticks.
  - Each plot chooses its own SI prefix.
- **Point status:**
  - `met`: drawn normally.
  - `cannot_meet`: a gap in the curve, with a hollow marker on the bottom
    axis. The CSV still carries `best_n` and `best_worst_tran_s`, but they
    are not drawn. *(call)*
  - `failed`: a red ×, whose tooltip and CSV row carry the error.
  - `cancelled`: not drawn. The point is still recorded in `solves.jsonl`
    (with status `cancelled` and its `sweep_id`, as `solve` does today) and
    listed in `points.csv`. The RSM loader filters on status. *(call)*
- **One legend per figure,** shared by every plot, with one entry per curve:
  for example `drive=4, layer=Metal4`. Curve colours come from a fixed
  qualitative palette that is readable in light and dark themes.

## 7. Engine (`src/longhaul/sweep.py`)

- `SweepSpec` is the parsed sweep file. `plan_sweep(spec, cfg, catalog, stack) -> SweepPlan`
  is pure and needs no tools, so it is unit-testable. The plan holds the
  ordered list of distinct routes, the x and curve coordinates of each, and
  the max-tran values to evaluate.
- `run_sweep(tech, plan, cancel, progress) -> Iterator[PointResult]` solves the
  routes one at a time. *(call)* Each solve already uses the batched parallel
  scan over every core, so running solves side by side would only
  oversubscribe.
  - Every max-tran value is evaluated from the same probes. The engine calls
    `solve` once per limit; the probes are already cached, so each call after
    the first runs no new simulations.
  - Results are yielded as they arrive.
- **Traceability.** Every solve record in `solves.jsonl` gets a `sweep_id`
  field, so the results store can link points to their sweep.
- **Output directory:** `sweeps/<YYYYmmdd-HHMMSS>-<name>/` under the cache
  dir, or `--out`. *(call)* It holds:
  - `sweep.toml`: the resolved plan, plus the config path and the
    `run_settings` digest (settings plus `files_sha256`). On a replay, a
    different digest prints a warning that names the changed settings keys,
    and `--strict` refuses to run. *(call)*
  - `points.csv`: one row per route and max-tran value, with the inputs,
    status, every output, the probe keys and the `sweep_id`.
  - `<output>.png`: one file per plot, rendered by matplotlib (Agg, headless).
  - `index.html`: optional, written with plotly's offline HTML export. It has
    every plot with hover values (status included) and curves toggled from
    the legend. It keeps the gaps and the red × for failures, but drops the
    hollow bottom markers and the polarity marker shapes. No kaleido: static
    images come from matplotlib. *(call)*

## 8. GUI: a "Sweep" tab

*(call: layout)*

- **Controls:**
  - the x parameter and its range (snapped from/to, or a subset for a
    categorical parameter);
  - up to three group-by rows, each a parameter plus a value list or range
    with a count;
  - the plane and over rules, shown only when layer varies;
  - `max_points` (default 200);
  - a checklist of outputs (default all).
- **Plan** shows the preview from §5.
- **Fixed values.** The Sweep tab holds its own set of fixed values, which
  is exactly what is saved, what runs and what the CLI replays. *(call)*
  - The set is filled from the main tab's controls when the tab first opens,
    and again on "Copy from main tab".
  - Load sweep replaces it with the file's `[sweep.fixed]`.
  - The set is shown as a compact, editable list.
- **Run and Cancel.** Run uses the Sweep tab's fixed values. Cancel stops
  the current solve, kills its ngspice processes, keeps the points already
  finished, and shows "cancelled after k of M points".
- **Plots** are a scrollable grid, three columns by default, and update live
  as points finish. Clicking a plot enlarges it.
- **Save sweep and Load sweep** read and write the same TOML the CLI uses.
  **Export** writes the PNGs, CSV and HTML.
- **While a sweep runs,** the main tab's automatic solving is paused and
  shows "sweep running". It resumes afterwards, so the two never compete for
  cores.

## 9. Command line

```
longhaul sweep --config X.toml --sweep S.toml [--max-points N] [--out DIR] [--html]
```

- Prints the plan preview, then one line per finished point, then the summary.
- Exit codes:
  - 0: every point finished as `met` or `cannot_meet`.
  - 1: any point failed.
  - 2: a config, plan or route error.
  - 130: Ctrl-C, after cancelling and writing the partial results.

## 10. Sweep file format

```toml
[sweep]
name = "drive-vs-length"
max_points = 200
x = { param = "length_um", from = 1000.0, to = 20000.0 }
group_by = [
  { param = "drive", values = [1, 4, 16] },
  { param = "layer", values = ["Metal3", "TopMetal1"] },
]
plane = "one_below"     # used when layer varies
over = "top"
outputs = "all"         # or a list of output names

[sweep.fixed]           # anything omitted takes the config default
family = "buf"
max_tran_ns = 0.5
```

The output names are the field names in the `SolveResult` JSON, so the CSV
columns, the sweep file and the plots all use one vocabulary.

## 11. Later extensions (not in this version)

- RSM overlay: dashed predicted curves between the simulated points, with an
  uncertainty band.
- Config-variant group-by: curves for the reduction mode (none to lump).
- 3D and contour views.

## 12. Testing

- `plan_sweep`:
  - the budget split;
  - endpoints are kept;
  - snapping and de-duplication;
  - refusals when curves exceed the budget or `n_x < 2`;
  - max-tran costs nothing;
  - missing catalog combinations are skipped;
  - the plane and over rules hold when layer varies.
- `run_sweep` with a fake solve: ordering, cancellation, `sweep_id` tagging,
  and the CSV schema.
- Rendering: offscreen PNGs for a small plan, each status's marker, and the
  shared legend.
- One slow end-to-end CLI sweep of about 6 real points, checking the files it
  writes.
- GUI with pytest-qt: Plan shows the preview, Run streams points into the
  plots, Cancel keeps the finished points, and the main tab pauses and
  resumes.

## 13. Sequencing and dependencies

- Build this after addendum 1, which provides the energy outputs and the
  results-panel formatting the plots reuse.
- New dependency: `plotly`, for HTML export only. matplotlib already does
  the rest.

## 14. Left to the builder

- Widget layout details, plot sizing and the palette, within §6 and §8.
- How the time estimate matches "similar routes".
- The internal data structures, beyond the interfaces named in §7.

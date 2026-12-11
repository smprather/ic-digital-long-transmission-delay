# Track-aligned side routes and shields: design

Issue #12. Date: 2026-12-11.

## Intent

Longhaul folds same-layer neighbor coupling into a lumped capacitance to ground,
scaled by the capacitance multiplier. That cannot show what a switching
neighbor does to the victim (Miller push-out or speed-up), what a shield buys,
or how repeater staggering on a neighbor changes either. This work adds an
explicit transient model with one neighbor on each side of the victim, and makes
every extraction, lumped or active, use the gap the tech-LEF routing tracks
actually give instead of a free-floating spacing.

The user will judge the GUI by using it, so the dialog and plan view ship first
(step 1), on real geometry, and are refined after they have been tried.

## Goals

- Extract RC at the snapped, track-aligned gap in both coupling modes.
- An **Active side geometries** mode: a three-wire transient with a left and a
  right aggressor, each configured independently (switching mode, phase lag,
  repeater stagger).
- One shared neighbor dialog in Solve, Sweep and Optimize; a live, scaled plan
  view in the Solve dialog.
- Solve Save/Load (TOML); Sweep and Optimize files and **Import Solve tab
  parameters** carry the toggle and neighbor settings.
- Every acceptance criterion in #12.

## Non-goals

- Track-pitch overrides (outside #12).
- Neighbor settings or period as Sweep axes or Optimize knobs. They are fixed
  inputs to a study; Optimize keeps its existing width search.
- Neighbors of a different width or at a different gap from the victim. Width
  and gap are the victim's, always.
- Wires beyond the two neighbors. Each aggressor's far side is a lumped
  capacitance (below), never a drawn wire.
- Neighbor end loads, neighbor energy, neighbor delay measurements.
- Setting neighbor parameters through `longhaul solve --set`. The CLI reaches
  active mode through Sweep and Optimize files.

## Anti-goals

These would make the work a failure even if it ran:

- An active-mode request answered from a lumped-mode result, or the reverse.
- The plan view and the extraction disagreeing about the geometry.
- A too-short period ending a Solve with an error instead of rejecting that
  stage count and moving on.

## Constraints

- `uv run` for every Python command; `ty check` (no new findings); ruff clean on
  touched lines.
- The GUI runs on RHEL 8 VMs without a GPU: QPainter only, no OpenGL.
- The golden decks are built with a fixed fake capacitance, so snapping does
  not move them in step 1; the snapped gap shows in Magic-backed slow tests and
  in the reported geometry. Step 2 adds active-mode goldens and the config's
  `shield_tap_um` changes the recorded run settings. Cache misses from all of
  this are acceptable.
- ngspice and Spectre stay at parity: both render the same `Circuit`, and every
  measurement has one simulator-neutral definition.
- Local, LSF and farm-worker execution stay at parity.

## Approaches

Where the neighbor settings and period live:

- **A. A field on `RouteInputs` (chosen).** One frozen `SideRoutes` value is
  part of the route every tab already builds, so it reaches the probe key,
  `solves.jsonl`, Sweep's replay of earlier solves and Optimize's candidate
  identity without a parameter threaded through every call. Costs: every
  field list derived from `RouteInputs` must exclude it (knobs, locks, `--set`,
  Sweep defaults); inactive settings are canonicalised so they do not split the
  cache; the code that rebuilds a route from a dict and the CSV writers must
  handle a nested value.
- **B. A separate parameter passed beside the route**, like the transition
  limit and N sigma. The route is untouched, but every place that compares or
  replays routes must add the settings by hand, and a missed one silently
  answers an active request with an inactive result.
- **C. In the technology config.** Rejected: the settings are per study,
  saved and imported between tabs, and a config change invalidates the
  technology revision.

The user chose A.

## Design

### Track geometry (both modes)

- The spacing input is the requested minimum edge-to-edge gap:
  `min_gap = spacing_factor × min_spacing(width)` with the existing
  width-dependent LEF rule (parallel run length unbounded, as today).
- The victim is centered on a track. The cross-route pitch and offset are the
  ones perpendicular to the layer's preferred direction: a HORIZONTAL layer uses
  the y pitch and offset, a VERTICAL layer the x pitch and offset (`lef_tools`
  exposes `direction`, `pitch_x_um`, `pitch_y_um`, `offset_x_um`,
  `offset_y_um`).
- Each neighbor sits `k` tracks away, the smallest `k ≥ 1` with
  `k × pitch − width ≥ min_gap`. The snapped gap is `k × pitch − width`, the
  same on both sides, so the geometry is always symmetric. `k − 1` tracks are
  skipped.
- An exact fit counts as meeting the minimum. The `k` search compares on a
  1e-6 µm grid so floating-point noise cannot turn an exact fit into a skipped
  track, and the returned gap is rounded to the same grid. (The demo's
  TopMetal1, pitch 3.28, width 1.64, min spacing 1.64, is an exact fit; it
  happens to survive plain floating point, other values need not.) Magic's own
  3-decimal rounding of width and spacing for its run and cache key is
  unchanged, pre-existing behavior.
- One function computes this (in `model.py`, beside `wire_geometry`, which
  returns the snapped gap as its spacing). The plan view, extraction, the probe
  key and the reported results all call it.
- A layer with no direction, or no positive pitch in its cross direction, is a
  `RouteError` from `validate_route` naming the layer, raised before any
  extraction or simulation. The config's default layer is checked at load, as
  today. Each tab handles it the way it handles any other `RouteError` today:
  Solve shows it and does not run; Sweep skips that point at plan time with the
  reason; Optimize skips that candidate with the reason. The `lef_tools` track
  fields are exposed on `RoutingLayer`.
- Recomputed for every Solve, Sweep point and Optimize candidate from that
  route's layer, width and spacing. Width search and layer changes in Optimize
  can therefore move the gap even though the spacing input is fixed.
- Reported, in both modes:
  - the actual gap and the pitch join the output registry's wire group, so they
    reach the Solve panel and the Sweep CSV; the gap is plottable (a sweep over
    spacing or width shows the track steps), the pitch is not;
  - the CLI summary prints the requested minimum, the actual gap and the pitch
    (only those, not the whole wire group);
  - Optimize candidate rows and their CSV gain the gap and pitch, since width
    and layer changes move them;
  - the resolved geometry (pitch, offset, direction, `k`, requested minimum,
    actual gap) goes into the solve record and the probe key.

Demo values: Metal1 and Metal3 are HORIZONTAL with a 0.42 µm y pitch; Metal2
and Metal4 are VERTICAL with a 0.48 µm x pitch; TopMetal1 is 3.28 µm. Metal1 at
0.16 µm width and the default spacing: gap 0.26 µm ≥ 0.18 µm, as in #12's sketch.

### Capacitance and the multiplier

- Extraction runs at the snapped gap. Magic already draws exactly the
  three-wire structure (victim plus a neighbor at the gap on each side), and the
  gaps are equal, so the coupling it returns is the total to both sides; each
  side's lateral capacitance is half of it. No new extraction.
- `wire_from_backend` calls `rc_per_um` with `cap_multiplier = 1.0` and
  applies the multiplier itself; `wire_model` (the `cap_fn` path the golden and
  helper tests use) applies the same split. The test that asserts the backend
  sees the route's multiplier changes on purpose. The README contract ("Simulators,
  wire RC and vias") gains two statements it lacks today: the returned coupling
  is the total to both same-layer neighbors at the given gap, and the
  `cap_multiplier` argument is always 1.0 (the wire model scales). A site
  backend that already returns Magic-style total coupling needs no change.
- The analytical backend's formula is the fringe capacitance of one adjacent
  pair (the user's call). It reports twice that as its total coupling, matching
  Magic and the contract, so active mode gives each side the formula value.
  Lumped results under the analytical backend gain the second neighbor's
  coupling on purpose; tests that pin analytical numbers are updated in step 1.
- `WireModel` keeps its lumped fields exactly as today in both modes
  (`c_f_per_um` = ground + coupling, both scaled; `c_ground_f_per_um` scaled;
  `c_couple_f_per_um` scaled), so the lumped deck, `RouteFacts`, Total C,
  Elmore, the ideal-energy ratio, the stop-time estimate and the auto step are
  unchanged by the mode. It gains the unscaled total coupling per µm, which only
  the active circuit reads. The per-stage variation load (`c_f / multiplier`)
  stays correct in both modes.
- **Lumped mode (toggle off):** unchanged circuit and multiplier behavior at
  the snapped gap: ground-referenced plus coupling, both scaled, lumped to
  ground.
- **Active mode:**
  - Victim: ground-referenced capacitance (overlayer, underlayer, substrate)
    × multiplier, to ground.
  - Victim ↔ each neighbor: half the extracted coupling, at face value (no
    multiplier), including coupling to a grounded shield.
  - Each neighbor: the victim's resistance per µm and ground-referenced
    capacitance × multiplier, plus its far-side lateral capacitance (half the
    coupling, at face value) lumped straight to ground, as if a grounded shield
    of the same width sat at the same gap beyond it. This holds for a shield
    neighbor too.
- At fixed geometry, changing the multiplier scales only the ground-referenced
  terms in active mode; lateral coupling does not move.
- Liberty lookups for per-stage variation keep using the unscaled total
  capacitance per segment, as today.

### Settings model

A frozen `SideRoutes` value (new module, e.g. `longhaul/sides.py`) is a field
on `RouteInputs` with an inactive default:

- `active: bool` (default false)
- `period_ns: float`, shared by both aggressors (my call: default 20 ns, which
  covers the demo's 5 mm default route)
- `left`, `right`: one `Aggressor` each, fully independent:
  - `mode`: `same` (Same polarity), `opposite` (Opposite polarity), `static0`
    (Static 0), `shield` (Grounded shield)
  - `phase_deg`: 0 to 180, used by `same` and `opposite`
  - `stagger`: 0 to 0.5 of the stage length, used by `same`, `opposite` and
    `static0`
- Default aggressor (my call): Opposite polarity, 0°, aligned, which shows the
  worst-case delay first.

Rules:

- A route carries the *effective* value: when `active` is false the field is
  the default inactive `SideRoutes()`, so lumped routes compare, key and replay
  as one value however the dialog was set. When active, fields a mode ignores
  are zeroed in the effective value (a shield's phase and stagger, a Static 0's
  phase), so settings that cannot reach the deck cannot split the cache or make
  distinct Optimize candidates. The dialogs and study files keep the user's
  settings as entered, so turning the toggle back on, or switching a mode back,
  restores them.
- Validation (in `validate_route`, as `RouteError` naming the field): with
  `active`, a positive finite period, phase in [0, 180], stagger in [0, 0.5],
  known modes. Active mode with `experimental.pull_ohms > 0` is refused (my
  call: the experiment hook has no meaning for the neighbor rails).
- A period whose half is not longer than the victim's slower input ramp (which
  depends on the transition limit and the cell) is a `RouteError` naming
  `period_ns`, checked before any probe (my call): no stage count could be
  feasible, and the input waveform itself would be malformed. Solve shows it;
  Sweep and Optimize skip that point or candidate with the reason. A period that
  fits the ramps but is too short for the route is the per-stage-count
  infeasibility below.
- Optimize: the field is neither a knob nor lockable; `Problem` holds one
  `SideRoutes` applied to every candidate. Sweep: not a parameter; `SweepSpec`
  holds one applied to every point.
- Every place that derives a field list from `fields(RouteInputs)` or
  `asdict(route)` must exclude or handle `sides` explicitly: Optimize's
  `KNOBS`, `LOCKABLE`, `_FIELD_KINDS` and `_typed`; `longhaul solve --set`
  (refused by name); Sweep's `fixed_defaults` and the `RouteInputs(**fixed)`
  rebuild; both CSV writers' route columns (the settings are fixed per study
  and live in the study file; rows carry the gap instead); the Sweep tab's
  `set_fixed` on Import.
- Anything that rebuilds a route from a dict reads the field through
  `SideRoutes.from_json`; a record without it is inactive. Sweep's history keys
  routes by their JSON, so records written before this change simply miss
  (safe, and accepted).
- One parser and one writer for the TOML table, shared by the Solve, Sweep and
  Optimize files:

  ```toml
  [sides]
  active = false
  period_ns = 20.0
  left = { mode = "opposite", phase_deg = 0.0, stagger = 0.0 }
  right = { mode = "shield", phase_deg = 0.0, stagger = 0.0 }
  ```

  A file without `[sides]` loads as inactive with the defaults, and reruns on
  snapped geometry. The shipped example Optimize file carries a `[sides]` table
  with `active = false`.
- **Shield tap interval** is a technology config setting, not a study input
  (the user's call: its effect is negligible and needs no live control):
  `shield_tap_um` in a new config section (for example `[side_routes]`),
  default 50 µm when absent, positive and finite, set to 50 explicitly in every
  shipped config. One value serves both sides. As a config-only setting that
  reaches the simulation it joins the config settings that key probes and the
  technology revision.

### Active-mode circuit

Built by the shared circuit builder, so ngspice and Spectre render the same
`Circuit`. The victim's stages, vias, end load, restorer and polarity handling
are unchanged.

- **Rails.** The victim route rail (with its sense source) and the load rail as
  today; one separate neighbor rail feeds both aggressors' cells, so the
  victim's supply measurement contains no neighbor current. Nothing measures the
  neighbor rail.
- **Victim input.** A 50% duty square wave at the period `T`: a rise at
  `t0`, a fall at `t0 + T/2`, a rise at `t0 + T` and a fall at `t0 + 3T/2`, with
  `t0` the existing quiet interval and each edge's ramp as today (from the
  transition limit, or the cell's minimum slew). The first cycle is startup; the
  stop time is `t0 + 2T`.
- **Switching aggressor** (`same` or `opposite`). An ideal source with the same
  edges and ramps, inverted for `opposite`, delayed by `phase_deg / 360 × T`.
  Before its first edge it sits at the level that edge leaves. At 0° its
  selected transition coincides with the victim's input transition; at 180° it
  lags by half the period.
- **Static 0.** The same repeater chain with its source held at 0 V.
- **Driven aggressors** (`same`, `opposite`, `static0`) use the victim's cell
  (Vth, family, drive), stage count `N`, supply pin resistance and via
  resistances. For stage length `S` and stagger `f`, its repeaters sit at
  `(k + f) × S` for `k = 0 … N−1`, wired like the victim's: via down into each
  repeater's input from the wire, via up from its output onto the next wire.
  Aligned (`f = 0`), the source drives the first repeater's input directly, as
  the victim's source does. Staggered, the source drives the lead-in wire at A
  directly (no via at the source), and the lead-in ends in a via down into the
  first repeater. The last repeater's via up feeds the wire to B, which ends
  open with no via down, like the victim's open end.
- **Grounded shield.** A continuous resistive wire from A to B, tied to ideal
  ground (its mesh node connected to node 0 directly) at A, every
  `shield_tap_um` (from the config), and B. A route shorter than the interval is
  tied at A and B only.
- **Common longitudinal mesh.** Mesh positions are the union of A, B, the
  victim's stage boundaries, each driven aggressor's repeater positions and each
  shield's tap positions; every interval is then split so no piece exceeds
  `max_pi_segment_um`. All three wires have a node at every mesh position; at a
  repeater, the interval to its left ends on the input-side node and the
  interval to its right starts on the output-side node. Per interval of length
  `ℓ`: each wire's series resistance and half of its capacitance to ground at
  each end (pi model, as today), and between the victim and each neighbor half
  the lateral capacitance `(c_couple / 2) × ℓ` at each end, between
  corresponding nodes.
- Aggressor cell outputs get `.nodeset`s for their pre-edge levels, like the
  victim's.

### Active-mode measurement

- Two windows: the rise-input window `[t0 + T, t0 + 3T/2]` and the fall-input
  window `[t0 + 3T/2, t0 + 2T]`. In each, the victim's existing measurements
  (delay, every stage-end transition, every stage delay, the restorer's when
  present) are taken from crossings found after the window starts.
- Each crossing is measured as an absolute time, searching from the window
  start (ngspice `meas tran … when … td=`, which ngspice supports with
  search-after semantics; the Python evaluator for Spectre gains the same window
  start), and delay, slew and stage delay are computed from those times in
  Python, the same for both simulators. ngspice `trig`/`targ` cannot bound a
  window's end, which is why it is not used here. This is new plumbing:
  `Crossing` gains a window start, `integ` gains a fixed window end, and
  measurements can be marked optional, so a missing crossing comes back absent
  instead of failing the run. Today `check_measurements`, the farm worker and
  the LSF response check all require every name; each learns optional names.
  (A missing ngspice crossing prints an error, exits 0 and omits the value.)
- A crossing that is missing, or falls after its window ends, makes the probe
  **infeasible at that period**: a valid, cached result that carries the reason
  and fails the transition check. A simulator failure stays on the existing
  error path. No stop-time retries in active mode: the period fixes the stop
  time.
- Representation (my calls): `ProbeResult` gains the mode and an
  `infeasible` reason (text, or none). An infeasible result stores its delays
  as 0.0 and its transition, stage-delay and stage-sigma tuples empty, its
  energies and settle times as none, and its leakage current as measured;
  `_validate` accepts exactly that shape when, and only when, the reason is set,
  so it round-trips through the cache. `worst_tran_s()` is infinite for it, so
  it fails every limit; per-stage sigmas are not computed for it.
- Above the probe: Solve's progress says `N=5: infeasible at 20 ns (<reason>)`
  instead of a worst transition; the scan moves on; `best_n` ignores infeasible
  counts; the polarity fix treats an infeasible even or restorer probe as one
  that does not pass. When no count passes, the status stays `cannot_meet`, with
  a warning naming the counts that were infeasible at the period (my call: no
  new status, so the GUI, CLI and Optimize need no new outcome).
- Energy: the victim route rail's charge over each window, times VDD, *including
  leakage* (no subtraction): the rise and fall energies, whose sum is the cycle
  energy, labeled "victim supply energy including leakage" in active mode. The
  leakage current is still read over the quiet start, before any edge, once,
  and stored in both edges' fields so the existing leakage output works.
  `t_settle` is not measured in active mode.
- Waveforms: one file per active probe with the victim's input and end-of-line
  node and each aggressor's source and far-end node over the whole run, plotted
  with the two windows marked.
- Lumped mode keeps the separate rise and fall decks and their retries.

### Probe, execution and cache

- A probe names the decks it runs: `rise` and `fall` (lumped) or one `cycle`
  deck (active). The local executor, the LSF executor and the farm worker all
  run named decks; the farm request/response protocol goes to version 3. In
  active mode crossing measurements are optional: a missing crossing comes back
  absent rather than failing the run.
- The probe result gains the mode and an infeasibility reason; the per-edge
  fields (delays, transitions, stage delays, stage sigmas, energies) keep their
  meaning in both modes.
- The probe key covers the route (its `sides` field is inactive-canonical, so
  the neighbor settings and period count only in active mode), the resolved
  geometry (both modes) and the deck text, as today.

### GUI

What the user will try in step 1 and probably reshape:

- **Solve tab**, Coupling section: an **Active side geometries** checkbox and a
  gear button beside the capacitance multiplier. The gear opens the side-routes
  dialog, which stays open while the user works in the Solve tab.
- **Dialog**: a Left and a Right group, each with Mode (Same polarity, Opposite
  polarity, Static 0, Grounded shield), Phase lag (0 to 180°, enabled for
  switching modes) and Stagger (0 to 0.5 × stage, enabled for driven modes);
  one shared Period (ns). No tap interval: it comes from the config.
- **Plan view** (Solve's dialog only, since Sweep and Optimize have no single
  geometry): the three wires drawn to scale on their tracks, every track
  centerline between them (skipped tracks included), each wire centered on its
  track at its actual width. Both edge-to-edge gaps dimensioned; the requested
  clearance marked from the victim's edges; each comparison labelled, e.g.
  **0.26 µm ≥ 0.18 µm**, with **=** on an exact fit. Pitch and width
  dimensioned as in #12's sketch. It refreshes when the layer, width or spacing
  changes, without running anything, and shows the track-data error instead of
  a drawing when the layer has none.
- **Solve Save / Load** (TOML): every Solve input plus `[sides]`.
- **Sweep and Optimize tabs**: the same checkbox, gear and dialog (no plan
  view). The neighbor settings show as fixed, never as a swept parameter or a
  search knob. **Import Solve tab parameters** copies the toggle and settings as
  an independent copy, so later edits in either tab do not reach the other.
- **Waveform tab** in active mode: victim and aggressor waveforms, the two
  windows marked. **Results**: the actual gap and pitch; the active energy
  label.

## Delivery

One design, three plans, each reviewed and tested on its own:

1. **Track snapping and the dialog.** Track geometry and errors in both modes;
   extraction at the snapped gap; the analytical backend's two-neighbor total;
   gap and pitch outputs and provenance; `SideRoutes` on `RouteInputs` with
   validation, canonicalisation and its exclusion from knobs and parameters;
   the Solve checkbox, gear, dialog and live plan view. Until step 2 lands, a
   Solve with the toggle on is refused with a plain message, so the dialog and
   plan view can be tried on real geometry.
2. **Active simulation.** The multiplier split, the three-wire circuit, the
   windowed measurements and infeasibility, energy, named decks through local,
   LSF and farm-worker execution, cache keys, `[sides]` in the Sweep and
   Optimize files (so the CLI can run active studies), ngspice/Spectre parity.
3. **GUI and files.** Sweep and Optimize dialogs, Import, Solve Save/Load, the
   active waveform plot and labels, whatever the user changes after trying
   step 1, and the README.

## Acceptance (from #12, by step)

- Step 1: horizontal and vertical pitch selection; exact fit; a skipped-track
  case; preview and extraction move together on width, spacing and layer
  changes; a sweep and an Optimize width search cross track boundaries; missing
  track data is reported before simulation.
- Step 2: all four modes; phase and stagger endpoints; shield taps on a route
  shorter and one longer than the interval; odd inverter counts with victim
  restoration; the multiplier scales only ground-referenced capacitance in
  active mode; both victim edges from one transient; a short period rejects a
  stage count without ending Solve; the lumped circuit matches the existing one
  at the same resolved geometry; ngspice and Spectre parity; local and LSF
  execution; cache isolation between modes and settings.
- Step 3: round trips for all three tabs' files; older files load (inactive);
  edits after Import affect only the destination tab.

## Left to the builder

- Module and type names; how the mesh is represented; the waveform file
  layout; the exact output-registry names; widget layout details within the
  description above (the user will reshape them after step 1).
- How the farm protocol encodes named decks and optional measurements.
- How the GUI keeps dialog state for each tab.

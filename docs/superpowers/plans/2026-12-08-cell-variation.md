# Cell Variation, RSS Bounds and Arrival-Window Optimization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Report Liberty LVF early/late cell-delay variation as whole-route RSS bounds and an arrival window, and make the optimizer able to weight window minimization.

**Architecture:** The transient deck starts from the run's max-transition limit, so a probe is limit-specific. Per-stage 1σ early/late sigmas are looked up at each stage's measured operating point (previous stage's transition, unscaled load) and cached with the probe. Outputs derive the five headline numbers for the late-critical edge; the optimizer's `delay` metric becomes late delay and `window` becomes a weighted metric.

**Tech Stack:** Python 3.14, `liberty_tools` (`TimingArc.sigma_tables()` / `sigma_table()`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-08-cell-variation-design.md`

## Global Constraints

- No LVF data behaves exactly like `N = 0`: early = late = base, sigmas and window = 0.
- Changing N never invalidates probe caches or reruns simulation.
- The unscaled capacitance is only for the LVF lookup; the simulated wire model keeps `cap_multiplier`.
- The max-tran deck fix changes every probe's deck text and key; caches miss once.
- Edge direction is tracked per stage: an inverter alternates rise/fall at every stage.
- `[variation] sigma` defaults to 3.0, must be finite and ≥ 0, and is never an optimizer knob.
- The synthetic lib must parse with `liberty_tools` and expose early and late sigma tables for every catalog cell.
- Transition variation and moments-based LVF are out of scope.

## Review Focus

- An inverter route's stage k uses the output edge that stage actually produces, not the deck's input edge.
- A restorer stage's sigma is included in the RSS chain and uses the restorer cell's tables.
- At `N = 0` or without LVF data, window is exactly 0 even when rise and fall delays differ.
- The LVF load uses `cap_multiplier = 1` semantics while the simulated wire still uses the configured multiplier.
- The max-tran deck change is threaded everywhere a deck is built (probe, key, tests), and a sweep preview no longer reuses a solve from another limit.
- Old probe records without sigma fields are cache misses, never silently zero.

---

### Task 1: The first stage starts from max transition

**Files:**
- Modify: `src/longhaul/deck.py`, `src/longhaul/cache.py`, `src/longhaul/probe.py`, `src/longhaul/solve.py`, `src/longhaul/sweep.py`
- Test: `tests/test_deck.py`, `tests/test_probe.py`, `tests/test_cache.py`, `tests/test_sweep_run.py`

**Interfaces:**
- Produces: `deck.max_tran_ramp_seconds(th: Thresholds, edge: str, max_tran_ns: float) -> float` (the full-swing input ramp whose threshold-to-threshold transition is `max_tran_ns`).
- `deck.build_deck(..., max_tran_ns: float | None = None)`; `None` keeps the cell-min-slew ramp.
- `cache.probe_key(..., max_tran_ns: float | None = None)` includes it.
- `probe.simulate(..., max_tran_ns: float | None = None)`.
- `solve.py` passes `max_tran_ns` to every `simulate_fn` call (scan, even, restorer).
- `sweep.SolveHistory.cached` accepts only a record whose `max_tran_s` equals the planned limit.

- [ ] **Step 1: Write failing tests**: `VIN`'s threshold crossings span `max_tran_ns`; `probe_key` differs between two limits and is unchanged when the limit is absent; `simulate(..., max_tran_ns=...)` builds limit-specific decks; a sweep record at another limit is not cached.
- [ ] **Step 2: Run them, confirm they fail.**
- [ ] **Step 3: Implement** the ramp helper, the keyword plumbing (pass it only when not None so injected fakes keep signatures), and the key field.
- [ ] **Step 4: Run** `pytest tests/test_deck.py tests/test_probe.py tests/test_cache.py tests/test_sweep_run.py -q`.
- [ ] **Step 5: Commit** `fix: start the first stage from the max transition limit`.

### Task 2: Variation config, catalog tables and SI lookup

**Files:**
- Create: `src/longhaul/variation.py`
- Modify: `src/longhaul/config.py`, `src/longhaul/catalog.py`
- Test: `tests/test_variation.py`, `tests/test_config.py`, `tests/test_catalog.py`

**Interfaces:**
- `variation.SigmaTable(slew_s: tuple[float, ...], load_f: tuple[float, ...], sigma_s: tuple[float, ...])` with `at(slew_s, load_f) -> float` (bilinear, clamped at the edges).
- `variation.CellVariation(rise_early, rise_late, fall_early, fall_late)` with `sigma(output_edge: str, slew_s: float, load_f: float) -> tuple[float, float]`; a missing table contributes `0.0`.
- `variation.from_arc(arc, time_s: float, cap_f: float) -> CellVariation | None` (None without sigma tables).
- `catalog.Cell.variation: CellVariation | None`.
- `Config.variation_sigma: float` from `[variation] sigma`, default 3.0.

- [ ] **Step 1: Write failing tests**: config default 3.0, explicit value, negative/nan refused naming `variation.sigma`, absence from probe identity; `from_arc` maps early/late rise/fall tables into SI and `sigma()` interpolates; missing late table gives 0.0; catalog attaches variation only when the lib has it.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement** using `TimingTable.axis_roles()` to orient slew/load, `time_s`/`cap_f` to convert axes and values.
- [ ] **Step 4: Run** the three test files.
- [ ] **Step 5: Commit** `feat: read LVF sigma tables into the catalog`.

### Task 3: Per-stage sigma on the probe

**Files:**
- Modify: `src/longhaul/probe.py`
- Test: `tests/test_probe.py`

**Interfaces:**
- `ProbeResult.stage_sigma_rise_early_s`, `stage_sigma_rise_late_s`, `stage_sigma_fall_early_s`, `stage_sigma_fall_late_s` (tuples, one per stage of that input-edge deck, restorer included).
- Internals: `stage_loads(route, n_stages, wire, end)` and the per-stage lookup helper.

- [ ] **Step 1: Write failing tests**: a fake catalog cell with a recording `CellVariation` sees stage-1 slew = max transition, stage k > 1 slew = `tr_{k-1}`, load = `wire.c_f_per_um / cap_multiplier * stage_length + next pin cap` (with `cap_multiplier = 2`), and the restorer stage; a library without variation stores all zeros; an old record without the fields is a cache miss.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement** the lookup over each deck's stages, using `stage_edges` for each stage's output edge.
- [ ] **Step 4: Run** `pytest tests/test_probe.py -q`.
- [ ] **Step 5: Commit** `feat: record per-stage early and late sigma with each probe`.

### Task 4: RSS summary and the five headline outputs

**Files:**
- Modify: `src/longhaul/variation.py`, `src/longhaul/solve.py`, `src/longhaul/outputs.py`
- Test: `tests/test_variation.py`, `tests/test_outputs.py`, `tests/test_solve.py`

**Interfaces:**
- `variation.VariationSummary(edge, base_s, early_s, late_s, sigma_early_s, sigma_late_s, window_s)`.
- `variation.summarize(probe, n_sigma: float) -> VariationSummary`: the late-critical edge; early = base − N·σ_early; late = base + N·σ_late; window = N·(σ_early + σ_late).
- `SolveResult.sigma_multiplier: float` (from `cfg.variation_sigma` or an explicit argument).
- New outputs: `delay_early_s`, `delay_late_s`, `sigma_early_s`, `sigma_late_s`, `window_s`.

- [ ] **Step 1: Write failing tests**: RSS sums squares; the late-critical edge is chosen by late delay; `N = 0` and a no-LVF probe give window 0 with early = late = base even when rise ≠ fall; outputs registry contains the five new names and all are plottable.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement** and update the registry tests (`SWEEP_NAMES`).
- [ ] **Step 4: Run** `pytest tests/test_variation.py tests/test_outputs.py tests/test_solve.py -q`.
- [ ] **Step 5: Commit** `feat: report RSS early/late bounds and the arrival window`.

### Task 5: The optimizer scores late delay and can weight the window

**Files:**
- Modify: `src/longhaul/optimize.py`, `src/longhaul/optimize_spec.py`, `src/longhaul/optimize_io.py`, `src/longhaul/gui/optimize_tab.py`, `configs/delay-example.optimize.toml`
- Test: `tests/test_optimize_metrics.py`, `tests/test_optimize_spec.py`, `tests/test_optimize_io.py`, `tests/test_gui_optimize.py`

**Interfaces:**
- `optimize.METRICS = ("delay", "window", "energy", "area")`, `METRIC_OUTPUT["delay"] = "delay_late_s"`, `METRIC_OUTPUT["window"] = "window_s"`.
- `CandidateRow.delay_late_s`, `window_s`, `sigma_early_s`, `sigma_late_s`; `delay_worst_s` kept.
- `optimize_io.METRIC_OUTPUT` matches; CSV keeps `delay_worst_s` and adds the new fields.
- GUI: `Window (ps)` weight row; result columns `Late delay (ps)`, `Window (ps)`, `Sigma early (ps)`, `Sigma late (ps)`.

- [ ] **Step 1: Write failing tests**: a row's `delay` metric equals its late delay; a positive window weight changes the score and the Pareto front; the problem file round-trips `window`; the GUI weight control exists and the columns are present.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the optimizer suites.
- [ ] **Step 5: Commit** `feat: optimize against late delay and weight the arrival window`.

### Task 6: N-sigma in the GUI

**Files:**
- Modify: `src/longhaul/gui/main_window.py`, `src/longhaul/gui/sweep_tab.py`, `src/longhaul/gui/optimize_tab.py`
- Test: `tests/test_gui.py`, `tests/test_gui_sweep.py`, `tests/test_gui_optimize.py`

**Interfaces:**
- `MainWindow.sigma_slider: FloatSlider` (`Range(3.0, 0.0, 10.0, 0.5)`, label "N sigma").
- `MainWindow.sigma()`; `SolveRequest.sigma`; the sweep and optimize workers capture it and pass `sigma=` to their run functions.
- `run_sweep(..., sigma=None)`, `search(..., sigma=None)`, `solve(..., sigma=None)` forward it only when set.

- [ ] **Step 1: Write failing tests**: the slider exists with 0 at its minimum; changing it and re-solving shows the new late delay without a new probe (cached); a GUI sweep/optimize worker receives the current sigma; the summary panel shows all five numbers.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the GUI suites.
- [ ] **Step 5: Commit** `feat: set N-sigma from the GUI`.

### Task 7: The synthetic variation library

**Files:**
- Create: `scripts/make_variation_lib.py`, `src/longhaul/demo/ihp-sg13cmos5l/liberty-variation/sg13cmos5l_stdcell_slow_1p08V_125C.lib`, `src/longhaul/demo/demo-variation.toml`
- Test: `tests/test_variation_lib.py`

**Interfaces:**
- `make_variation_lib.add_variation(text: str, early: float = 0.02, late: float = 0.03) -> str`.
- `demo-variation.toml` is `demo.toml` with `search_paths = ["ihp-sg13cmos5l/liberty-variation"]` and `[variation] sigma = 3.0`.

- [ ] **Step 1: Write failing tests**: on a small Liberty snippet, each `cell_rise`/`cell_fall` gains early and late `ocv_sigma_*` groups with the same template and axes, values 2 %/3 % of the nominal, and running it twice changes nothing; the shipped lib parses and every catalog cell has early and late tables for both output edges.
- [ ] **Step 2: Run, confirm failure.**
- [ ] **Step 3: Implement** the generator, write the generated lib and the config.
- [ ] **Step 4: Run** `pytest tests/test_variation_lib.py -q`.
- [ ] **Step 5: Commit** `feat: add a synthetic LVF demo library`.

### Task 8: Documentation and final verification

**Files:**
- Modify: `README.md`

- [ ] **Step 1:** Document `[variation] sigma`, the five numbers and window, the late-delay optimizer metric and window weight, the GUI control, and the variation demo config.
- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q -m "not slow"` and confirm the suite is green.
- [ ] **Step 3: Commit** `docs: describe variation, RSS bounds and the arrival window`.

# Route Optimizer and Frequency-Aware Energy: Implementation Plan

> **Status 2026-12-06:** the search half of this plan (Tasks O3/O4,
> RSM-screen-then-verify) is superseded by
> `2026-12-06-simulation-optimizer.md`, which searches with exact `solve` calls
> in batched waves and does not depend on the RSM. Tasks O1 and O2
> (frequency-aware energy) remain valid and independent.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Two things, in order:
- Make energy frequency-aware: a TOML frequency, leakage charged over the
  period, and a max-tran limit bounded by the period.
- Add an optimizer. It finds the route configuration that minimises delay,
  energy, area, or a weighted blend of them, with any knob lockable.

**Architecture:**
- The probes already carry the event charges, the per-state leakage and the
  event lengths (spec §2), so energy at any frequency is computed in the
  outputs layer, with no new simulation.
- The optimizer screens the grid with the RSM (extended with energy, leakage
  and event-length models), then verifies the best candidates with exact
  SPICE solves through the existing probe cache.

**Tech Stack:** Python 3.14, numpy, scikit-learn, matplotlib, plotly, PyQt6,
pytest.

**Spec:** `docs/superpowers/specs/2026-12-05-optimizer-design.md`

**Runs after:** the sweep-and-plot plan and the RSM plan. It consumes:
- `grid.py`;
- `sweep_io` (provenance, safe names, CSV);
- `sweep_plot`'s palettes;
- `rsm_model` / `rsm_predict`.

## Global Constraints

- Indent with spaces, never tabs. Commit only on the feature branch, and
  never push. Commit messages end with
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- The fast suite passes with ngspice, Magic and cargo hidden. Every
  `pytest.approx` on an SI value passes `abs=0.0`. Python runs through `uv`.
- **No probe may miss because of this plan.**
  - The deck text is unchanged.
  - `ProbeResult` and its JSON are unchanged.
  - `run_settings` and the probe-key payload stay byte-identical. That is
    why `DECK_FORMAT = "0.5.0"` replaces `__version__` under the same key
    name.
- The package version is 0.6.0 from Task O1 onwards.
- The frequency (`[operating] frequency_ghz`) is TOML-only. No GUI widget
  edits it, and the GUI shows it read-only.
- Energy definitions are exactly spec §3, and the max-tran bound exactly
  spec §4.
- Optimizer candidates take only slider-grid values (`grid.value_at`).
- A candidate the RSM flags as extrapolated must be verified exactly before
  it can be reported as best.

## Review Focus

1. **A probe whose events do not fit the period.** `fits_period` reads
   "no" with the numbers, `energy_cycle_j` and `power_w` are None, and no
   output shows a negative leakage term.
2. **A frequency so high that the max-tran bound falls below the cell's
   smallest grid value.** The config is refused with both numbers. It never
   gives an empty slider.
3. **Every knob locked.** The optimizer evaluates the single configuration,
   scanning N alone, and reports it. It never divides by zero in the blend.
4. **An objective weight of zero everywhere.** Refused, with
   `at least one objective weight must be positive`.
5. **The optimizer's best design applied to the Solve tab.** Every value
   lands on the slider grids and solves to the same exact metrics.

---

### Task O1: The frequency setting, frequency-aware energy, and `DECK_FORMAT`

**Files:**
- Modify:
  - `src/longhaul/config.py`: `Config.frequency_ghz`, from the required
    `[operating] frequency_ghz`, a positive number.
  - Every config in `configs/`: `[operating] frequency_ghz = 0.5`, with a
    comment.
  - `src/longhaul/deck.py`: `DECK_FORMAT = "0.5.0"`.
  - `src/longhaul/cache.py`: `_config_settings["version"] = DECK_FORMAT`.
  - `src/longhaul/outputs.py`, `src/longhaul/solve.py` (the solve record
    gains `frequency_ghz`), `src/longhaul/gui/main_window.py` (the
    read-only status label), `README.md`.
  - `__init__.py`, `pyproject.toml` and `uv.lock`: 0.6.0.
- Test: `tests/test_outputs.py`, `tests/test_config.py`, `tests/test_cache.py`,
  `tests/test_gui.py`.

**Interfaces:**
- Produces:
  - `outputs.event_charge_c(probe, edge: str, vdd: float) -> float | None`,
    computed as `energy_e_j/vdd + (i_init_rise_a + i_init_fall_a)/2 * (t_settle_e_s - QUIET_S)`.
  - `outputs.event_window_s(probe, edge) -> float | None`, computed as
    `t_settle_e_s - QUIET_S`.
  - Registry changes, per spec §3:
    - `energy_rise_j` and `energy_fall_j` become `vdd * Q`;
    - new `fits_period` (`kind="text"`): `"yes"`, or
      `"no: rise settles in 1.31 ns > T/2 = 1.00 ns"` (the worse edge);
    - `energy_cycle_j` at `cfg.frequency_ghz`, None unless it fits;
    - new `power_w`, replacing `power_per_ghz_w`, which is removed;
    - `energy_per_mm_j` follows `energy_cycle_j`;
    - `ideal_ratio` takes the event energies;
    - `leakage_w` is unchanged.
  - The outputs layer needs the frequency. `outputs.values(result)` reads it
    from `result.frequency_ghz`, a new `SolveResult` field set by `solve`
    from `tech.cfg.frequency_ghz`. The registry callables take only the
    `result`, as now.
  - The status bar reads `f = 500 MHz (config)`, using `si_prefix` for the
    unit. The same line appears in the copied results text.

- [ ] **Step 1: Write the failing tests:**
  - `test_event_charge_is_recovered_exactly_from_a_stored_probe`: build a
    `ProbeResult` from known Q, I and w through the old energy formula, and
    recover Q at `rel=1e-12`.
  - `test_cycle_energy_charges_each_state_for_the_rest_of_its_half_period`:
    hand-computed at f = 0.5 GHz.
  - `test_an_event_longer_than_half_a_period_does_not_fit`: `fits_period`
    gives the text, and `energy_cycle_j` and `power_w` are None.
  - `test_power_is_cycle_energy_times_frequency`.
  - `test_power_per_ghz_is_gone`.
  - `test_frequency_is_required_and_positive`, with `ConfigError` naming
    `operating.frequency_ghz`.
  - `test_the_probe_key_payload_names_the_deck_format_not_the_package_version`:
    monkeypatch `longhaul.__version__` to `"9.9.9"`, and `probe_key` for
    the fake tech's default route does not change.
  - `test_the_status_bar_shows_the_frequency_read_only`: the label text
    holds `500 MHz`, and no widget in the window has an editable frequency.
- [ ] **Step 2: Run** them and confirm they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the fast suite and the tools-hidden fast suite. Then
  run the slow suite. Its energy expectations change by definition: update
  each one to the spec §3 formula computed from the same probe, and list
  every changed expectation in the report with its old and new value and
  the reason "leakage no longer subtracted; charged over the period".
- [ ] **Step 5: Commit** with the message "Energy at a configured frequency: event charge plus each state's leakage over its half period (0.6.0)".

---

### Task O2: The max-tran limit must fit the period

**Files:**
- Modify:
  - `src/longhaul/model.py`: `tran_max_ns(cfg, th) -> float`;
    `tran_bounds_ns` takes the minimum.
  - `src/longhaul/config.py`: the default limit is checked at load.
  - `src/longhaul/cli.py`: `solve --max-tran-ns`.
  - `src/longhaul/sweep.py`: the skip rule.
  - `src/longhaul/gui/main_window.py`: the slider cap and its tooltip.
- Test: `tests/test_model.py`, `tests/test_config.py`, `tests/test_cli.py`,
  `tests/test_sweep.py`, `tests/test_gui.py`.

**Interfaces:**
- Produces:
  - `model.tran_max_ns(cfg, th) -> float`, equal to
    `min over edges of (1/(2*f)) * ((upper - lower)/100) / th.slew_derate`
    in ns.
  - `tran_bounds_ns(cfg, th, cell)` returns
    `(low, min(high, floor-to-grid(tran_max_ns)))`. It raises `ConfigError`
    when that is below `low`, with both numbers and
    `lower [operating] frequency_ghz or raise the cell's minimum`.
  - The config check: `default_max_tran_ns > tran_max_ns` raises
    `ConfigError` naming `solve.default_max_tran_ns`, `tran_max_ns` and
    `frequency_ghz`.
  - The CLI check: `solve --max-tran-ns` above the bound raises
    `RouteError` with the same numbers. The exit code is 1, as for other
    route errors.
  - Sweep: a planned point whose max-tran exceeds the bound is skipped,
    with the reason `exceeds the frequency bound <x> ns` (Task 4's
    skipped-point rules: listed in the preview, the summary and
    `sweep.toml`).
  - GUI: the max-tran slider's maximum is the capped high. When the cap
    comes from the frequency, the tooltip reads
    `limited by the frequency: <f> → at most <x> ns per transition`.

- [ ] **Step 1: Write the failing tests:**
  - `test_tran_max_follows_the_ramp_arithmetic`: compute the bound from
    `ramp_seconds`'s formula at 0.5 GHz.
  - `test_the_slider_stops_at_the_frequency_bound_and_says_why`.
  - `test_a_default_limit_above_the_bound_is_refused`.
  - `test_cli_solve_refuses_a_limit_above_the_bound`.
  - `test_a_sweep_skips_limits_above_the_bound`.
  - `test_a_frequency_too_high_for_any_grid_value_is_refused`.
- [ ] **Step 2: Run** them and confirm they fail. **Step 3: Implement.**
  **Step 4: Run** the fast suites. **Step 5: Commit** with the message
  "Bound the max-tran limit by the frequency".

---

### Task O3: RSM models for event charge, state leakage and event length

**Files:**
- Create: `src/longhaul/rsm_energy.py`.
- Modify: `src/longhaul/rsm_model.py` (`RsmModel` gains `energy`; save and
  load), `src/longhaul/rsm_predict.py` (`RsmPrediction` gains energy
  fields), `src/longhaul/cli.py` (`rsm fit` prints the energy fits).
- Test: `tests/test_rsm_energy.py`.

**Interfaces:**
- Consumes:
  - `rsm_data`: the probe records, filtered by settings and by the
    stale-probe rule;
  - `outputs.event_charge_c` and `outputs.event_window_s`;
  - the stage chain of `rsm_predict`.
- Produces:
  - `EnergyModel(charge: dict[(cell, edge), LinearFit], leakage: dict[(cell, level), float], end_leakage: dict[str, float], window: dict[(cell, edge), float], residual_sigma: dict[str, float])`.
  - `fit_energy(tech, records) -> EnergyModel`:
    - **Charge** of a deck edge: `Q = vdd*(C_wire_total + sum of driven input caps) + sum over stages of (a + b*log(slew_in))`.
      `a` and `b` are fitted per (cell, edge) by least squares over every
      probe's stages, using each stage's slew from the probe's `tr_k`.
    - **Leakage:** `I = sum over stages of i_cell(cell, input level) + i_end(end kind and cell)`,
      fitted by least squares across probes. It is exact when the data is
      exact.
    - **Window:** `w = delay + kappa(cell, edge) * last-stage slew`.
  - `RsmPrediction` gains:
    - `event_charge_rise_c` and `event_charge_fall_c`;
    - `leak_low_a` and `leak_high_a`;
    - `window_rise_s` and `window_fall_s`, each with its σ;
    - `energy_cycle_j(f)` and `fits_period(f)`, as methods using the spec
      §3 formulas.

- [ ] **Step 1: Write the failing tests:**
  - `test_charge_fit_recovers_known_coefficients_from_synthetic_probes`:
    a, b and the capacitance term at `rel=1e-9`.
  - `test_leakage_fit_is_exact_on_exact_data`.
  - `test_window_fit_and_fits_period`.
  - `test_the_energy_model_saves_and_loads_with_the_rsm`.
- [ ] **Steps 2–5:** run RED, implement, run the fast suites, and commit
  with the message "Fit RSM event-charge, leakage and event-length models".

---

### Task O4: The optimizer engine

**Files:**
- Create: `src/longhaul/optimize.py`.
- Test: `tests/test_optimize.py`.

**Interfaces:**
- Produces:
  - `KNOBS = ("vth", "family", "drive", "layer", "ground_plane", "over_layer", "width_factor", "spacing_factor", "via_cuts", "n_stages", "length_um", "end_load", "supply_pin_ohms", "cap_multiplier")`.
  - `DEFAULT_LOCKED = ("length_um", "end_load", "supply_pin_ohms", "cap_multiplier")`.
  - `Problem(base: RouteInputs, locked: dict[str, object], weights: dict[str, float], max_tran_ns: float, caps: dict[str, float], top_k: int = 20, budget_sims: int = 40, grid_thin: int = 12)`.
    - The weight and cap keys are `delay`, `energy` and `area`.
    - Every key left out of `locked` is free.
    - It raises `PlanError` when every weight is 0, or when a locked value
      is off its grid.
  - `Candidate(route: RouteInputs, n_stages: int, polarity_fix: str | None, predicted: dict[str, tuple[float, float]], exact: dict[str, float] | None, objective: float | None, pareto: bool)`.
  - `OptimizeResult(best: Candidate | None, verified: list[Candidate], screened: int, sims: int, refs: dict[str, float], stopped: str)`.
    `stopped` is one of `"converged"`, `"budget"` or `"cancelled"`.
  - `optimize(tech, model, problem, cancel, progress, solve_fn=solve, probe_fn=simulate) -> OptimizeResult`.
    It runs spec §6's screen, verify, refine and report steps:
    - The references `refs` come from an exact solve of `problem.base`.
    - The objective is `sum(w_i * m_i / ref_i)`.
    - The screen scores each candidate at its lower confidence bound.
    - Each verify runs `probe_fn` at the candidate's N (with
      `end_spec(..., "restorer")` when its polarity fix is the restorer)
      and computes the exact metrics through `outputs`.
  - `pareto(cands) -> list[bool]` returns non-dominance over
    (delay, energy, area) with exact values.
  - `optimize_direct(tech, problem, cancel, progress, solve_fn=solve)`: the
    model-free mode. It does coordinate descent over the free knobs, one
    knob at a time across its grid, keeps the best, and stops at the budget
    or when a full pass makes no improvement.

- [ ] **Step 1: Write the failing tests.** They use a fake model and a fake
  `probe_fn` with an analytic, known optimum.
  - `test_the_screen_finds_the_known_optimum`.
  - `test_locked_knobs_never_move`.
  - `test_caps_and_fits_period_are_honored`.
  - `test_refine_stops_at_the_budget`.
  - `test_refine_stops_when_no_optimistic_candidate_remains`.
  - `test_an_extrapolated_winner_is_verified_first`.
  - `test_pareto_on_a_hand_built_table`.
  - `test_all_zero_weights_are_refused`.
  - `test_everything_locked_scans_only_n`.
  - `test_direct_mode_descends_to_the_optimum`.
- [ ] **Steps 2–5:** run RED, implement, run the fast suites, and commit
  with the message "Add the optimizer engine: RSM screen, exact verification, Pareto front".

---

### Task O5: `longhaul optimize` and its files

**Files:**
- Create: `src/longhaul/optimize_spec.py`, the optimization TOML (parse,
  load, dump, in the style of `sweep_spec`), and `src/longhaul/optimize_io.py`
  (`candidates.csv` and the Pareto PNG and HTML).
- Modify: `src/longhaul/cli.py`, `README.md` (an "Optimizing a route"
  section, with an example file).
- Test: `tests/test_optimize_spec.py`, `tests/test_optimize_cli.py`.

**Interfaces:**
- The file format is spec §7: `[objective]`, `[constraints]`, `[lock]`,
  `[free]` and `[search]`, with unknown keys refused.
- The command is
  `longhaul optimize --config X --opt F [--budget-sims N] [--direct] [--out DIR] [--html]`.
  - It prints the references, the screen size, each verification line
    (`[k/K] buf_8 Metal5 w=2 s=1 N=9: delay 412 ps, energy 3.1 pJ, area 840 um2, objective 0.83`),
    the best design, and the Pareto count.
  - Exit codes: 0; 1 when nothing feasible was found; 2 for a bad file or
    no RSM (with the `rsm fit` command); 130 when cancelled.
  - The output files are `optimize.toml` (with provenance), `candidates.csv`,
    `pareto.png` and, with `--html`, `pareto.html`. They follow `sweep_io`'s
    directory and provenance conventions.
- [ ] **Steps 1–5:** write the tests first (the file round trip, refusals
  that name the key, CLI lines and exit codes with fakes, the CSV columns,
  and the Pareto PNG point gids `pareto:{i}` and `cand:{i}`). Then run RED,
  implement, run the fast suites, and commit with the message
  "Add longhaul optimize".

---

### Task O6: The Optimize tab

**Files:**
- Create: `src/longhaul/gui/optimize_tab.py`.
- Modify: `src/longhaul/gui/main_window.py`, `README.md`.
- Test: `tests/test_gui_optimize.py`.

**Interfaces:**
- The tab has:
  - a knob table: one row per `KNOBS` entry, with a lock box and the
    locked value shown, taken from the Solve tab when the lock is set;
  - weight sliders from 0 to 1 by 0.05;
  - constraint fields and a budget field;
  - Run and Cancel, with a progress line;
  - a results table, sortable, with the Pareto rows in bold;
  - the three Pareto scatters;
  - "Apply to Solve tab";
  - the read-only frequency label.
- It runs on a worker thread, as the Sweep tab does, and pauses auto-solve
  while it runs.
- With no RSM, Run uses direct mode, and a banner says so with the
  `rsm fit` command.
- [ ] **Steps 1–5:** write the tests first:
  - `test_locking_a_knob_takes_the_solve_tab_value`;
  - `test_run_with_fakes_fills_the_table_and_marks_pareto_rows`;
  - `test_apply_sets_the_solve_tab_to_the_best_design_on_grid`;
  - `test_cancel_stops_and_keeps_verified_rows`;
  - `test_the_frequency_is_shown_and_not_editable`.

  Then run RED, implement, run the fast suites, and do a real-GUI
  screenshot check. Commit with the message "Add the Optimize tab".

---

### Task O7: Acceptance runs and report

- [ ] Run spec §8's nine acceptance cases on the real cache and RSM:
  - objectives: delay, energy, and an equal blend;
  - lengths: 1, 5 and 15 mm.
- [ ] For each case, sweep the same free knobs at that length and compare
  the optimizer's best verified design with the sweep's best.
- [ ] Write `docs/optimizer-report.md` with:
  - the table;
  - the number of solves used in each case;
  - every case where the optimizer lost to the sweep, with its cause.
- [ ] Commit with the message "Report the optimizer's acceptance runs".

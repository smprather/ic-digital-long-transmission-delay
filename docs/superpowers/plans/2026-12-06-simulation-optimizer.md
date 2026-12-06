# Simulation-only route optimizer: design and plan

> Status: 2026-12-06. Replaces the RSM-screened search of
> `2026-12-05-optimizer.md` (Tasks O3/O4) with a search that calls `solve`
> directly. That plan's frequency-aware energy (O1/O2) is orthogonal and may
> still land later; nothing here depends on it. The response surface model is
> parked on `feature/rsm` and is not a dependency.

The question this plan answers:

> Given a route length and a maximum transition, which metal layer, wire width
> and driver minimise the delay, with everything else anchored? Then: the same
> for energy, area, or a weighted blend.

The engine is an iterative, simulation-in-the-loop search. It is
**wave-batched**: one iteration evaluates a whole neighbourhood of candidates
concurrently, not one candidate at a time. Every evaluation is a real
`solve`, so the probe cache is the only model.

## 1. Why this is cheap enough

A candidate is one `solve` of one route. `solve` already scans N upward in
batches, stops at the first passing stage count, and reuses every probe in
`<cache>/probes`. Two properties matter:

- **Probes are the unit of cost.** A cached probe is free. The engine budgets
  in *newly simulated probes* (`SolveResult.simulated`), not in candidates, and
  a re-run of the same study is nearly free.
- **A wave is embarrassingly parallel.** Candidates are independent routes.
  ngspice is single-threaded per deck (the deck sets `num_threads=1`), and a
  probe runs its rise and fall decks in parallel, so `tech.workers // 2`
  candidates in flight use the machine exactly.

The optimizer therefore never needs a surrogate. It needs a scheduler that
keeps `tech.workers` decks busy and a search that wastes few probes.

## 2. Scope

In scope:

- A TOML problem file: objective, constraints, locked knobs, free knobs, search
  settings.
- The wave scheduler, the evaluator, and the search.
- `longhaul optimize`, its run directory, `candidates.csv`, a Pareto front, a
  PNG/HTML scatter.
- Acceptance runs on the real solver, including the example above.

Out of scope for v1:

- The RSM and any fitted model.
- Frequency-aware energy (O1/O2). The energy objective uses the existing
  `energy_cycle_j`.
- A locked stage count. N is always the solver's smallest passing N. (A fixed
  N changes the evaluator to a bare probe and the polarity rule with it; add
  it later if a user asks.)
- The GUI tab. It can follow once the CLI is proven.

## 3. Global constraints

- `uv run pytest -m "not slow"` passes, and passes again with ngspice, Magic
  and cargo hidden from `PATH`. Every fast test uses a fake `solve`/`simulate`
  or a canned result; only `@pytest.mark.slow` tests touch the real tools.
- One commit per task, on a branch, never pushed without asking.
- Spaces, never tabs. Follow the existing modules' style.
- The engine imports no scikit-learn and does not import `longhaul.rsm_*`.
  The release without the RSM stays that way.
- A run never writes outside its cache directory and the requested `--out`.
- The budget is counted in newly simulated probes, never in candidates.

## 4. Review focus

- A wave really is concurrent: the tests assert the observed maximum
  concurrency, not just the number of submitted candidates.
- Locked knobs never move, including `max_tran_ns` and the plane/over rules.
- Every evaluated candidate reaches `candidates.csv`, including failures,
  infeasible rows and cancelled rows.
- The search cannot loop forever: coarsening is monotone, and the budget is
  checked before every candidate.
- The example under "The question this plan answers" is the acceptance case;
  the full-factorial comparison in Task P6 is the correctness proof.

## 5. The knobs

`RouteInputs` has 13 fields. A problem locks some and frees others; a free knob
is searched on a grid, a locked knob is fixed.

| Knob | Grid | Default |
|---|---|---|
| `layer` | `tech.stack.names()` (Metal1..TopMetal1) | free list / `"all"` |
| `ground_plane` | `"FOX"`, a layer below, `"one_below"`, `"fox"` | locked |
| `over_layer` | `"none"`, a layer above, `"top"`, `"one_above"` | locked |
| `family` | `buf`, `inv` | locked |
| `drive` | the catalog drives for (vth, family) | free list |
| `width_factor` | `cfg.width_factor`: min..max by `step` | free range |
| `spacing_factor` | `cfg.spacing_factor`: min..max by `step` | locked |
| `via_cuts` | `cfg.via_cut_choices` | locked |
| `cap_multiplier` | `cfg.cap_multiplier`: min..max by `step` | locked |
| `supply_pin_ohms` | any finite value ≥ the config minimum | locked |
| `length_um` | any positive value, snapped to `cfg.length_step_um` | locked |
| `end_load` | `true`, `false` | locked |
| `vth` | `catalog.vths()` | locked |

Rules:

- Every locked numeric value must lie on its grid (`grid.snap` must return it)
  or the file is refused with the field name. `length_um` is snapped to
  `length_step_um`; a locked value off that grid is refused.
- `max_tran_ns` is not a route field; it is a lock in its own right and is
  passed to `solve` unchanged for every candidate.
- `ground_plane` and `over_layer` follow the sweep file's rules when `layer`
  is free: `one_below` / `fox` for the plane, `top` / `none` / `one_above` for
  the over layer, or a concrete layer that applies only where it is valid. A
  candidate whose plane or over layer is invalid for its layer is skipped with
  a reason, exactly as a sweep skips it; it is not an error.
- The grids are the GUI's grids, through `longhaul.grid`, so an optimizer
  answer can be typed back into the Solve tab.

## 6. The objective and the constraints

One evaluation is `solve(tech, route, max_tran_ns)`.

- `status != "met"` is infeasible (`cannot_meet`, `failed`, `cancelled`). It is
  recorded, never chosen, and doesn't abort the run.
- Exact metrics come from `longhaul.outputs`: `delay_worst_s`,
  `energy_cycle_j`, `area_um2`, `n_stages`, `worst_tran_s`. Using the registry
  keeps the optimizer, the sweep CSV, the results panel and the plots on one
  vocabulary.
- The objective is
  `Σ wᵢ · mᵢ / refᵢ`, with `refᵢ` the base route's exact metric (one solve of
  the locked design before the first wave). All weights zero is a file error.
  Default weights: `delay = 1`, `energy = 0`, `area = 0`.
- Constraints are optional caps: `max_energy_j`, `max_area_um2`. A candidate
  over a cap is recorded as `infeasible` and reported, never chosen. The
  transition limit is not a cap here; it is enforced inside `solve`.
- Ties break on the canonical knob tuple, so a run is deterministic.
- If the locked base design itself is `cannot_meet`, the normalisers come from
  the best feasible candidate of the seed wave. If the seed wave has none
  either, no feasible design exists in the space and the run exits 1 with the
  candidates it evaluated.

The delay is the delay at the **smallest passing N**. That is the product the
user buys: the repeater count is free to move. A stronger driver that passes at
a smaller N wins only if its total delay is actually lower.

### Pareto

Every met candidate is kept. After the search, `pareto(rows)` returns the
non-dominated set over exact `(delay_worst_s, energy_cycle_j, area_um2)` and
the run writes `pareto.csv`. This costs nothing extra and is often the useful
answer: the delay optimum and the energy optimum are rarely the same design.

## 7. The wave scheduler

`solve` scans N upward with a batch of `tech.workers // 2` probes. Nested
inside a candidate pool that would oversubscribe the machine, so:

- **P1 adds an optional `batch` argument to `solve`.** Its default stays
  `max(1, tech.workers // 2)`, so every existing caller is unchanged. The
  optimizer passes `batch=1`: within one candidate the N scan is depth-first
  enough, because breadth belongs to the candidate wave.
- **One candidate pool.** The engine owns one
  `ThreadPoolExecutor(max_workers=jobs)` and submits a whole wave at once.
  `jobs` defaults to `max(1, tech.workers // 2)`, so at most `tech.workers`
  decks run (each candidate has at most one probe in flight, and a probe runs
  two decks).
- **A wave is evaluated as one unit.** The engine waits for the wave to finish,
  sorts the results, picks the next incumbent, and only then builds the next
  wave. Two waves never share an uncached probe, so the cache's staging/rename
  path is never raced.
- **Dedup is at candidate level.** A wave's candidates are distinct canonical
  `RouteInputs` tuples, so their probes differ by construction. A candidate seen
  in an earlier wave is not resubmitted; its solve would only replay cached
  probes.
- **Cancellation** is the existing `CancelToken`, checked before each candidate
  and passed into `solve`/`simulate`. A cancelled wave returns the candidates
  that finished.
- **Budget check** happens before each candidate. `budget_sims` counts
  `SolveResult.simulated` summed over finished candidates; cached probes are
  free. Overshoot is bounded by one candidate's solve.

The engine reports per wave:
`[wave 3] 12 candidates, 37 new probes, best 412.0 ps (Metal4 buf_8 w=2.0 N=9)`.

## 8. The search

A mixed discrete/ordinal pattern search (Hooke–Jeeves), because the grids are
small, the evaluations are deterministic, and a local method is predictable in
its simulation budget.

1. **Reference.** Solve the locked base design once — it counts toward the
   budget. It supplies the objective normalisers and the initial incumbent.
   The numeric search steps start at
   `max(quantum, round(span/4 / quantum) · quantum)` per knob, so a wide range
   is crossed in about four steps before coarsening.
2. **Seed wave.** When `layer` and `drive` are both free, evaluate their full
   factorial at the current width and spacing in one wave (5 layers × 5 drives
   = 25 candidates). This is the one place a local method would otherwise step
   through a ridge one axis at a time. The best feasible seed is the incumbent.
   Other free categorical knobs join the factorial only if the product stays
   within `seed_max` (default 64).
3. **Neighbourhood wave.** Around the incumbent, evaluate:
   - every value of each free categorical knob (layer, family, drive, vth,
     via cuts, end load);
   - ±1 grid step of each free numeric knob (width, spacing, cap multiplier,
     length, supply resistance);
   - the plane/over rules resolved per candidate.
   All in one wave, deduped against everything already evaluated.
4. **Move.** If the best feasible neighbour improves the objective by more than
   `tol` (default 0.1%), move to it. If the improvement came from a numeric
   knob, try one expanded step in the same direction (2×) as a single extra
   candidate before the next full wave.
5. **Coarsen.** With no improving neighbour, halve every numeric step (down to
   one grid quantum) and wave again. When every numeric knob is at one quantum
   and no categorical neighbour improves, stop: `converged`.
6. **Restarts.** `restarts = k` repeats the search from the k best *distinct*
   seeds, keeping one incumbent. Default 1. The results are Pareto-reduced at
   the end.
7. **Stops.** `converged`, `budget`, `cancelled`. The run reports which.

The search never evaluates candidates serially when a wave can hold them; the
budget may cut a wave short, and the cut is reported.

## 9. The problem file

```toml
[optimize]
name = "delay-example"
budget_sims = 400        # newly simulated probes; cached ones are free
jobs = 12                # candidates in flight (default tech.workers // 2)

[objective]
delay = 1.0
energy = 0.0
area = 0.0

[constraints]            # 0 or absent means no cap
max_energy_j = 0.0
max_area_um2 = 0.0

[lock]
length_um = 5000.0
max_tran_ns = 0.4
spacing_factor = 1.0
ground_plane = "one_below"
over_layer = "top"
family = "buf"
end_load = true
supply_pin_ohms = 50.0
cap_multiplier = 1.1
via_cuts = 1

[free]
layer = "all"
drive = [1, 2, 4, 8, 16]
width_factor = { min = 1.0, max = 4.0, step = 0.5 }

[search]
tol = 0.001
restarts = 1
seed_max = 64
```

`one_below` and `top` are the right anchors when `layer` is free: they keep
every candidate electrically comparable as the layer moves. A *concrete*
`ground_plane`/`over_layer` pair instead narrows the valid layers to those
between them (a plane must be below the layer, an over layer above), and the
skipped combinations are reported, not silently dropped.

Rules: unknown keys are refused with the dotted key; `lock` and `free` are
disjoint; every `RouteInputs` field must appear in exactly one of them unless
it is `n_stages` (always solved) or has a documented default; `layer = "all"`
expands to `tech.stack.names()`; a free list item the catalog does not have is
refused with the knob name; a free range's `step` must be a multiple of the
config's quantum and its bounds must lie on that grid; a free knob with an
empty expanded grid is an error; `max_tran_ns` is required in `lock`.

The run directory is `<cache>/optimizations/<timestamp>-<name>/`:

- `optimize.toml`: the problem as run, plus `[provenance]` (config path,
  version, setting digests, seed, algorithm, evaluated candidate count).
- `candidates.csv`: one row per evaluated candidate, written as it finishes:
  the 13 `RouteInputs` columns, `max_tran_ns`, `status`, `reason`, `n_stages`,
  `delay_worst_s`, `worst_tran_s`, `energy_cycle_j`, `area_um2`, `objective`,
  `feasible`, `wave`, `seconds`, `simulated`, `cached`.
- `pareto.csv` and `pareto.png`, `optimize.html` with `--html`.
- `best.json`: the chosen design as a `RouteInputs` document plus its metrics,
  so it can be pasted straight into `longhaul solve` or the Solve tab.

A saved `optimize.toml` is a valid input again: a replay reuses the probe
cache and reproduces the same design. Changed settings print the same
`warning: settings changed since this run was recorded` as a sweep; `--strict`
makes it exit 2.

## 10. CLI

```
uv run longhaul optimize --config X --opt F [--jobs N] [--budget-sims N] \
  [--out DIR] [--html] [--strict] [--json]
```

It prints:

- the reference design and its metrics;
- one line per wave, as in §7;
- the best design, its full knob vector, N, delay, energy, area and objective;
- the Pareto count and the run directory.

Exit codes: 0 when a feasible candidate was found; 1 when none was; 2 for a
file/config/plan error or a refused replay; 130 when cancelled.

## 11. Tasks

### Task P1: A batch size for `solve`, and the wave scheduler

**Files:**
- Modify: `src/longhaul/solve.py` (the `batch` argument).
- Create: `src/longhaul/optimize.py` (the scheduler and its records only).
- Test: `tests/test_optimize_wave.py`.

**Interfaces:**
- `solve(..., batch: int | None = None)`; `None` keeps
  `max(1, tech.workers // 2)`. The polarity path uses the same batch.
- `WaveResult(rows: list[CandidateRow], simulated: int, cached: int, seconds: float)`.
- `CandidateRow(route: RouteInputs, status: str, n_stages: int | None,
  delay_worst_s: float | None, worst_tran_s: float | None,
  energy_cycle_j: float | None, area_um2: float | None, polarity_fix: str | None,
  reason: str | None, result: SolveResult | None, wave: int, seconds: float)`.
  `status` is the solve status, or `"skipped"` with `reason` when
  `validate_route` rejects the candidate (a concrete plane not below the
  layer, for example).
- `run_wave(schedule, routes, *, max_tran_ns, cancel, progress, solve_fn=solve,
  wave: int) -> WaveResult` pre-validates each route with `validate_route`
  (a rejected route becomes a `"skipped"` row with its reason), submits the
  rest to the schedule's pool, reads each `SolveResult` through `outputs`,
  keeps the rows in submission order, and counts `simulated`/`cached`.
- `Schedule(tech, jobs)` context manager that owns the pool for a run and
  exposes `.tech`, `.jobs` and `.map(fn, items)`.

- [ ] **Step 1: Write the failing tests.**
  - `test_a_wave_runs_every_candidate_and_bounds_concurrency` with a fake
    `solve_fn` that increments a locked counter, sleeps, and asserts the
    maximum never exceeds `jobs`.
  - `test_a_cached_candidate_costs_no_budget` with a fake result carrying
    `simulated=0, cached=3`.
  - `test_a_failed_candidate_is_a_row_not_an_error`.
  - `test_cancel_stops_at_the_next_candidate_and_keeps_finished_rows`.
  - `test_wave_rows_read_the_outputs_registry` (delay, energy, area names).
  - `test_solve_batch_is_used_for_the_n_scan` with a fake `simulate_fn`
    recording concurrent calls.
- [ ] **Step 2: Run** them and confirm they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the fast suite and the tools-hidden fast suite.
- [ ] **Step 5: Commit** "Add the batched wave scheduler for the optimizer".

### Task P2: The knob space and the problem file

**Files:**
- Create: `src/longhaul/optimize_spec.py`.
- Modify: `src/longhaul/config.py` only if a step key is missing (it is not
  expected to be).
- Test: `tests/test_optimize_spec.py`.

**Interfaces:**
- `KNOBS` = the 13 `RouteInputs` fields plus `max_tran_ns`.
- `Knob(name, kind, values | grid, locked)`; `grid_for(tech, name)` builds the
  ordered values from the config, catalog and stack.
- `Problem(name, locked: dict, free: dict, weights: dict, caps: dict,
  max_tran_ns, jobs, budget_sims, tol, restarts, seed_max)`. The base route is
  `default_route(cfg, catalog, stack)` with every locked field applied; the
  free knobs start at their base values.
- `load_problem(path, tech) -> Problem`; `dump_problem(problem) -> str`.
- `expand(tech, problem) -> Problem` resolves `"all"`, `one_below`, `top` and
  the plane/over rules, and validates every lock against its grid.
- Errors are `PlanError` with the dotted key, matching `sweep_spec`.

- [ ] **Step 1: Write the failing tests.**
  - `test_every_free_knob_expands_to_its_grid` (layer, drive, width, spacing).
  - `test_an_off_grid_lock_is_refused_with_its_key`.
  - `test_a_knob_in_both_lock_and_free_is_refused`.
  - `test_all_zero_weights_are_refused`.
  - `test_an_unknown_key_is_refused_with_the_dotted_key`.
  - `test_round_trip_writes_a_runnable_file`.
  - `test_layer_all_is_every_routing_layer`.
  - `test_one_below_and_top_follow_the_layer`.
  - `test_a_free_knob_with_an_empty_grid_is_refused`.
- [ ] **Step 2: Run** them and confirm they fail. **Step 3: Implement.**
- [ ] **Step 4: Run** the fast suites.
- [ ] **Step 5: Commit** "Add the optimizer problem file and knob grids".

### Task P3: The evaluator, the objective and the Pareto front

**Files:**
- Modify: `src/longhaul/optimize.py`.
- Test: `tests/test_optimize_metrics.py`.

**Interfaces:**
- `evaluate(row: CandidateRow, problem, refs) -> float | None` returns the
  objective for a feasible row, `None` otherwise.
- `feasible(row, caps) -> bool`.
- `references(tech, problem, solve_fn) -> dict[str, float]` solves the locked
  base once and reads the three metrics.
- `pareto(rows) -> list[bool]` over exact `(delay, energy, area)`; infeasible
  rows are never on the front.
- `normalise` guards a zero reference (a metric the base carries as 0 is
  dropped from the blend with a warning).

- [ ] **Step 1: Write the failing tests.**
  - `test_the_objective_blends_exact_metrics_against_the_reference`.
  - `test_a_cap_makes_a_candidate_infeasible_but_keeps_its_row`.
  - `test_a_zero_reference_metric_is_dropped_with_a_warning`.
  - `test_pareto_on_a_hand_built_table`.
  - `test_pareto_ignores_infeasible_rows`.
  - `test_ties_break_on_the_route_tuple`.
- [ ] **Step 2: Run** RED. **Step 3: Implement.**
- [ ] **Step 4: Run** the fast suites.
- [ ] **Step 5: Commit** "Add the optimizer objective and Pareto front".

### Task P4: The pattern search

**Files:**
- Modify: `src/longhaul/optimize.py`.
- Test: `tests/test_optimize_search.py`.

**Interfaces:**
- `neighbours(incumbent, problem, steps) -> list[RouteInputs]`: every value of
  each free categorical knob, ±1 index on each free numeric knob at its current
  step, plane/over resolved and invalid candidates pruned.
- `search(tech, schedule, problem, cancel, progress, solve_fn=solve) ->
  OptimizeResult` runs §8: reference, seed wave, neighbourhood waves, expansion,
  coarsening, restarts, stops.
- `OptimizeResult(best: CandidateRow | None, rows: list[CandidateRow],
  refs: dict, waves: int, simulated: int, cached: int, stopped: str)`.
- A deterministic, analytic fake `solve_fn` in the tests makes the optimum
  known: for example `delay = (layer_index - 2)² + (width - 2)² +
  (drive_index - 1)²` in arbitrary units, with `max_tran` rejecting the first
  values.
- `test_the_seed_wave_is_one_factorial`,
  `test_pattern_search_finds_the_known_optimum`,
  `test_expansion_takes_two_steps`, `test_coarsening_reaches_one_quantum`,
  `test_a_restart_escapes_a_local_well`,
  `test_the_budget_stops_mid_wave_and_reports_it`,
  `test_cancel_keeps_the_finished_rows`, `test_locked_knobs_never_move`.

- [ ] **Step 1: Write the failing tests.**
- [ ] **Step 2: Run** RED. **Step 3: Implement.**
- [ ] **Step 4: Run** the fast suites, then the slow acceptance smoke test on
  a two-candidate grid.
- [ ] **Step 5: Commit** "Add the simulation-only pattern search".

### Task P5: The run directory and `longhaul optimize`

**Files:**
- Create: `src/longhaul/optimize_io.py`.
- Modify: `src/longhaul/cli.py`, `README.md` (an "Optimizing a route" section
  with the example file).
- Test: `tests/test_optimize_io.py`, `tests/test_optimize_cli.py`.

**Interfaces:**
- `new_optimization_dir(root, name)`, `write_problem(directory, problem, tech,
  provenance)`, `CandidatesCsv(directory / "candidates.csv")` (streamed, one
  row per finished candidate), `write_best(directory, best)`,
  `write_pareto(directory, rows)` (CSV, PNG, optional HTML).
- The CLI prints §10's lines and returns its exit codes. `--json` prints
  `best.json`'s document.
- `replay_changes(problem, tech)` reuses `sweep_io`'s provenance comparison.

- [ ] **Step 1: Write the failing tests.**
  - `test_the_run_directory_holds_the_problem_the_csv_and_best_json`.
  - `test_candidates_csv_has_the_route_fields_first_and_streams`.
  - `test_a_replay_reuses_the_problem_and_warns_on_changed_settings`.
  - `test_the_cli_prints_the_reference_waves_and_best` with a fake schedule.
  - `test_the_cli_exits_1_when_nothing_is_feasible`.
  - `test_the_cli_exits_2_on_a_bad_problem_file`.
  - `test_the_cli_exits_130_on_cancel`.
- [ ] **Step 2: Run** RED. **Step 3: Implement.**
- [ ] **Step 4: Run** the fast suites.
- [ ] **Step 5: Commit** "Add longhaul optimize and its run directory".

### Task P6: Acceptance runs and the report

- [ ] **The example.** Anchor: `length_um = 5000`, `max_tran_ns = 0.4`,
  `spacing_factor = 1.0`, `ground_plane = "one_below"`,
  `over_layer = "top"`, `family = "buf"`, `end_load = true`. Free:
  `layer = "all"`, `drive = [1, 2, 4, 8, 16]`, `width_factor = 1..4 by 0.5`.
  Objective: `delay = 1`.
- [ ] **The reference.** Run the same problem as a full factorial
  (5 × 5 × 7 = 175 candidates) and confirm the search finds the same best
  design with fewer new probes. Report both counts. Repeat with a concrete
  `ground_plane = "Metal3"` / `over_layer = "TopMetal1"` anchor to show the
  skipped-layer reporting.
- [ ] **Second and third cases.** An energy objective and an equal blend, at
  the same anchors; report the Pareto front.
- [ ] **A long route.** Repeat the delay case at 15 mm, where the stage count
  is larger and the wire dominates.
- [ ] Write `docs/optimizer-report.md`: the tables, the wave structure, new
  probes and cache hits per case, wall time, and every case where the search
  missed the factorial optimum, with its cause.
- [ ] **Step 5: Commit** "Report the simulation optimizer's acceptance runs".

## 12. Risks and limits

- **`solve` cost is N-dependent.** A candidate that only passes at a large N
  simulates many probes. `budget_sims` bounds the damage; `max_stages` bounds
  one candidate.
- **Layer changes the meaning of width.** `width_factor` is relative to the
  layer's minimum width, so the absolute width moves with the layer. The seed
  factorial covers that interaction; a width-only pass at a fixed layer does
  not.
- **Plane and over rules.** A concrete ground plane below Metal1 does not
  exist; a free layer with a locked concrete plane will skip candidates. The
  run reports skipped combinations rather than silently shrinking the grid.
- **Determinism.** ngspice is deterministic for a fixed deck and step; the
  cache makes repeated runs identical. Ties are broken on the route tuple.
- **No frequency energy.** `energy_cycle_j` is the existing event + leakage
  number, not the frequency-aware one from O1. When O1 lands, the objective
  key changes to `power_w` and the caps to watts; the engine does not need to
  change.

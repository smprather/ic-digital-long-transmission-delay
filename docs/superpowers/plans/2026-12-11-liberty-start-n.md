# Liberty start N Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Start the stage-count scan at an N estimated from the repeater's Liberty transition tables instead of N=1, without changing the answer.

**Architecture:** The catalog keeps each cell's transition tables in SI. A new pure module `stage_seed.py` turns them, the warmed wire model and the route into a starting N. `solve()` scans upward from that floor, and searches below it when the floor itself passes.

**Tech Stack:** Python 3.14 via uv, liberty_tools, pytest, ty, ruff.

**Spec:** `docs/superpowers/specs/2026-12-11-liberty-start-n-design.md`

## Global Constraints

- Every Python command goes through `uv run`.
- `uv run ty check` must report no new diagnostics; the baseline before this work is 488.
- `uv run ruff check` must report no findings in new or changed lines.
- Indent with spaces, never tabs.
- Do not commit, stash, or touch git state in any other way. The orchestrator commits.
- Probe keys, `run_settings()` and `run_fingerprint()` do not change; `tests/golden/run_settings.json` stays byte-identical.
- With `scan_start = "one"`, behavior is exactly today's: the same probes, the same order, the same progress lines.

## Review Focus

- An estimate above `max_stages` clamps to `max_stages`, and the downward search still finds a smaller answer (Task 2 test `test_estimate_above_max_stages_clamps_and_finds_the_answer`).
- Speculative even probes kept for the polarity fix are cancelled when the downward search moves the answer, and none outlives `solve()` (Task 2 test `test_downward_search_cancels_kept_even_probes`).
- A cancel or a spent budget during the downward search gives `cancelled` or `budget`, never `met` (Task 2 tests `test_cancel_during_downward_search` and `test_budget_during_downward_search`).
- Infeasible counts below or at the floor count as fails in both directions (Task 2 test `test_infeasible_counts_are_fails_for_the_seeded_scan`).
- A cell whose transition tables lack the input-transition and output-load axes still builds into the catalog, and its estimate falls back to N=1 (Task 1 test `test_unusable_transition_tables_fall_back_to_one`).

---

### Task 1: Transition tables on Cell, and the estimate

**Files:**
- Modify: `src/longhaul/catalog.py` (new `TransitionTable`, new `Cell.transition_tables`, read in `build_catalog`)
- Create: `src/longhaul/stage_seed.py`
- Test: `tests/test_stage_seed.py`

**Interfaces:**
- Produces, in `longhaul.catalog`:
  ```python
  @dataclass(frozen=True)
  class TransitionTable:
      edge: str                               # "rise" or "fall"
      slews_s: tuple[float, ...]              # input_net_transition axis, seconds
      loads_f: tuple[float, ...]              # total_output_net_capacitance axis, farads
      values_s: tuple[tuple[float, ...], ...] # values_s[i][j] at slews_s[i], loads_f[j]
  ```
  `Cell.transition_tables: tuple[TransitionTable, ...] = ()` as the last field, with a default so every existing `Cell(...)` call still works.
- Produces, in `longhaul.stage_seed`:
  ```python
  def load_at_transition(table: TransitionTable, max_tran_s: float) -> float
  def load_limit_f(cell: Cell, max_tran_s: float) -> float | None   # None: no tables
  @dataclass(frozen=True)
  class StageSeed:
      n: int
      load_limit_f: float | None
      c_per_um_f: float | None
      note: str          # the progress line
  def stage_seed(cell: Cell, wire: WireModel | None, route: RouteInputs,
                 max_tran_ns: float, max_stages: int) -> StageSeed
  ```

- [ ] **Step 1: Write the failing tests** in `tests/test_stage_seed.py`.
  - **The synthetic table:** slews (0.1e-9, 1.0e-9); loads (0, 100e-15, 200e-15); values `((0.1e-9, 0.3e-9, 0.5e-9), (0.3e-9, 0.5e-9, 0.7e-9))`.
  - `test_load_at_transition_interpolates_inside_the_table`: with that table, at 0.5e-9 the result is approx 155.556e-15 (rel 1e-6).
  - `test_load_at_transition_extrapolates_past_the_last_load`: at 0.8e-9 the result is approx 272.222e-15 (the columns read 0.2556/0.4556/0.6556 ns at a 0.8 ns slew).
  - `test_load_at_transition_clamps_below_the_first_load_at_zero`: at 0.05e-9 the result is 0.0 (unclamped it would be about -19.4 fF).
  - `test_load_limit_is_the_smaller_edge`: a cell with the table above as "rise", plus a "fall" copy with every value halved, gives the rise table's limit.
  - `test_demo_buf4_load_limit`: the `pdk` fixture's buf_4 (vth "std", family "buf", drive 4) at 0.5e-9 gives approx 308.48e-15 (rel 1e-3; the rise table sets it, the fall table gives 385.52 fF).
  - **Starting-N tests:** these use a synthetic cell with load limit 308.48e-15 and `input_cap_f` 3.62851e-15, and `WireModel` stand-ins built with `dataclasses.replace` on a real wire, or a minimal instance.
    - `test_seed_plain_route`: `c_f_per_um` 514.5e-18, L 5000, max_stages 64 gives `n == 9`.
    - `test_seed_doubles_coupling_for_active_sides`: ground 70.5e-18, unscaled coupling 403.6e-18, an active `SideRoutes`, L 5000 gives `n == 15`, and the note contains "coupling doubled".
    - `test_seed_clamps_to_max_stages`: the plain route with max_stages 8 gives `n == 8`.
    - `test_seed_load_limit_under_input_cap_starts_at_max_stages`: a load limit below `input_cap_f` gives `n == max_stages`.
  - **Fallback tests:**
    - `test_seed_without_wire_falls_back_to_one`: `wire=None` gives `n == 1`, with a note saying why.
    - `test_unusable_transition_tables_fall_back_to_one`: a cell with `transition_tables == ()` gives `n == 1`. Also build a catalog through `build_catalog` from a synthetic library (`tests/helpers.write_synthetic_lib`) whose transition tables use a scalar or one-axis template. The cell must still be in the catalog, with `transition_tables == ()`.

- [ ] **Step 2: Run them to verify they fail.**
  Run: `uv run pytest tests/test_stage_seed.py -q`. Expected: import errors.

- [ ] **Step 3: Implement.**
  - **Reading the tables:** `catalog.py` reads `rise_transition` and `fall_transition` from every timing arc `out_pin.timing_arcs(related_pin=input_pin)`.
    - Convert with `library_units(lib)`.
    - Keep only tables whose axis roles are exactly {input_net_transition, total_output_net_capacitance}, in either order. Skip any other table silently: this is an optimization and must never refuse a catalog.
  - **`load_at_transition`:**
    - Interpolate each load column linearly in slew at `max_tran_s`, extrapolating linearly past either slew end.
    - Then invert piecewise-linearly along the loads: use the first segment whose values bracket the target. Past either end, extrapolate along the end segment. Skip flat segments.
    - Clamp at 0.0.
  - **`stage_seed`:**
    - The effective wire cap per µm is `c_eff = wire.c_ground_f_per_um + 2 * wire.c_couple_unscaled_f_per_um` when `route.sides.active`, else `wire.c_f_per_um`.
    - The starting count is `n = ceil(c_eff * L / (C_lim - C_in))`, clamped to `[1, max_stages]`, where `C_lim` is `load_limit_f` and `C_in` is the cell's `input_cap_f`. If `C_lim <= C_in`, use `max_stages`.
  - **Note text** (exact, for the plain and active cases):
    - Plain: `f"starting at N={n}: {cell.name} reaches {max_tran_ns:g} ns at {C_lim*1e15:.0f} fF; wire {c_eff*1e18:.0f} aF/um"`.
    - Active: the same, plus `" (coupling doubled for active neighbors)"`.
    - Fallbacks: `f"starting at N=1: {cell.name} has no usable Liberty transition table"` and `"starting at N=1: no wire model"`.
    - Load limit at or below the input cap: `f"starting at N={max_stages}: {cell.name} reaches {max_tran_ns:g} ns at {C_lim*1e15:.0f} fF, under its own {C_in*1e15:.1f} fF input"`.

- [ ] **Step 4: Run the tests to verify they pass**, plus the catalog tests.
  Run: `uv run pytest tests/test_stage_seed.py tests/test_catalog*.py -q`. Expected: PASS.

- [ ] **Step 5: Report.** Write `/tmp/claude-1000/s/432661737460/scratchpad/muse/ls-task1-report.md` and ping the orchestrator. Do not commit.

### Task 2: The seeded scan in `solve()`

**Files:**
- Modify: `src/longhaul/config.py` (`Config.scan_start: str = "liberty"`, parse optional `solve.scan_start`)
- Modify: `src/longhaul/solve.py`
- Modify: `tests/test_solve.py` and the other test files whose assertions depend on the N=1 scan
- Test: `tests/test_solve.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: `stage_seed`, `StageSeed` (Task 1).
- Produces:
  - `Config.scan_start`: "liberty" or "one".
  - `SolveResult.start_n: int = 1` (a defaulted field placed after `geometry`), written as `"start_n"` in `to_json()`.
  - `_decide(done, failures, max_tran_s, max_stages, floor=1)`.

- [ ] **Step 1: Write the failing tests.**
  - **Config tests:**
    - `test_scan_start_defaults_to_liberty`.
    - `test_scan_start_one_is_accepted`.
    - `test_scan_start_rejects_other_values`: a `ConfigError` naming `solve.scan_start` and both allowed values. Parse it with `_optional_scalar` plus the `_enum`-style message.
  - **Seeded-scan setup:** in `tests/test_solve.py`, every seeded test monkeypatches `longhaul.solve.stage_seed` to return `StageSeed(k, None, None, f"starting at N={k}: test")`, with `scan_start="liberty"`.
    - **Curve A** (answer 6): `{n: 100 - 10*n for n in 1..8}` ps at limit 0.045 ns.
    - **Curve B** (answer 2): `{1: 90}` with default 20 ps, at limit 0.045 ns.
    - `max_stages` is 8, from the fixture.
  - **Scan tests:**
    - `test_seed_below_the_answer_scans_up_from_it`: seed 4, batch 4, curve A gives `n_stages == 6`, `min(seen) == 3`, and `start_n == 4`.
    - `test_seed_at_the_answer_certifies_in_the_first_batch`: seed 6, batch 4, curve A gives 6, with `sorted(seen) == [5, 6, 7, 8]`.
    - `test_seed_above_the_answer_searches_down`: seed 8, batch 4, curve B gives 2, with `1 in seen`.
    - `test_batch_one_seed_at_the_answer`: seed 6, batch 1, curve A gives `seen == [6, 5]` and 6.
    - `test_batch_one_overshoot_bisects`: seed 6, batch 1, curve B gives `seen == [6, 5, 2, 1]` and 2.
    - `test_failure_in_the_downward_search_fails`: seed 6, batch 1, curve B, `fail={5: "boom"}` gives `("failed", "boom")`.
    - `test_cannot_meet_from_a_seed_probes_from_the_floor`: seed 4, batch 4, every count at 50 ps, limit 0.045 ns gives `cannot_meet` with `min(seen) == 3`.
    - `test_estimate_above_max_stages_clamps_and_finds_the_answer`: the stub returns `StageSeed(8, ...)` (stage_seed clamps itself), batch 2, curve B gives 2.
  - **Polarity:** `test_downward_search_cancels_kept_even_probes` uses `inv_route` and `fake_polarity`, seed 6, batch 4, curve B. It gives `met` at 2 with `polarity_fix is None`. Every token handed to `simulate_fn` for counts 6 and 8 is either finished or cancelled when `solve()` returns: record tokens through `on_call` or a wrapping sim.
  - **Interruptions:**
    - `test_cancel_during_downward_search`: cancel when count 5 is called (seed 6, batch 1, curve B) gives `cancelled`.
    - `test_budget_during_downward_search`: count 5 raises `BudgetExhausted` and gives `budget`.
  - **Infeasible counts:** `test_infeasible_counts_are_fails_for_the_seeded_scan` uses `fake_with_infeasible` with counts 1 to 3 infeasible and a curve passing from 4. Seed 6 at batch 1 gives 4; seed 2 at batch 4 gives 4.
  - **Progress line:** `test_progress_reports_the_estimate` uses the real `stage_seed`, not the stub. With `scan_start="liberty"`, the first progress message after the preparation lines starts with `"starting at N="`.
  - **Old scan:** `test_scan_start_one_keeps_todays_scan`: with `scan_start="one"` and curve A at batch 4, `seen` starts at 1, and no `"starting at"` message is sent.

- [ ] **Step 2: Run them to verify they fail.**
  Run: `uv run pytest tests/test_solve.py tests/test_config.py -q`.

- [ ] **Step 3: Implement.**
  - **Config:** add `scan_start` to `Config` and its parser, with a comment that it is not part of the probe key.
  - **Seed:** in `solve()`, after the preparation block, compute `seed = stage_seed(cell, wire, route, max_tran_ns, max_stages)` when `tech.cfg.scan_start == "liberty"`. Then `say(seed.note)` and `log.info` it. With `"one"`, use `StageSeed(1, None, None, "")` and send no message.
  - **Floor:** `floor = seed.n if batch == 1 else max(1, seed.n - 1)`.
  - **Up phase:** the existing `_dispatch` over `range(floor, max_stages + 1)`, with `verdict_now` passing `floor`.
  - **Down phase:** when the verdict is `("met", floor)` and `floor > 1`, run it before the polarity phase.
    1. First cancel and reap the up phase's kept `inflight` probes the same way `_dispatch`'s `finally` does, and set `inflight = {}`.
    2. Loop while `hi_pass - lo_fail > 1`, starting from `lo_fail = 0` and `hi_pass = floor`:
       - **Candidates:** all of `range(lo_fail + 1, hi_pass)` if it holds at most `batch` counts. Otherwise, on the first round, `range(hi_pass - batch, hi_pass)`; on later rounds, `sorted({lo_fail + round((hi_pass - lo_fail) * (i + 1) / (batch + 1)) for i in range(batch)})`.
       - **Dispatch:** run them with `_dispatch(..., stop=None, on_probe=on_probe, on_failure=lambda n, e: note(n, e, "scan"))`.
       - **Stop reasons:** a cancel gives `status = "cancelled"`; a spent budget gives `"budget"`. A `SimulationFailed` at any count gives `"failed"`, with the error and logs of the smallest failing count.
       - **Update:** `hi_pass` becomes the smallest passing count probed so far, and `lo_fail` the largest non-passing count below it. Infeasible counts are non-passing.
    3. The answer is `done[hi_pass]`.
  - **Polarity:** the phase then runs as today on the new `chosen`, with `inflight` passed as before; it is empty when the down phase ran.
  - **Result:** set `start_n=seed.n` on `SolveResult`.
  - **Existing tests:** set `scan_start="one"` in the `tmp_tech` fixture's config replace. Run the whole suite and do the same in other fixtures only where a test asserts the N=1 scan (probe counts, `seen`, or progress text). List each such change in the report.

- [ ] **Step 4: Run the tests to verify they pass**, then the whole suite.
  Run: `uv run pytest -q`. Expected: all pass. The slow real-solve tests still meet their limits.

- [ ] **Step 5: Report** in `ls-task2-report.md`, and ping. Do not commit.

### Task 3: Docs, configs, and real-run evidence

**Files:**
- Modify: `README.md` (section "The stage-count search")
- Modify: `configs/sg13cmos5l_slow.toml`, `src/longhaul/demo/demo.toml`, `src/longhaul/demo/demo-variation.toml`, `src/longhaul/demo/lsf.toml` (the `max_stages` comment and a commented `scan_start` line)

- [ ] **Step 1: README.** Rewrite "The stage-count search" to describe all of the following:
  - the estimate: the load limit from the Liberty transition tables at an input of max-tran, the stage count from the wire cap, and doubled coupling with active neighbors;
  - the upward scan from the floor, including `N0 - 1` in a parallel first batch;
  - the downward search when the floor passes;
  - the monotonic assumption;
  - `solve.scan_start = "one"` as the way back to the scan from 1;
  - `start_n` in the solve record.

  Keep the existing sentences about `max_stages` and `cannot_meet`.
- [ ] **Step 2: Configs.** Replace `(an upward scan, so a limit the cell cannot meet costs this many probes)` with wording that fits the seeded scan. Add `# scan_start = "liberty"   # or "one": scan from N=1 as before` under `max_stages` in all four configs.
- [ ] **Step 3: Real runs** on `configs/sg13cmos5l_slow.toml`, each with `-v`. Record the answer and every probed N, for `scan_start` "liberty" and "one". Expected answers:
  - default route at 0.5 ns: N=10;
  - the 2 mm active "opposite" Solve file: N=6;
  - the 2 mm active "same" Solve file: N=2.

  The Solve files are in `/tmp/claude-1000/s/432661737460/scratchpad/seed/`. To run "one" without editing the repo config, use a scratch copy of the config with `--config`.
- [ ] **Step 4: Checks.** `uv run pytest -q` all pass; `uv run ty check` stays at 488 or fewer; `uv run ruff check` adds no findings.
- [ ] **Step 5: Report** in `ls-task3-report.md` with the run table, and ping. Do not commit.

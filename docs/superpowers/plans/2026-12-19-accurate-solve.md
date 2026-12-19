# Accurate Solve Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An Accurate solve (GUI button and `longhaul solve --accurate`) that re-solves with unreduced cell netlists and at least 10 π per stage and compares every metric with the current settings, with abs and rel deltas.

**Architecture:** `longhaul/accurate.py` builds the accurate Tech variant, runs both solves (plus the current N accurately when the answers differ) and renders the comparison; the CLI and a new GUI window only present it. The Tech netlist memo gains the reduction settings in its key so variants never share reduced files.

**Tech Stack:** Python 3.14/3.15, PyQt6, pytest (+xdist), ngspice for the slow test.

**Spec:** `docs/superpowers/specs/2026-12-19-accurate-solve-design.md`

## Global Constraints

- Accurate = current config with `reduce_algorithm="none"` and `pi_per_span=max(current, 10)`; nothing else changes.
- No config writes; no change to the Results panel, Sweep ledger, Solve best, Optimize history.
- Indent with spaces; ruff clean on touched lines; no new `ty check` findings; run Python via `uv run`.
- Δ abs = accurate − current, signed, row's display unit; Δ rel = abs / |current| × 100, signed, one decimal, "—" at current 0; blank for text rows or a missing side; bold when |rel| > 1% in either pair.
- JSON per row and pair: `delta_abs` (SI), `delta_rel_pct`.

## Review Focus

- A config already accurate (algorithm `none`, π ≥ 10): button disabled with tooltip; CLI still runs and prints identical columns (test in Task 2/4).
- The current solve is `cannot_meet`/`failed` but the accurate one is `met` (or the reverse): no third column, deltas blank where a side has no value (Task 2).
- An inverting cell whose current answer used the restorer: the same-N column must simulate with the restorer end (Task 2).
- Cancel during the second solve: `Cancelled` raised, GUI window shows "cancelled", job slot freed (Task 2, Task 4).
- Auto update solve while an accurate solve runs: neither cancels the other (Task 4).

---

### Task 1: Netlist memo keyed by reduction settings

**Files:**
- Modify: `src/longhaul/cache.py` (extract the `"reduce"` dict of `_config_settings` into `reduction_settings(cfg) -> dict`; `_config_settings` calls it)
- Modify: `src/longhaul/tech.py` (`cell_netlists` memo key; `_netlists` type)
- Test: `tests/test_tech.py`

**Interfaces:**
- Produces: `cache.reduction_settings(cfg: Config) -> dict`; `Tech._netlists: dict[tuple[str, str], Path]` keyed by `(cell name, json.dumps(reduction_settings(effective_cfg), sort_keys=True))`.

- [ ] Step 1: test `test_cell_netlists_memo_separates_reduction_settings`: a stub tech (existing test fixture pattern in `tests/test_tech.py` for `cell_netlists`) with `reduced_cell_netlist` monkeypatched to return a distinct path per `cfg.reduce_algorithm`; a shallow copy with `cfg=replace(cfg, reduce_algorithm="none")`; assert the two techs return different paths for the same cell and each keeps returning its own on a second call.
- [ ] Step 2: run it, expect FAIL (shared memo returns the first path).
- [ ] Step 3: implement; the golden `tests/golden/run_settings.json` must stay unchanged.
- [ ] Step 4: `uv run pytest -q -n0 tests/test_tech.py tests/test_cache.py tests/test_probe_key_coverage.py` PASS.

### Task 2: Core comparison (`accurate.py`)

**Files:**
- Create: `src/longhaul/accurate.py`
- Test: `tests/test_accurate.py`

**Interfaces:**
- Consumes: `solve.solve`, `probe.simulate`, `model.end_spec`, `outputs` registry (`groups`, `in_group`, `shown`, `label`, `format_output`, `format_si`).
- Produces:
  - `ACCURATE_PI_PER_SPAN = 10`
  - `accurate_cfg(cfg) -> Config`; `is_already_accurate(cfg) -> bool` (algorithm `"none"` and π ≥ 10; every cell netlist is an LPE extraction)
  - `accurate_tech(tech) -> Tech` (copy.copy + `object.__setattr__(variant, "cfg", accurate_cfg(tech.cfg))`, as `calibrate._with_pi`)
  - `accurate_solve(tech, route, max_tran_ns, *, cancel=None, progress=None, sigma=None, solve_fn=solve, simulate_fn=simulate) -> AccurateComparison`
  - `@dataclass(frozen=True) class AccurateComparison: current: SolveResult; accurate: SolveResult; accurate_at_current_n: SolveResult | None; current_settings: dict; accurate_settings: dict` (settings = `{"algorithm": str, "pi_per_span": int}`)
  - `AccurateComparison.columns() -> list[tuple[str, SolveResult]]` (titles "Current", "Accurate", "Accurate @ N=<n>")
  - `AccurateComparison.rows() -> list[Row]`; `Row(group: str | None, name: str, label: str, cells: tuple[str, ...], deltas: tuple[Delta | None, ...], bold: bool)`; group header rows have `name=""`. First rows: "Status" and "Stages" (group None); then each `outputs.groups()` group with every output shown for any column.
  - `Delta(abs_value: float | None, rel_pct: float | None, abs_text: str, rel_text: str)`
  - `AccurateComparison.to_json() -> dict` (`current`, `accurate`, `accurate_at_current_n`, `settings`, `rows` with `name`, values, `deltas` list of `{"vs", "delta_abs", "delta_rel_pct"}`)
  - `AccurateComparison.text() -> str` (settings line, then a fixed-width table: Metric, value columns, then per pair "Δ abs" "Δ rel", header line naming the pair)
  - `settings_line(cmp) -> str`: `"Current: <alg>, <n> π/stage · Accurate: none, <m> π/stage"`

Same-N run: when both results have `n_stages` and they differ, `end = end_spec(acc.cfg, acc.catalog, route, "restorer" if current.polarity_fix == "restorer" else None)`, `probe = simulate_fn(acc, route, current.n_stages, cancel, end=end, max_tran_ns=max_tran_ns)`, result = `dataclasses.replace(current, probe=probe, status="met" if probe.infeasible is None and probe.worst_tran_s() <= current.max_tran_s else "cannot_meet", settings=run_settings(acc), probe_keys=({"n": probe.n_stages, "key": probe.key, "cached": probe.cached},), simulated=int(not probe.cached), cached=int(probe.cached), warnings=())`. Deltas for a text/template row: abs blank unless the output is numeric (`kind` number/integer, no template → `format_si`/display; integer → signed int; template rows → `_render`-style 3 sig digits).

- [ ] Step 1: tests, with stub `solve_fn`/`simulate_fn` returning hand-built `SolveResult`/probe objects (reuse helpers in `tests/test_outputs.py` / `tests/test_solve.py` for result construction):
  - `test_accurate_cfg_floors_pi_and_unreduces` (8→10, 12→12, algorithm `none`, merge/other keys unchanged)
  - `test_is_already_accurate`
  - `test_same_n_has_two_columns_and_no_extra_simulation` (simulate stub asserts not called)
  - `test_different_n_adds_current_n_column_with_restorer_end` (current `polarity_fix="restorer"`: stub records `end.cell` is the restorer)
  - `test_failed_side_still_compares` (accurate `failed`: status row shows it, its metrics "—", deltas blank, no third column)
  - `test_cancel_raises` (cancelled token after first solve → `Cancelled`)
  - `test_deltas_abs_rel_and_blanks` (delay 100 ps→110 ps: abs "+10.0 ps", rel "+10.0%", bold; current 0 → rel "—"; text row blank; |rel| ≤ 1% not bold)
  - `test_to_json_and_text_shapes` (json keys; text contains settings line and "Δ abs")
  - `test_accurate_tech_second_solve_uses_unreduced_cfg` (solve stub records `tech.cfg.reduce_algorithm`, `pi_per_span`)
- [ ] Step 2: run, expect FAIL (module missing).
- [ ] Step 3: implement.
- [ ] Step 4: `uv run pytest -q -n0 tests/test_accurate.py` PASS.

### Task 3: CLI `solve --accurate`

**Files:**
- Modify: `src/longhaul/cli.py` (`--accurate` on the `solve` parser; `_run_solve(..., accurate=False)` runs `accurate_solve` in the same worker thread; output)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `accurate.accurate_solve`, `AccurateComparison.text()/to_json()`.

Output: text → `cmp.text()` to stdout; `--json` → `json.dumps(cmp.to_json(), indent=2)` to stdout, text to stderr (as plain solve). Exit: 130 interrupted; else 0 if `cmp.accurate.status in ("met", "cannot_meet")` else 1.

- [ ] Step 1: test `test_solve_accurate_prints_comparison` and `test_solve_accurate_json` with `accurate_solve` monkeypatched in `longhaul.cli` (follow the existing solve CLI test's stubbing of `solve`/`_load`).
- [ ] Step 2: FAIL; Step 3 implement; Step 4 `uv run pytest -q -n0 tests/test_cli.py -k accurate` PASS.

### Task 4: GUI button, ACCURATE job, comparison window

**Files:**
- Modify: `src/longhaul/gui/jobs.py` (`ACCURATE = "accurate"` in `_MODES`, not interruptible)
- Create: `src/longhaul/gui/accurate_window.py` (`AccurateWorker(QThread)`, `AccurateWindow(QDialog)`)
- Modify: `src/longhaul/gui/main_window.py` (button in the actions row after `run_button`; `open_accurate_window()`; enable rules in `_render`; constructor kwarg `accurate_solve_fn=accurate_solve`)
- Test: `tests/test_gui_accurate.py`

**Interfaces:**
- Consumes: `accurate.accurate_solve`, `is_already_accurate`, `settings_line`, `AccurateComparison.rows()/columns()/text()/to_json()`.
- Produces: `MainWindow.accurate_button: QPushButton`; `MainWindow.open_accurate_window() -> AccurateWindow`; `AccurateWindow.table: QTableWidget`, `.settings_label`, `.status_label`, `.cancel_button`, `.copy_text_button`, `.copy_json_button`, `.close_button`; `AccurateWindow.start(route, max_tran_ns, sigma)`; `AccurateWindow.comparison: AccurateComparison | None`.

Behavior: click → validate the route (same as `_start_solve`), `jobs.acquire(ACCURATE)`; None → status "an accurate solve is already running". The window (one, modeless, reused) opens at once titled `Accurate solve: <layer> <family>_<drive> <length:g> um`, status shows progress and elapsed, its own Cancel (`jobs.cancel(job.id)`). Worker mirrors `CalibrateWorker` (study log, `job.technology(tech)`, exceptions captured). Done → fill the table: header row 1 = Metric, column titles, "Δ"/"Δ @ N=<n>" spanning two cells (`setSpan`), header row 2 = "abs", "rel"; group rows spanned and bold; bold rows per `Row.bold`; values right-aligned. Release the job slot in the finished handler. Button tooltip (spec copy): "Re-solve with unreduced cell netlists and at least 10 π segments per stage, and compare every metric with the current settings." Disabled when inputs invalid, an ACCURATE job runs, or `is_already_accurate(tech.cfg)` (tooltip then: "The configuration is already accurate: unreduced netlists and at least 10 π segments per stage.").

- [ ] Step 1: offscreen tests with a stub `accurate_solve_fn` (returns a canned `AccurateComparison` built from test helpers; one variant blocks on an Event):
  - `test_accurate_button_opens_window_with_columns_and_deltas` (2 value columns + Δ pair; 3 + 2 pairs when the third column exists; settings label text)
  - `test_accurate_solve_survives_auto_update_solve` (blocked stub; trigger `_run_now`; the ACCURATE job is still owned and not cancelled)
  - `test_accurate_cancel_frees_the_slot` (cancel → status "cancelled", `jobs.job(ACCURATE) is None`)
  - `test_accurate_button_disabled_when_already_accurate`
  - `test_accurate_copy_json_round_trips` (clipboard JSON loads, has `rows`)
- [ ] Step 2: FAIL; Step 3 implement; Step 4 `uv run pytest -q -n0 tests/test_gui_accurate.py tests/test_gui.py` PASS.

### Task 5: Slow end-to-end test and docs

**Files:**
- Test: `tests/test_accurate.py` (slow-marked)
- Modify: `README.md` (Solve tab and CLI sections), `docs/config-guide.md` (`[spice.lpe.reduce]` and `pi_per_span` notes)

- [ ] Step 1: `test_accurate_solve_demo_runs_unreduced_fine_mesh` (`@pytest.mark.slow`): packaged demo tech, the shortest route the existing slow solve tests use; assert `cmp.accurate.settings["reduce"]["algorithm"] == "none"`, `cmp.accurate.settings` π (via `run_settings`) `>= 10`, both statuses `met`, and the accurate probe's deck includes no `lpe_reduced` path.
- [ ] Step 2: run it alone with `uv run pytest -q -n0 -m slow tests/test_accurate.py`, PASS, note its runtime.
- [ ] Step 3: docs.
- [ ] Step 4: full suite `uv run pytest -q -n 12` on the staged tree, `uv run ty check` count unchanged, ruff clean on touched lines; commit `feat: accurate solve compares unreduced, fine-mesh results` and push.

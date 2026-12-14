# Abort on Failure Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A config option, `[execution] abort_on_failure`, that stops a sweep or an optimizer run at its first failure instead of finishing the rest.

**Architecture:** The solve gains `stop_on_failure`: with it, the first failed probe ends the solve at once as `"failed"`. `run_sweep` and the optimizer pass it when the config asks. They also give every solve one run-local child `CancelToken`, and cancel it on the first failed point or candidate, which stops new work and kills work in flight. The point or row that triggered the abort is marked so the CLI and GUI can name it.

**Tech Stack:** Python 3, tomllib config, PyQt6 GUI, pytest + xdist, ty.

**Spec:** the user's request: "add an option in the config file to abort sweep and optimize runs on any failure." My design calls are listed at the end; there is no separate spec.

## Global Constraints

- Indent with spaces only, never tabs.
- Run Python with `uv run`, never `.venv/bin/python`.
- `uv run ty check` must show no new findings in the changed files, compared against HEAD.
- The default is `abort_on_failure = false`. With it off, behaviour is unchanged: no new kwarg reaches a `solve_fn`, and every existing test passes untouched.
- **Any failure** means each of the following:
  - a probe that raised `SimulationFailed`, in any phase of a solve (scan, aimed, even-N, restorer), including one the search would otherwise have routed around;
  - a solve that raised `ConfigError`, `RouteError` or `SimulationFailed`;
  - a solve whose status is `"failed"`;
  - in a sweep, a point refused at run time by `rc_refusal`.
- These are **not** failures: `cannot_meet`, `infeasible`, `budget`, `cancelled`, the plan-time skips the preview already shows, and the optimizer's `"skipped"` candidates (rule violations and refusals are how it explores its domain).
- Leave `optimize.toml` and `.commandcode/taste/taste.md` uncommitted. Do not commit at all: report instead.

## Review Focus

1. **The farm:** with LSF, points and candidates run concurrently. The first failure must cancel the others in flight, so their jobs are `bkill`ed through the token, and the run must end promptly. Test with a scheduler or solve stand-in that blocks until cancelled.
2. **A user Cancel during an aborting run** still reads as cancelled, never as aborted. A run cancelled by the user before any failure must not be reported as aborted.
3. **Several candidates of one wave fail together:** exactly one row is `aborted_by`, the first to complete. The rest stay as their own `"failed"` or `"cancelled"` rows.
4. **The external reference solve** (the optimizer's starting design) fails with the option on: the run aborts before its first wave, and the result is still written.
5. **The GUI config reload:** the option is read from `tech.cfg` at each run's start, so reloading the config changes the next run without a restart.

---

### Task 1: The config key

**Files:**
- Modify: `src/longhaul/config.py`: a new `Config.abort_on_failure: bool`, next to `execution_lsf`.
- Modify: `src/longhaul/demo/demo.toml`: a commented `[execution]` example with a two-line explanation.
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `cfg.abort_on_failure: bool`, read from `[execution].abort_on_failure`. It defaults to `False` when the key or the table is absent, and must be a TOML bool, through the existing `_typed(..., "bool", "execution.abort_on_failure")`.

- [ ] Tests:
  - `test_abort_on_failure_defaults_off`: the demo config has `cfg.abort_on_failure is False`.
  - `test_abort_on_failure_is_read_from_execution`: `[execution]\nabort_on_failure = true` gives True, alone and next to an `[execution.lsf]` table.
  - `test_abort_on_failure_must_be_a_bool`: `"yes"` raises a `ConfigError` whose message contains `execution.abort_on_failure`.
- [ ] Implement it, run the three tests, then the config test module.

### Task 2: A solve that stops at its first failed probe

**Files:**
- Modify: `src/longhaul/solve.py`
- Test: `tests/test_solve.py`, or whichever module holds the `_dispatch`/aimed-search tests.

**Interfaces:**
- Produces: `solve(..., stop_on_failure: bool = False) -> SolveResult`.
- With True:
  - every `_dispatch` call in every phase stops dispatching once `failures` is non-empty, OR-ed into its existing `stop` predicate;
  - probes in flight are cancelled the way `stop` already cancels them;
  - the result is `status="failed"`, with `error` and `error_logs` from the first failure recorded (lowest N when several land in one round), and the existing `failed` list holding it.
- With False: unchanged.

- [ ] Tests, using the existing fake `simulate_fn` pattern:
  - `test_stop_on_failure_ends_the_solve_at_the_first_failed_probe`: a probe at N=k fails although a larger N would meet the limit; the result is `"failed"`, its error is that probe's message, and no N above the in-flight window was dispatched.
  - `test_a_failure_the_search_routes_around_still_fails_with_stop_on_failure`: the same failure outside the decisive range gives `"met"` with the flag off and `"failed"` with it on.
  - `test_stop_on_failure_cancels_probes_in_flight`: a sibling probe blocks on its token; it is cancelled and the solve returns.
- [ ] Implement it and run the solve tests.

### Task 3: The sweep aborts

**Files:**
- Modify: `src/longhaul/sweep.py`: `run_sweep` and `PointResult`.
- Test: `tests/test_sweep_run.py`, or the module holding the existing `run_sweep` tests.

**Interfaces:**
- Consumes: `cfg.abort_on_failure` and `solve(..., stop_on_failure=True)`.
- Produces: `PointResult.aborted: bool = False`. It is True only on the point whose failure ended the run.

**Behaviour, with `tech.cfg.abort_on_failure` true:**
- Every solve gets `stop_on_failure=True` and `cancel=run_token`, where `run_token = CancelToken(cancel)`.
- A point fails when its status is `"failed"`, or when its `result.failed` is non-empty.
- **A run-time refusal** aborts before the first simulation: yield the first refused point with `aborted=True` and return. Nothing else is solved.
- **Sequential order:** the first failed point is yielded with `aborted=True`, and the generator returns.
- **Concurrent order** (`allows_concurrent_points`):
  - the first failed point to complete is yielded with `aborted=True`;
  - `run_token.cancel()` is called;
  - the remaining futures are drained without being yielded, exactly like the existing `stopping` path.
- When the user's own token is cancelled, nothing is marked aborted.

- [ ] Tests, using a `solve_fn` stand-in:
  - `test_abort_on_failure_stops_a_sequential_sweep`: the second of four points fails; two results are yielded, and the last has `aborted=True`.
  - `test_abort_on_failure_cancels_concurrent_points`: with a fake executor that has `allows_concurrent_points=True`, one point fails and the others block on their token; they are released by the cancel, the run ends, and exactly one point is `aborted`.
  - `test_a_tolerated_probe_failure_aborts_the_sweep`: the stand-in returns `"met"` with a non-empty `failed`, and the run aborts.
  - `test_a_refused_point_aborts_before_any_solve`: the stand-in records its calls; none are made.
  - `test_abort_off_runs_every_point`: the current behaviour, and `stop_on_failure` never reaches the `solve_fn`.
- [ ] Implement it and run the sweep tests.

### Task 4: The optimizer aborts

**Files:**
- Modify: `src/longhaul/optimize.py`: the wave runner, `_search`'s stop reason, and `OptimizeResult`.
- Test: `tests/test_optimize_search.py`

**Interfaces:**
- Produces:
  - `OptimizeResult.stopped` gains `"aborted"`;
  - a new `OptimizeResult.aborted_by: CandidateRow | None = None`, the failing row.

**Behaviour, with the option on:**
- Solves get `stop_on_failure=True` and a run-local child token.
- The first candidate row with status `"failed"` (the reference solve included) cancels that token, no further wave starts, and `stopped="aborted"`. A user cancel keeps `"cancelled"`.
- `best` is still the best eligible row evaluated so far, and the rows are still written.

- [ ] Tests:
  - `test_abort_on_failure_stops_the_search`: one candidate's `solve_fn` returns `"failed"`; `stopped == "aborted"`, `aborted_by.reason` is its error, and no later wave ran.
  - `test_a_failed_reference_aborts_before_the_first_wave`.
  - `test_a_user_cancel_is_not_an_abort`.
- [ ] Implement it and run the optimize tests.

### Task 5: Reporting, and the README

**Files:**
- Modify: `src/longhaul/cli.py`, `src/longhaul/gui/sweep_tab.py`, `src/longhaul/gui/optimize_tab.py` and `README.md`.
- Test: `tests/test_cli*.py` and `tests/test_gui*.py`, wherever the sweep and optimize end-of-run text is tested now.

**The CLI sweep:**
- After the counts line, print `aborted at the first failure, after {done} of {planned} points: {point label}: {error}`.
- The exit code is 1.

**The CLI optimize:**
- `STOP_REASONS["aborted"] = "a candidate failed and [execution] abort_on_failure is set"`.
- Print the failing row with `_summary_row` and its reason.
- The exit code is 1 even when a best exists. `--json` still prints the best document, with `stopped="aborted"`.

**The GUI:**
- The sweep tab's status reads `aborted at the first failure after {done} of {total} points: {error}`.
- The optimize tab shows `aborted` the way it shows the other stop reasons, with the failing row's reason in the status.
- A failed point's logs stay reachable as they are today.

**The README:**
- Document the key in the config reference, and in one sentence each under Sweep and Optimize.
- Say what counts as a failure and what does not, from Global Constraints, in plain words.
- Say that work in flight, farm jobs included, is cancelled, and that results so far are kept.

- [ ] Tests:
  - the CLI sweep with the option on and one failing point exits 1 and prints `aborted at the first failure`;
  - the CLI optimize prints the stop reason;
  - the GUI sweep status after an aborted run.
- [ ] The full suite: `uv run python -m pytest -q`. Then the ty comparison against HEAD.

## My design calls

1. **Where the key lives:** `[execution] abort_on_failure`, next to `[execution.lsf]`. It is a run policy, not a solve setting. It is in the config file only, as asked: no CLI flag or GUI control, and the GUI picks it up on reload.
2. **Any failure is taken literally:** a probe failure the search would have routed around also aborts. That is what lets a broken simulator setup stop a farm sweep on the first point.
3. **Plan-time skips and the optimizer's `"skipped"` candidates are not failures.** A sweep point refused at run time is one, and it aborts before anything is simulated.
4. **Default off.**
5. **Results so far are kept:** sweep CSVs and plots, and the optimizer's rows and best-so-far. The exit code is 1.

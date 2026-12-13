# Shared Compute Budget Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the GUI's Solve, Sweep and Optimize tabs run at once on a
window-wide compute budget: Solve skips the queue, and the studies share the
rest equally.

**Architecture:** A Qt-free `longhaul/compute.py` holds a `ComputeBudget`
with three pools (local simulators, farm jobs, preparation). Each run holds
a `ComputeClient`, which it carries on its `Tech` revision. Every simulator
deck, farm job and preparation block takes a slot through that client.
The GUI's `JobCoordinator` gets one slot per mode, and the footer shows
every running job.

**Tech Stack:** Python 3.14+, threading, PyQt6 6.9, pytest + pytest-qt (offscreen).

**Spec:** `docs/superpowers/specs/2026-12-12-shared-compute-budget-design.md`

## Global Constraints

- The CLI behaves exactly as today:
  - an unlimited local pool;
  - the farm capped at `max_jobs` for the study;
  - every child at nice 10;
  - the LSF staging semaphore (`_prep_slots`, `cpu_count - 1`) unchanged.
- The GUI budget is local `workers`, farm `max_jobs` (when LSF is enabled),
  preparation `max(1, workers // 2)`, and `study_nice=19`. Solve stays at
  nice 10.
- Probe keys, cache records and golden decks are unchanged: no
  `UPDATE_GOLDEN`.
- No new dependency, and no Qt import in `compute.py`.
- Every run uses `uv run`. Check types with `uv run ty check`: no new
  findings. `uv run ruff check` must be clean on touched lines.
- Indent with spaces, never tabs.
- The full suite stays within 2-3 min on the 12 xdist workers. Tests
  synchronise on events and conditions, never on sleeps longer than a poll.
- **Do not commit.** Leave every change in the working tree; the user
  commits.

## Review Focus

1. **A superseded solve's client.** Its worker finishes after the next
   solve owns the slot, so `release` refuses it. Its client must still be
   closed, with no leak warning. Task 4 owns the test.
2. **Two tabs starting runs at the same moment.** `for_run`/`begin_run`
   must not interleave the backend identity refresh. Task 2 owns the test.
3. **Closing the window while a study waits for a slot behind a solve.**
   The close must not hang. Task 5 owns the test.
4. **LSF enabled.** Solve must still never touch the farm pool, and a
   farm study's footer count must show farm jobs. Task 3 and Task 5 own the
   tests.
5. **A failed simulator inside a slot.** `SimulationFailed`, a timeout or a
   cancel must release the slot. Task 1 covers it generically; Task 3 adds
   it for `LocalExecutor`.

---

### Task 1: The budget (`compute.py`) and the child nice level

**Files:**
- Create: `src/longhaul/compute.py`
- Modify: `src/longhaul/ngspice.py` (`_lower_priority`, `run_tool` ~L134-220)
- Test: `tests/test_compute.py`

**Interfaces:**
- Produces, in `longhaul/compute.py`:
  - `LOCAL, FARM, PREPARATION = "local", "farm", "preparation"`
  - `DEFAULT_NICE = 10`
  - `class ComputeBudget`:
    - `__init__(self, *, local: int | None = None, farm: int | None = None, preparation: int | None = None, study_nice: int | None = None)`.
      `None` is an unlimited capacity.
    - `client(self, name: str, *, interactive: bool) -> ComputeClient`
    - `default_client` (property): one non-interactive client named
      `"default"`, created lazily.
    - `capacity(self, pool: str) -> int | None`
    - `in_use(self, pool: str) -> int`
  - `class ComputeClient`: attributes `name: str`, `interactive: bool`,
    `nice: int`; methods
    `slot(self, pool: str, cancel: CancelToken | None = None) -> AbstractContextManager[None]`,
    `held(self, pool: str) -> int`, `close(self) -> None`.
  - `def window_budget(workers: int, max_jobs: int | None) -> ComputeBudget`
    returns local=`workers`, farm=`max_jobs`,
    preparation=`max(1, workers // 2)`, study_nice=19.
- Produces, in `longhaul/ngspice.py`:
  `def child_nice(level: int) -> AbstractContextManager[None]`, a
  thread-local override. `_lower_priority` renices to the current
  thread's level, 10 when no override is active.

Grant rule, per pool, under one `threading.Condition`:

- An interactive request is granted at once, even over capacity.
- A study request is granted when `in_use < capacity` (or the capacity is
  None) and it is first in the order `(held_in_pool, seq)` among the waiting
  study requests of that pool. `seq` is a global arrival counter.
- Waiters use `wait(timeout=0.05)` and check `cancel` on every wake: a fired
  cancel raises `Cancelled` and takes no slot.
- Entering a slot also enters `child_nice(client.nice)`.
- `client.nice` is 10 when the client is interactive or `study_nice` is None,
  else `study_nice`.
- `close()` with slots still held logs a warning through
  `longhaul.logging_setup.logger` and releases them.

- [ ] **Step 1: Write the failing tests** in `tests/test_compute.py`, using
  threads and `threading.Event`, no sleeps beyond 0.05 s polls:
  - `test_an_interactive_client_is_granted_over_capacity`: capacity 1.
    The study holds 1, then the interactive enters → `in_use(LOCAL) == 2`.
  - `test_a_study_waits_while_the_pool_is_full`: capacity 2. The
    interactive holds 2, and the study's `slot` stays blocked. When the
    interactive releases one, the study is granted, and `in_use` is back
    at 2.
  - `test_studies_converge_to_an_equal_split`: capacity 4. Study A holds 3,
    and A and B each queue 3 more requests. As A releases one at a time,
    grants go to B until `held` is A=2, B=2.
  - `test_a_study_that_needs_little_leaves_the_rest`: capacity 4, B wants 1
    → A holds 3, B 1.
  - `test_a_cancelled_wait_raises_without_taking_a_slot`: the
    `Cancelled` arrives within 0.5 s, and `held == 0`.
  - `test_a_slot_is_released_when_the_block_raises`
  - `test_closing_a_client_that_holds_slots_releases_and_warns` (caplog).
  - `test_unlimited_capacity_never_waits`
  - `test_window_budget_values`: `window_budget(24, 40)` → capacities
    24/40/12, nice 19 for a study and 10 for an interactive client.
    `window_budget(1, None)` → preparation 1, farm None.
  - `test_a_slot_sets_the_child_nice_level`: inside a study slot of a
    `study_nice=19` budget, a monkeypatched `os.setpriority` called from
    `_lower_priority` gets 19; outside any slot it gets 10.

- [ ] **Step 2: Run** `uv run python -m pytest -q -n0 tests/test_compute.py`.
  Expected: fail (no module).

- [ ] **Step 3: Implement** `compute.py`, and `child_nice` plus the
  thread-local level in `ngspice.py`. `_lower_priority` keeps its two
  `setpriority` attempts (process group, then process) with the level in
  place of 10. Update its docstring.

- [ ] **Step 4: Run** the Task 1 tests, and `tests/test_ngspice.py` if it
  exists. Expected: pass.

### Task 2: The budget on `Tech`, run clients, preparation through the client

**Files:**
- Modify: `src/longhaul/tech.py`:
  - remove `PreparationSlots` (~L55-80);
  - `Tech.__post_init__`, `for_run`, `begin_run` (~L105-175).
- Modify: `src/longhaul/solve.py` (~L505-515, the preparation hold)
- Test: `tests/test_tech.py` (replace
  `test_a_tech_prepares_on_half_its_workers`), `tests/test_solve.py` (~L1129)

**Interfaces:**
- Consumes: Task 1.
- Produces on `Tech`:
  - `compute: ComputeBudget`, set in `__post_init__` to
    `ComputeBudget(preparation=max(1, workers // 2), farm=<execution_lsf.max_jobs if LSF enabled else None>)`.
    That is the CLI default: local unlimited, `study_nice` None.
  - `compute_client: ComputeClient | None = None` (init=False).
  - `def client(self) -> ComputeClient`: `compute_client` or
    `compute.default_client`.
  - `for_run(self, cancel=None, client: ComputeClient | None = None) -> Tech`.
    It shares `compute` (in place of `preparation`), sets
    `revision.compute_client = client`, and serializes `begin_run` with a
    lock shared by all copies (like `_libraries_lock`).
  - `tech.preparation` is removed. solve.py holds
    `tech.client().slot(PREPARATION, cancel)` when `tech` has a `client`
    attribute, else a `nullcontext()`, as for stand-ins today.

- [ ] **Step 1: Write the failing tests:**
  - `test_a_tech_prepares_on_half_its_workers` becomes: the parametrized
    `tech.compute.capacity(PREPARATION) == slots`, and
    `tech.compute.capacity(LOCAL) is None`.
  - `test_for_run_shares_the_budget_and_carries_the_client`: the revision's
    `compute` is the original's, and `revision.client()` is the client
    passed in. With none passed, it is `compute.default_client`.
  - `test_concurrent_for_run_does_not_interleave_identity_refresh`: a fake
    transient backend with `requires_tools=True` whose `refresh_identity`
    records overlap with a counter and an Event. Two threads call `for_run`.
    Assert the maximum concurrency is 1.
  - Keep `test_a_solve_waiting_for_a_preparation_slot_can_be_cancelled`
    passing, adapted to fill the preparation pool through a study client.
  - `test_a_solve_skips_the_preparation_queue`: the preparation pool is
    full with study holds. A solve whose tech carries an interactive client
    still prepares (it completes with a stub simulate).

- [ ] **Step 2: Run** the new tests. Expected: fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `tests/test_tech.py tests/test_solve.py`. Expected: pass.

### Task 3: Executors take slots; `max_jobs` is the budget's farm pool

**Files:**
- Modify: `src/longhaul/execution.py` (`LocalExecutor`, `_lsf_executor`, `study_executor`)
- Modify: `src/longhaul/probe.py` (~L583: `LocalExecutor` construction)
- Modify: `src/longhaul/lsf.py` (~L360-402: `_slots` → farm slot via the client)
- Modify: the docs of `execution.lsf.max_jobs` in `src/longhaul/config.py:88`
  and the README's LSF section: the cap is for the window in the GUI, split
  between the running studies, and for the study in the CLI.
- Test: `tests/test_execution.py`, `tests/test_lsf.py`

**Interfaces:**
- Consumes: Task 1, and `Tech.client()` from Task 2.
- Produces:
  - `LocalExecutor(backend, retries=6, client: ComputeClient | None = None)`.
    Each edge deck runs `backend.run_with_retry` inside
    `client.slot(LOCAL, cancel)`, so retries stay inside the slot. With no
    client there is no slot.
  - `probe.simulate` builds
    `LocalExecutor(tech.transient_backend, client=tech.client())` when
    `tech` has `client`, else as today.
  - `LsfExecutor(..., client: ComputeClient | None = None)`. `run_probe`
    holds `client.slot(FARM, cancel)` around `_run`. With no client it
    builds a private
    `ComputeBudget(farm=settings.max_jobs).client("lsf", interactive=False)`,
    so direct constructions behave as today. `_prep_slots`, `max_jobs` and
    `allows_concurrent_points` are unchanged.
  - `_lsf_executor`/`study_executor` pass `client=tech.client()` when the
    tech has `client`.

- [ ] **Step 1: Write the failing tests:**
  - `test_local_executor_takes_one_slot_per_edge_deck`: a fake backend
    whose `run_with_retry` records `client.held(LOCAL)` → 2 at peak for a
    rise+fall job, and 0 after.
  - `test_local_executor_retries_inside_one_slot`: a fake that raises
    `MeasurementMissing` once, then succeeds. Peak held stays 1 per edge.
  - `test_local_executor_releases_its_slot_when_the_deck_fails`
    (`SimulationFailed`).
  - `test_two_lsf_studies_share_the_farm_cap`: one budget `farm=4`, two
    `LsfExecutor`s with study clients and a fake scheduler that blocks jobs
    on an Event. Submit 4 probes on each. At most 4 jobs are pending or
    running at once, 2 per executor once both are queued.
  - `test_an_lsf_executor_without_a_client_keeps_its_own_cap`: the existing
    `max_jobs` tests still pass unchanged.
  - `test_solve_stays_local_with_lsf_enabled`: `solve` on a tech with LSF
    enabled never calls `study_executor`, and its client's `held(FARM)`
    stays 0. Mirror the existing test that asserts Solve stays local, if one
    exists.

- [ ] **Step 2: Run** the new tests. Expected: fail.
- [ ] **Step 3: Implement**, and update the `max_jobs` docs.
- [ ] **Step 4: Run** `tests/test_execution.py tests/test_lsf.py tests/test_probe*.py tests/test_sweep*.py tests/test_optimize*.py`.
  Expected: pass.

### Task 4: The GUI job model: one slot per mode, a client per job

**Files:**
- Modify: `src/longhaul/gui/jobs.py`
- Modify: `src/longhaul/gui/main_window.py`:
  - construction (~L349, L376);
  - remove the pause logic: `_paused`, `_pause_text`, and the
    study-took-the-slot branch of `_on_jobs_changed` (~L1107-1165);
  - the solve acquire, report and finish paths (~L1235-1290).
- Modify: `src/longhaul/gui/sweep_tab.py` (~L1414),
  `src/longhaul/gui/optimize_tab.py` (~L1325): refusal text only for the
  same mode.
- Test: `tests/test_gui_jobs.py` (new). Update
  `tests/test_gui_sweep.py::test_the_main_tab_pauses_during_a_sweep_and_solves_the_edits_after`
  and `::test_manual_solve_interrupted_by_study_restarts_with_auto_off` to
  the new behavior: the solve keeps running during a sweep. Rename them to
  say so.

**Interfaces:**
- Consumes: Task 1 (`window_budget`, `ComputeClient`), and
  `Tech.for_run(cancel, client=)` from Task 2.
- Produces in `gui/jobs.py`:
  - `Job.client: ComputeClient | None`.
    `Job.technology(tech)` creates it from `tech.compute`: interactive for
    SOLVE, otherwise a study, named by mode. It passes it to
    `for_run(self.token, client=...)` when `tech` has `compute`; stand-ins
    without it behave as today.
  - `Job.finish()` closes the client. It is idempotent, and every worker's
    finished path calls it, owner or not.
  - `JobCoordinator`:
    - `job(mode) -> Job | None`
    - `jobs() -> list[Job]`, in the order SOLVE, SWEEP, OPTIMIZE
    - `busy` (any job)
    - `acquire(mode)`: refused only while `mode` has a job that is not
      interruptible. A new SOLVE supersedes the old one, which is cancelled
      and becomes the predecessor, as today.
    - `owns`, `report`, `cancel` and `release` work by job ID across modes.
    - `close()` cancels every job.
    - `active` is removed; every caller moves to `job(mode)`/`jobs()`.
- `MainWindow.__init__` sets
  `tech.compute = window_budget(tech.workers, farm_max_jobs(tech))` before
  any tab exists. `farm_max_jobs` is in `execution.py`.

- [ ] **Step 1: Write the failing tests** in `tests/test_gui_jobs.py`, using
  the coordinator with stand-in workers:
  - `test_each_mode_has_its_own_slot`: SWEEP, OPTIMIZE and SOLVE all
    acquire. A second SWEEP is refused.
  - `test_a_study_never_cancels_a_solve`: SOLVE acquired, then OPTIMIZE →
    the solve's token is not cancelled.
  - `test_a_new_solve_supersedes_the_old_one`: the old token is cancelled,
    its ID owns nothing, and `predecessor` is set.
  - `test_a_superseded_solves_client_is_closed_when_its_worker_finishes`:
    `finish()` on the superseded job leaves `held == 0` and logs no leak.
  - `test_close_cancels_every_job`.
  - In `tests/test_gui.py` or `test_gui_sweep.py`, with the existing
    fake-backend fixtures: `test_a_solve_runs_and_finishes_during_an_optimize`.
    The optimize is blocked on an Event, a solve is requested, the solve
    reaches a result while the optimize job is still active, and then the
    optimize is released.
- [ ] **Step 2: Run.** Expected: fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `tests/test_gui*.py`. Expected: pass.

### Task 5: The footer, close, and docs

**Files:**
- Modify: `src/longhaul/gui/main_window.py`: `activity_text`,
  `cancel_active_job`, the footer render (~L1118-1150, ~L1362-1376), and
  `closeEvent` (~L1915-1940).
- Modify: `README.md`, the GUI section: the three tabs run at once, Solve
  first, the studies share the rest.
- Test: `tests/test_gui_jobs.py` or `tests/test_gui.py`

**Interfaces:**
- Consumes: Task 4.
- Produces:
  - `MainWindow.activity_text` lists `jobs()` joined by `" | "`. Each item is
    `f"{mode} running · {progress} ({n} sims)"`, with `cancelling…` in place
    of `running` and without the progress while cancelling. `n` is the job
    client's `held(LOCAL) + held(FARM)`; drop the parenthesis when it is
    0 or there is no client. With no jobs the text is `"idle"`.
  - The footer Cancel acts on the job of the front tab's mode, reads
    `f"Cancel {mode}"` (or `"Cancelling…"`), and hides when that mode has
    no job. Find the mode from the mode tab widget's current index. It
    re-renders on tab change.
  - `cancel_active_job` becomes `cancel_front_job`. The solve-specific
    state resets apply only when the front mode is SOLVE.
- The activity line must refresh as slot counts change: the existing
  progress ticks are enough, so no extra timer.

- [ ] **Step 1: Write the failing tests:**
  - `test_the_activity_line_lists_every_running_job`: solve and optimize
    active with progress → both appear, solve first.
  - `test_the_footer_cancel_targets_the_front_tab`: with optimize and sweep
    running and the Sweep tab in front, it reads "Cancel sweep", and
    clicking it cancels only the sweep's token. On the Solve tab with no
    solve running, it is hidden.
  - `test_closing_while_a_study_waits_for_a_slot_does_not_hang`. Fill the
    local pool with an interactive hold, so a study's run blocks in
    `slot()`. `close()` the window. Every worker finishes within 5 s;
    use `qtbot.waitUntil`.
  - `test_a_farm_study_counts_farm_jobs`: a client holding FARM slots shows
    them in `(n sims)`.
- [ ] **Step 2: Run.** Expected: fail.
- [ ] **Step 3: Implement**, and update the README.
- [ ] **Step 4: Run** the full suite:
  `uv run python -m pytest -q`. Expected: all pass, within the runtime
  budget. Also run `uv run ty check` on the touched files (no new findings)
  and `uv run ruff check` on them (clean on touched lines).

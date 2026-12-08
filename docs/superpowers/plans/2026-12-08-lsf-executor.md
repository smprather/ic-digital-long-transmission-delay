# Optional LSF Executor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let Sweep and Optimize run probe simulation through an optional LSF executor while every other operation stays local.

**Architecture:** The uncached-probe boundary in `probe.py` gains a `ProbeExecutor` seam. `execution.py` defines the seam, the local executor (today's behavior), and the per-study selection helper. `lsf.py` implements the scheduler client and the LSF executor (request/response handoff on a shared filesystem). `farm_worker.py` runs one request on a worker host. Sweep and Optimize select the executor; Solve never does.

**Tech Stack:** Python 3.14, dataclasses, `subprocess` through `longhaul.ngspice.run_tool`, pytest.

**Spec:** GitHub issue #6 (implementation spec for #5), copied into this plan's constraints.

## Global Constraints

- `[execution.lsf]` is independent of simulator configuration; absent or `enabled = false` leaves all work local.
- Only Sweep and Optimize select the executor. Standalone Solve and the GUI Solve tab stay local. Nested solves inherit the study's executor. No process-wide scheduler override.
- Check, GUI startup and draft planning must not require LSF; nothing calls `bsub` until a probe is actually admitted.
- The coordinator keeps cache lookup, in-flight key deduplication, probe-budget admission, measurement validation and result publication.
- A farm error is not an electrical failure: it surfaces as a probe/solve failure, never as `cannot_meet`.
- Scheduler metadata is provenance only: it never enters the probe cache key or the published numerical record.
- No pickled application objects and no wholesale environment forwarding; job specs and logs never contain environment values.
- One job per probe initially, both edges in the job, with the existing stop-time retry behavior.
- `span[hosts=1]` when the worker runs both edges on one host; `rusage[mem=...]` reservation is separate from an optional enforced limit.
- Cancel only jobs owned by the current study, including on timeout and cancellation.
- Ordinary CI runs without scheduler binaries or a farm account.

## Review Focus

- A configured-but-disabled table must behave exactly like an absent one (no submission, no LSF binary lookup).
- A `DONE` job with a missing/malformed response must fail the probe, not publish a partial result.
- A transient `bjobs` error must be retried, not treated as job failure.
- A timeout or cancel must `bkill` only this study's job and must not leak a semaphore slot.
- Concurrent duplicate probes must still share one admission and one farm job.

---

### Task 1: LSF settings in the config

**Files:**
- Modify: `src/longhaul/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `LsfSettings` frozen dataclass with fields `enabled: bool`, `queue: str`, `project: str | None`, `work_dir: Path`, `max_jobs: int`, `memory_mb: int`, `timeout_s: float`, `slots: int`, `memory_limit_mb: int | None`, `poll_interval_s: float`, `grace_s: float`, `env: tuple[str, ...]`.
- Produces: `Config.execution_lsf: LsfSettings | None` (`None` when the table is absent).

- [ ] **Step 1: Write failing tests** in `tests/test_config.py`:
  - appending the spec's example `[execution.lsf]` table to a config copy parses every field;
  - an absent table gives `cfg.execution_lsf is None`;
  - `enabled = false` still parses (and validates) the table;
  - `max_jobs = 0`, `memory_mb = 0`, `timeout_s = 0`, empty `queue`, bad `env` name and a `work_dir` that is an existing regular file each raise `ConfigError` naming the key.
- [ ] **Step 2: Run them and confirm they fail** (`LsfSettings` does not exist).
- [ ] **Step 3: Implement** `LsfSettings`, `_lsf_settings(root, base)` (removeable table: absent returns `None`) and the `Config` field. Resolve `work_dir` with `_asset`. Validate counts and env names. Do **not** add any of it to `_config_settings` / `technology_revision`.
- [ ] **Step 4: Run** `pytest tests/test_config.py -q` and confirm green.
- [ ] **Step 5: Commit** `feat: parse optional LSF execution settings`.

### Task 2: The probe executor seam and the local executor

**Files:**
- Create: `src/longhaul/execution.py`
- Modify: `src/longhaul/probe.py`
- Test: `tests/test_execution.py`, `tests/test_probe.py`

**Interfaces:**
- Produces in `execution.py`:
  - `ProbeJob(key: str, make_deck: Callable[[str, float | None], Deck], retries: int, backend_identity: str, ngspice_identity: str, timeout_s: float | None)`;
  - `EdgeOutcome(deck: Deck, output: SimulationOutput)`;
  - `FarmStats(job_id: str, submit_name: str, queue_wait_s: float, runtime_s: float, transfer_s: float)`;
  - `ProbeOutcome(edges: dict[str, EdgeOutcome], farm: FarmStats | None = None)`;
  - `ProbeExecutor` protocol with `run_probe(job, work_dir, *, progress=None, cancel=None) -> ProbeOutcome` and `close()`;
  - `LocalExecutor(backend: TransientSimBackend, retries: int = 6)`.
- Consumes: `TransientSimBackend.run_with_retry` and `SimulationOutput`.

- [ ] **Step 1: Write failing tests** in `tests/test_execution.py`:
  - `LocalExecutor` runs both edges (two threads) and returns the successful attempt deck and output;
  - a retry rebuilds the deck with twice the stop time and the returned deck is the retried one;
  - an edge error is raised as a `SimulationFailed` naming the rise edge when both fail;
  - a cancelled token raises `Cancelled`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement** `execution.py` and refactor `probe._probe` to build a `ProbeJob` and call `executor.run_probe`. Keep staging, measurement validation, energy, decimation and publication in `probe.py`. Add `executor: ProbeExecutor | None = None` to `simulate`; when it is `None`, use `LocalExecutor(tech.transient_backend)`. Add `progress: Callable[[str], None] | None = None` too.
- [ ] **Step 4:** Add a probe test that farm provenance (`ProbeOutcome.farm`) lands in the `probes.jsonl` record only, not in `ProbeResult` or the probe key.
- [ ] **Step 5: Run** `pytest tests/test_execution.py tests/test_probe.py -q`.
- [ ] **Step 6: Commit** `refactor: add a probe executor seam with the local executor as default`.

### Task 3: Study-scoped selection and plumbing

**Files:**
- Modify: `src/longhaul/execution.py`, `src/longhaul/solve.py`, `src/longhaul/sweep.py`, `src/longhaul/optimize.py`
- Test: `tests/test_study.py`, `tests/test_optimize_search.py`

**Interfaces:**
- Produces: `study_executor(tech) -> ProbeExecutor | None` in `execution.py` (returns `None` unless `tech.cfg.execution_lsf` exists and is enabled; otherwise an `LsfExecutor`, imported lazily to avoid a cycle).
- `solve(..., executor: ProbeExecutor | None = None)` forwards `executor` and `progress` to `simulate` only when an executor is set.
- `run_sweep(..., executor=None)`, `run_wave(..., executor=None)`, `search(..., executor=None)`.

- [ ] **Step 1: Write failing tests**:
  - `study_executor` returns `None` for absent/disabled settings and an executor for enabled settings (monkeypatch the LSF constructor);
  - `run_sweep` passes the study executor to `solve_fn` when the config enables it, and passes nothing when disabled;
  - `search` passes it into `run_wave` (drive one seed wave with a fake `solve_fn` and assert it received `executor=...`);
  - calling `solve(...)` directly never constructs one (monkeypatch `study_executor` to raise).
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement** the plumbing. Create the executor inside `run_sweep`/`search` only when the caller passed none, and close it in a `finally` only if it was created there. Pass `executor`/`progress` as keyword extras only when non-`None`, so existing injected fakes keep their signatures.
- [ ] **Step 4: Run** the study/optimize/sweep/solve suites.
- [ ] **Step 5: Commit** `feat: scope executor selection to Sweep and Optimize`.

### Task 4: Scheduler seam and LSF command construction

**Files:**
- Create: `src/longhaul/lsf.py`
- Test: `tests/test_lsf.py`

**Interfaces:**
- Produces: `JobSpec(name, command: tuple[str, ...], queue, project, slots, memory_mb, memory_limit_mb, wall_minutes, log_path, cwd, env_names)`;
- `JobStatus` constant names `pending/running/done/failed/gone/unknown`;
- `Scheduler` protocol `submit(spec) -> str`, `status(job_id) -> tuple[str, str]` (status, name), `cancel(job_id) -> None`, `find(name) -> str | None`;
- `LsfScheduler(runner=run_tool)`.

- [ ] **Step 1: Write failing tests** with a recording fake runner:
  - `submit` builds exactly `bsub -q Q -P P -J name -n 2 -R "span[hosts=1] rusage[mem=1024]" -M 1024 -W 15 -o log -e log /bin/sh script` (project/limit omitted when unset) and parses `Job <123> is submitted to queue <q>.`;
  - `status` parses `123 name PEND/RUN/DONE/EXIT`; a "not found" answer maps to `gone`;
  - `cancel` calls `bkill 123`;
  - `find` uses `bjobs -J name`.
- [ ] **Step 2: Run and confirm failure.**
- [ ] **Step 3: Implement** with `run_tool` and bounded call timeouts. Keep all parsing in small pure functions.
- [ ] **Step 4: Run** `pytest tests/test_lsf.py -q`.
- [ ] **Step 5: Commit** `feat: add an LSF scheduler client behind a scheduler seam`.

### Task 5: The LSF executor lifecycle

**Files:**
- Modify: `src/longhaul/lsf.py`
- Test: `tests/test_lsf.py`

**Interfaces:**
- Produces: `LsfExecutor(settings, *, ngspice_id, backend_identity, scheduler=None, study_id=None, sleep=time.sleep, clock=time.monotonic)` implementing `ProbeExecutor`.
- Job directory layout: `<work_dir>/<submit_name>/request.json`, `job.sh`, `scheduler.log`, `inputs/root/<absolute path>`, `result/`.

- [ ] **Step 1: Write failing tests** with a `FakeScheduler` (scripted status sequences, records submissions/cancels):
  - PEND → RUN → DONE with a response publishes `ProbeOutcome` and reports queue/runtime/transfer times;
  - `max_jobs` caps concurrent jobs (four threads, cap two, fake scheduler tracks the high-water mark);
  - cancel kills only the owned job (another study's name is never passed to `bkill`) and raises `Cancelled`;
  - a job past `timeout_s` is killed and raises `SimulationFailed` (not `cannot_meet`);
  - one transient `status` exception is retried, not fatal;
  - `DONE` without a response fails after `grace_s`;
  - a response with the wrong key/backend/ngspice identity is rejected and no artifacts are copied.
- [ ] **Step 2: Run and confirm failure.**
- [ ] **Step 3: Implement** submission, ownership checks, polling, deadline, cancel, response validation, artifact copy-back and semaphore release in `finally`. Precompute retry decks from `job.make_deck`.
- [ ] **Step 4: Run** `pytest tests/test_lsf.py -q`.
- [ ] **Step 5: Commit** `feat: run probes through an LSF executor`.

### Task 6: The farm worker

**Files:**
- Create: `src/longhaul/farm_worker.py`
- Test: `tests/test_farm_worker.py`

**Interfaces:**
- Produces: `run_request(request_path: Path, response_path: Path, *, run_deck_fn=run_deck) -> int` and `main(argv=None) -> int`.
- Request version 1: `{version, key, backend, ngspice, edges: [{edge, attempts: [{text, n_stages, tstop_s, names, derate, tran_step_ps, sha256}]}]}`.
- Response version 1: `{version, key, backend, ngspice, edges: {edge: {attempt, tstop_s, deck_sha256, values, runs, seconds}}}`.

- [ ] **Step 1: Write failing tests**:
  - a request whose first attempt misses a measurement runs the next attempt and reports the retried stop time;
  - the response is written atomically (no partial file on a worker failure);
  - a failed edge writes no response and returns non-zero.
- [ ] **Step 2: Run and confirm failure.**
- [ ] **Step 3: Implement** the worker: run in a host-local temp dir, copy `<edge>.sp`, `<edge>.log`, `<edge>_wave_full.dat` for the final attempt into `result/`, write the response with `os.replace`.
- [ ] **Step 4: Run** `pytest tests/test_farm_worker.py -q`.
- [ ] **Step 5: Commit** `feat: add the LSF farm worker`.

### Task 7: End-to-end farm tests

**Files:**
- Test: `tests/test_lsf.py`, `tests/test_cli.py`, `tests/test_gui.py`, `tests/test_gui_sweep.py`, `tests/test_gui_optimize.py`

**Interfaces:**
- Consumes every earlier interface.

- [ ] **Step 1: Write a `LocalFakeScheduler`** that runs the submitted `/bin/sh job.sh` in a thread, so the real request/worker/response path is exercised without LSF.
- [ ] **Step 2: Parity test**: the same probe through `LocalExecutor` (patched fake deck runner) and through `LsfExecutor` (fake scheduler + the same fake deck runner) yields equal numerical `ProbeResult` fields and one shared cache entry keyed without scheduler metadata.
- [ ] **Step 3: Policy tests**: CLI sweep/optimize submit; CLI solve, GUI Solve tab, Check and GUI startup never do. With the executor enabled, nested solves receive the study executor.
- [ ] **Step 4: Study behavior tests**: duplicate concurrent probes share one farm job; a failed farm probe still charges the budget once; a finished optimizer candidate reaches `on_row` while another is still running.
- [ ] **Step 5: Run** the full non-slow suite `pytest -q -m "not slow"`.
- [ ] **Step 6: Commit** `test: cover farm execution end to end`.

### Task 8: Documentation and final verification

**Files:**
- Modify: `README.md`
- Test: `tests/test_packaging.py` (only if it asserts the module list)

- [ ] **Step 1:** Document the `[execution.lsf]` table, the Sweep/Optimize-only scope, and that CI needs no scheduler.
- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q -m "not slow"` and confirm no regressions from the 1045-test baseline.
- [ ] **Step 3:** Run the linter/formatter the repo uses, if configured (`ruff` is in `.ruff_cache` evidence; check for a tool config).
- [ ] **Step 4: Commit** `docs: describe optional LSF execution`.

# Doctor on emulated hosts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Test `longhaul doctor`'s farm diagnoses end to end on lsf-emulator's new `select` support and emulated execution hosts, and make a job stuck in PEND explain itself.

**Architecture:** The dev dependency moves to the emulator commit with the features. The LSF scheduler client gains a pending-reason query that only the doctor turns on. New slow tests configure a private emulator instance with emulated hosts and hidden paths.

**Tech Stack:** Python, pytest, lsf-emulator at commit 43f3903 (README: "Resource requirements", "Emulated execution hosts").

**Spec:** `docs/superpowers/specs/2026-12-13-doctor-design.md`, plus lsf-emulator issues smprather/lsf-emulator#2 and #3.

## Global Constraints

- `uv run`; ty and ruff add no new findings; spaces only.
- Studies never query pending reasons (no extra `bjobs` load on a real farm); only the doctor does, at most once per 10 s per job.
- Emulated-host tests skip (not fail) when the daemon refuses emulated hosts (no `unshare` or no unprivileged namespaces), like the existing emulator tests skip.
- Every emulator test uses its own `LSF_EMULATOR_ROOT` under tmp_path and stops its daemon after; never touch `~/.lsf-emulator`.
- Memory: `-n 8` at most; slow tests alone. Do not commit.

## Review Focus

- A job that never leaves PEND (unsatisfiable select): the doctor shows the scheduler's pending reason while it waits and in the FAIL line when `timeout_s` runs out, and the job is killed.
- The bkill check with an unsatisfiable select kills a PENDING job and still reports `ok`.
- A hidden `work_dir` on the execution host: FAIL with the work_dir hint, no traceback, nothing left running.
- A hidden PDK: passes with `stage_inputs = true` (staged copies), FAILs with `stage_inputs = false`, and the hint names `stage_inputs`.

---

### Task 1: The dev dependency

**Files:** `pyproject.toml`, `uv.lock`

- [ ] **Step 1:** Replace `"lsf-emulator==0.2.0"` with `"lsf-emulator"` and add `[tool.uv.sources] lsf-emulator = { git = "https://github.com/smprather/lsf-emulator", rev = "43f3903" }` (full SHA from `git -C /home/mylesp/lsf-emulator rev-parse 43f3903`); `uv lock`; `uv sync`.
- [ ] **Step 2:** `.venv/bin/bsub -R 'select[type==X86_64]' -q normal true` against a tmp `LSF_EMULATOR_ROOT` is accepted (stop that daemon after).
- [ ] **Step 3:** The existing slow emulator tests (`tests/test_lsf.py::test_scheduler_client_against_the_real_emulator`, `tests/test_doctor.py::test_doctor_end_to_end_on_the_emulator`) pass, run alone.

### Task 2: The pending reason

**Files:** `src/longhaul/lsf.py`, `src/longhaul/doctor.py`, `README.md` (doctor section, one sentence), tests in `tests/test_lsf.py`, `tests/test_doctor.py`

**Interfaces:**
- Produces: `LsfScheduler.pending_reason(job_id: str, cancel: CancelToken | None = None) -> str | None` — `bjobs -o "pend_reason" -noheader <id>`, stripped; None when empty or the call fails (never raises for a failed call).
- Produces: `LsfExecutor(..., explain_pending: bool = False)`. When true, while the job is PEND the executor asks for the reason at most once per 10 s and emits progress `LSF job N: pending: <reason>` whenever it changes; a deadline reached while PEND names the last reason in the `SimulationFailed` message.

- [ ] **Step 1:** Tests: `test_pending_reason_parses_bjobs` (fake runner), `test_pending_reason_none_on_failure`, `test_executor_explains_pending_once_per_change` (fake scheduler PEND x5 with one reason change, fake clock: two progress lines), `test_studies_do_not_query_pending_reasons` (default executor: no `pending_reason` call), `test_pending_deadline_names_the_reason`, `test_doctor_turns_pending_explanations_on`.
- [ ] **Step 2:** Run; fail. **Step 3:** Implement (the doctor builds its executor with `explain_pending=True`; its FAIL hint for a job that never left PEND: "the job never started: check queue, project and select"). **Step 4:** Run; pass.

### Task 3: End-to-end tests on emulated hosts

**Files:** `tests/test_doctor.py` (slow tests and a fixture that writes `conf/lsb.hosts` and `conf/lsb.queues` into a tmp `LSF_EMULATOR_ROOT`, with queue `normal`, and one emulated host `exec01`, `TYPE=X86_64`, and the test's `HIDDEN_PATHS`)

- [ ] **Step 1:** Slow tests, each a doctor run on a temp copy of `src/longhaul/demo/lsf.toml` (`work_dir` under tmp_path, `timeout_s` small where noted):
  - `test_doctor_emulated_host_runs_elsewhere` — exit 0, `match`, the farm line says `on exec01`.
  - `test_doctor_select_satisfied` — `select = "type==X86_64"`: exit 0, `match`, the `bsub command:` line has `select[type==X86_64]`.
  - `test_doctor_select_unsatisfiable` — `select = "type==SPARC"`, `timeout_s = 20`: exit 1, a `pending:` progress line, the FAIL names the reason, the bkill check is `ok` (killed while pending), no job left in `bjobs`.
  - `test_doctor_hidden_work_dir` — `HIDDEN_PATHS` = `work_dir`: exit 1, FAIL with the work_dir hint, no traceback, no job left.
  - `test_doctor_hidden_pdk_staged_passes` — `HIDDEN_PATHS` = the vendored `ihp-sg13cmos5l` directory, `stage_inputs = true`: exit 0, `match`.
  - `test_doctor_hidden_pdk_unstaged_fails` — same hidden path, `stage_inputs = false`: exit 1, the hint names `stage_inputs`.
- [ ] **Step 2:** Run them alone (`-n 1`); fix what they find in longhaul (not the emulator; report emulator defects instead).
- [ ] **Step 3:** Real run with the emulated-host instance: paste the doctor output for the hidden-PDK pair and the unsatisfiable select in the report.
- [ ] **Step 4:** Full suite `-n 8`; ty and ruff on touched files; report.

# LSF input staging (#16) and the rest of the farm preflight (#15) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a shared-filesystem farm read job inputs in place instead of copying them per job (#16), add an LSF `select` setting, and finish `longhaul doctor`'s farm checks against #15 (the bsub line, the filesystem lag, a bkill round-trip).

**Architecture:** A new `stage_inputs` switch in `[execution.lsf]` picks between today's per-job copies and absolute references to the original files. `JobSpec` construction moves into one helper that the executor and the doctor share, so the doctor shows and submits exactly what a study would. The doctor gains three checks on top of its sample job.

**Tech Stack:** Python, pytest, the lsf-emulator dev dependency.

**Spec:** this plan's Decisions section, against issues #15 and #16; the doctor's spec is `docs/superpowers/specs/2026-12-13-doctor-design.md`.

## Decisions (mine, argued from the issues)

- **#16 option 1 (symlink a staged file's siblings) is not taken.** A symlink resolves on the execution host to the submit host's path, so it helps only when that path is already visible there; in that case not copying at all is simpler and removes the per-job I/O too. Option 2 is taken as `stage_inputs`.
- `stage_inputs = true` stays the default (today's behavior, safe on a farm whose PDK is not shared). `false`: no copies; every file reference in the deck is rewritten to its absolute resolved path and the worker reads the originals, so a model's own includes and companion files resolve beside it. Every input (the config's PDK paths and the longhaul cache directory with its extracted netlists) must then be at the same absolute path on the execution hosts; the doctor's sample job proves it.
- Staging stays limited to files reached through `.include`/`.inc`/`.lib` and `pre_osdi`: the README says so and points a model tree that loads other files at `stage_inputs = false`. Parsing Spectre-language `include` lines (after `simulator lang=spectre`) is not added now.
- `select` (#15 names it; we have none): the expression inside `select[...]`, prepended to the `-R` string: `select[<expr>] span[hosts=1] rusage[mem=...M]`. A value that itself starts with `select[` is refused with a hint.
- Doctor status words stay `ok`/`warn`/`FAIL` (#15 suggested `[PASS]`...).

## Global Constraints

- `uv run`; `ty check` and `ruff` add no new findings; spaces only.
- Probe keys and goldens unchanged (staging is not part of any key).
- Memory: `-n 8` at most; slow tests alone.
- Do not commit.

## Review Focus

- `stage_inputs = false` with a relative reference in the deck text: it resolves against the same base staging uses today, never against the job directory.
- `stage_inputs = false` creates no `inputs/` tree in the job directory.
- The bkill check never leaves a job behind: Ctrl-C or a failure after submit still kills it.
- The bkill check never kills a job it did not submit (the name check the executor already does).
- A `select` with a `]` or a bare `select[` value: refused at config load with the key named.

---

### Task 1: `stage_inputs` and `select`

**Files:**
- Modify: `src/longhaul/config.py` (`LsfSettings.select: str | None = None`, `LsfSettings.stage_inputs: bool = True`, parsed in `_lsf_settings`)
- Modify: `src/longhaul/lsf.py` (`JobSpec.select`, `submit_argv`, new `job_spec`, new `absolute_inputs`, `_prepare_job` honors `stage_inputs`)
- Modify: `README.md` (farm section: the two settings, staging's reach, when to turn it off), `src/longhaul/demo/lsf.toml` (commented `# stage_inputs = true` and `# select = "..."` lines with one-line explanations)
- Test: `tests/test_lsf.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `job_spec(settings: LsfSettings, *, name: str, command: tuple[str, ...], directory: Path, timeout_s: float) -> JobSpec` — the executor's `_run_job` uses it; Task 2's doctor uses it.
- Produces: `absolute_inputs(text: str, base: Path | None = None) -> str` — each `_references` token replaced by its `_resolve`d absolute path (quotes kept), nothing copied or followed.

- [ ] **Step 1:** Tests: `test_select_goes_first_in_the_resource_string` (`-R` is `select[type==X86_64] span[hosts=1] rusage[mem=1024M]` with slots 2); `test_no_select_keeps_today_s_resource_string`; config: `test_select_refuses_a_wrapped_value` and `test_stage_inputs_must_be_a_bool`; `test_absolute_inputs_rewrites_without_copying` (relative `.include`, quoted `.lib` with section, `pre_osdi`: absolute paths, quotes kept, no files created); `test_unstaged_job_has_no_inputs_tree` (fake scheduler, `stage_inputs=False`: request deck text names the original absolute paths, no `inputs/` dir); `test_job_spec_matches_the_executor_s_submission` (fake scheduler records the spec; equals `job_spec(...)` for the same name, directory and timeout).
- [ ] **Step 2:** Run them; they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `tests/test_lsf.py tests/test_config.py tests/test_farm_worker.py tests/test_golden_probe_inputs.py`; pass.

### Task 2: The doctor's remaining farm checks

**Files:**
- Modify: `src/longhaul/doctor.py`
- Modify: `README.md` ("Diagnosing a config": the new lines)
- Test: `tests/test_doctor.py`

**Interfaces:**
- Consumes: `job_spec`, `submit_argv`, `LsfScheduler` (Task 1 / existing).

- [ ] **Step 1:** Tests (fake scheduler, collected `emit`):
  - `test_doctor_shows_the_bsub_command` — a line with the exact `submit_argv` of a `job_spec` for the sample job (the command shown as the job script path or a `<job script>` placeholder; `select` appears when set).
  - `test_doctor_reports_the_staging_mode` — "inputs staged into each job" vs "inputs read in place (stage_inputs = false): ..." with the same-path requirement.
  - `test_sample_line_reports_filesystem_lag` — "response visible X s after DONE"; `test_slow_filesystem_warns` when `transfer_s > grace_s / 2` (hint: raise `grace_s`).
  - `test_bkill_check_kills_its_job` — submits a `sleep 600` job through `job_spec` (name `longhaul-doctor-kill-<hex>`, its log in a temp dir under `work_dir`, removed after), bkills it right after bsub answers, polls until failed/gone/done within `max(30, 3 * poll_interval_s)` s: `ok bkill: job N ended after kill (<state>)`.
  - `test_bkill_check_fails_when_the_job_survives` — FAIL with hint `bkill N by hand; check your LSF permissions`.
  - `test_bkill_check_cancel_still_kills` — Ctrl-C (cancel token) after submit: bkill called, exit 130.
  - The bkill check runs after the sample job, whether or not the sample passed, whenever bsub, bjobs and bkill are all on the PATH.
- [ ] **Step 2:** Run them; they fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** The slow emulator test `test_doctor_end_to_end_on_the_emulator` passes (alone) and now also sees the bkill `ok` line; add a variant with `stage_inputs = false` (exit 0, `match`).
- [ ] **Step 5:** `uv run longhaul doctor --config src/longhaul/demo/lsf.toml` (paste output), and the same with a temp copy of the config setting `stage_inputs = false` (paste output).
- [ ] **Step 6:** Full suite `-n 8`; ty and ruff on touched files; report.

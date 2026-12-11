# Aimed Stage-Count Search Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the Liberty-start scan's 12-wide first batch and its
step-down/bisect with narrow rounds re-aimed from the measured transitions,
cutting total CPU to about a fifth.

**Architecture:** `solve()` keeps the estimate (`stage_seed`). With
`scan_start = "liberty"` it runs a new aimed search: rounds of
`w = min(batch, probe_window)` counts dispatched through `_dispatch`, re-aimed
after each round. `scan_start = "one"` keeps the old ascending scan from N=1.

**Tech Stack:** Python 3.14 via uv, pytest, ty.

**Spec:** `docs/superpowers/specs/2026-12-11-aimed-stage-search-design.md`

## Global Constraints

- Every Python command runs through `uv run`.
- `uv run ty check` reports no diagnostics beyond the current baseline (488).
- Indent with spaces only; never tabs.
- Neither `scan_start` nor `probe_window` enters `run_settings()` or `run_fingerprint()`.
- `scan_start = "one"` behaves exactly as the scan did before commit 82bd03c: probe from N=1 upward, `batch` at a time, with the early stop and the polarity reuse of speculative even probes.
- No git commands that change state (no add, commit, stash, checkout). The orchestrator commits.

## Review Focus

- **Infeasible probes (active routes, low N):** they never pass and give no measurement. The search must gallop past them, not loop. Test: `test_aimed_gallops_past_infeasible_counts`.
- **A curve that never meets the limit:** the search must reach `max_stages` and report cannot_meet in O(log max_stages) rounds. Test: `test_aimed_cannot_meet_gallops_to_max_stages`.
- **Equal measured transitions (flat curve):** the secant has no slope; fall back to the gallop or the bisection, never divide by zero. Covered by the two tests above, whose curves are flat.
- **An inverting cell whose answer is odd:** the polarity fix must still find its even count or restorer with no kept speculative probes. Test: `test_aimed_search_keeps_the_polarity_fix`.
- **Estimate at max_stages or 1:** the round must stay inside 1..max_stages. Tests: `test_aimed_seed_at_one`, `test_aimed_seed_at_max_stages`.

---

### Task 1: `probe_window` and the aimed search

**Files:**
- Modify: `src/longhaul/config.py` (new `probe_window`, beside `scan_start`)
- Modify: `src/longhaul/solve.py` (aimed search; remove the down phase and `_decide`'s `floor`)
- Test: `tests/test_config.py`, `tests/test_solve.py`

**Interfaces:**
- Produces: `Config.probe_window: int = 2`, read from `solve.probe_window`
  (optional int, at least 1, else `ConfigError("config key solve.probe_window
  must be an integer of at least 1, got ...")`). Not in the probe key or
  fingerprint.
- Produces: the aimed search inside `solve()`. Its helper's name and signature
  are the builder's call.

Test curves (ps, at a 0.045 ns limit, `tmp_tech` has `max_stages = 8`):

```python
CURVE_K = {n: 300 / n for n in range(1, 9)}  # transition 300/N ps: answer 7
```

The "seen" assertions compare the set of probed counts, since a round's
counts start together.

- [ ] **Step 1: Write the failing config tests** in `tests/test_config.py`:
  `test_probe_window_defaults_to_2` (no key → `cfg.probe_window == 2`);
  `test_probe_window_reads_an_integer` (`probe_window = 4` → 4);
  `test_probe_window_rejects_zero_and_non_integers` (0, -1, 2.5 and "2" each
  raise `ConfigError` matching `solve.probe_window`).

- [ ] **Step 2: Write the failing solve tests** in `tests/test_solve.py`.
  Replace the down-phase tests from 82bd03c (`test_seed_below_the_answer_scans_up_from_it`
  through `test_infeasible_counts_are_fails_for_the_seeded_scan`) with the
  following. Keep `test_progress_reports_the_estimate` and
  `test_scan_start_one_keeps_todays_scan`. Use `_seeded(monkeypatch, tmp_tech, k)`.
  `batch=2` unless stated, and `fake(CURVE_K)` wrapped by `_recording`.
  - `test_aimed_seed_below_the_answer`: seed 4 → `r.n_stages == 7`,
    `set(seen) == {3, 4, 6, 7}`, `r.start_n == 4`.
  - `test_aimed_seed_at_the_answer`: seed 7 → `set(seen) == {6, 7}`.
  - `test_aimed_seed_above_the_answer`: seed 8 → `set(seen) == {6, 7, 8}`.
  - `test_aimed_one_count_per_round_at_batch_one`: `batch=1`, seed 4 →
    `seen == [4, 7, 6]`.
  - `test_aimed_window_is_capped_by_the_batch`: `probe_window=4` (via
    `replace_tech`), `batch=1`, seed 4 → `seen == [4, 7, 6]`.
  - `test_aimed_window_of_four_hedges_one_above`: `probe_window=4`,
    `batch=4`, seed 7 → `r.n_stages == 7`, `{6, 7} <= set(seen) <= {5, 6, 7, 8}`.
  - `test_aimed_seed_at_one`: curve `{n: 40 for n}` (answer 1), seed 1 →
    `seen == [1]`, `r.n_stages == 1`.
  - `test_aimed_seed_at_max_stages`: seed 8 with curve `{n: 300 / n}` →
    answer 7, every probed count within 1..8.
  - `test_aimed_gallops_past_infeasible_counts`: counts 1–5 infeasible (use
    the module's `_infeasible` helper), 6–8 at 40 ps; seed 2 →
    `r.n_stages == 6`, `set(seen) == {1, 2, 3, 4, 5, 6, 7, 8}` or a subset
    that includes 5 and 6. Assert `len(seen) <= 8`.
  - `test_aimed_cannot_meet_gallops_to_max_stages`: every count 100 ps,
    seed 2 → `r.status == "cannot_meet"`, `8 in seen`, `len(seen) <= 6`.
  - `test_aimed_failure_fails`: count 6 raises `SimulationFailed("boom")`,
    seed 7 → `r.status == "failed"`, `"boom" in r.error`.
  - `test_aimed_cancel`: a probe sets the cancel token → `r.status == "cancelled"`.
  - `test_aimed_budget`: a ledger that refuses the second round →
    `r.status == "budget"`. Follow the existing budget test's ledger.
  - `test_aimed_search_keeps_the_polarity_fix`: an inverting route
    (`inv_route`), curve with an odd answer, `fake_polarity` as the existing
    polarity tests use it → the same `polarity_fix` and `n_stages` that
    `scan_start="one"` gives on the same curve.
  - `test_aimed_search_is_out_of_the_probe_key`: `run_settings()` and
    `run_fingerprint()` are equal for `probe_window` 2 and 4.

- [ ] **Step 3: Run them to verify they fail**

  Run: `uv run pytest tests/test_config.py tests/test_solve.py -q -k "probe_window or aimed"`
  Expected: FAIL (`probe_window` unknown; the old down phase probes other counts).

- [ ] **Step 4: Implement**

  **`config.py`:** `probe_window` as specified, beside `_scan_start`.

  **`solve.py`, the aimed search as the spec's Design section states:**
  width, round composition, bounds, the met and cannot_meet tests, the aim
  (secant in 1/N through the two measured counts nearest the limit, ties to
  the smaller N; one measurement → ⌈m·s/limit⌉; none usable → gallop or
  bisect), clamping, and the "nothing new" fallback.
  - Use `math.ceil(1 / x - 1e-9)` and `math.ceil(m * s / limit - 1e-9)`, so
    an exact 1/N curve lands on its answer.
  - An unusable secant (equal transitions, or x ≤ 0) falls back to the
    gallop or bisection, not to the one-measurement rule.
  - Each round is one `_dispatch(... counts, batch=len(counts),
    stop=<certified now>, ...)`. Reuse the existing `on_probe` and `note`
    (phase "scan").
  - A SimulationFailed in a round → status "failed", with the smallest
    failing count's error and logs (as the down phase did).
  - Pass `inflight={}` to `_fix_polarity` in liberty mode.
  - Remove the down phase and `_decide`'s `floor` parameter. In "one" mode
    the scan is `_dispatch` over `range(1, max_stages + 1)` with today's stop
    and reuse, then `_decide` exactly as before 82bd03c.

- [ ] **Step 5: Run the tests**

  Run: `uv run pytest tests/test_config.py tests/test_solve.py -q`
  Expected: PASS.
  Then run `uv run pytest -q` (full suite) and `uv run ty check` (488).

### Task 2: Docs, configs and a real run

**Files:**
- Modify: `README.md` ("The stage-count search" section)
- Modify: `configs/sg13cmos5l_slow.toml`, `src/longhaul/demo/demo.toml`,
  `src/longhaul/demo/demo-variation.toml`, `src/longhaul/demo/lsf.toml`

**Interfaces:**
- Consumes: `solve.probe_window` (Task 1).

- [ ] **Step 1: README.** Rewrite the search paragraph in plain words:
  - The search starts at the Liberty estimate.
  - Each round probes the candidate count and the one below it (one count
    in the optimizer, and `probe_window` caps the width).
  - The next candidate comes from the measured transitions.
  - Why: probes near and above the answer are the costly ones, and active
    probes cost more as N grows.
  - `probe_window = 4` trades CPU for a shorter wait.
  - `scan_start = "one"` is the old exhaustive scan.

  Keep the `start_n` sentence.

- [ ] **Step 2: Configs.** Under the `scan_start` comment in each of the four
  configs, add:

  ```toml
  # Counts probed per round of the stage count search (at most half the
  # workers). 2 probes a candidate and the count below it; larger windows
  # finish sooner and use more CPU.
  # probe_window = 2
  ```

- [ ] **Step 3: Real run.** Run each of the three measurement sweeps with the
  default config. Report each point's N (it must equal the scan-from-1
  answer), probes and seconds. The sweep files are
  `/tmp/claude-1000/s/432661737460/scratchpad/hit/sweep-{off,opposite,same}.toml`,
  and the config is `/tmp/claude-1000/s/432661737460/scratchpad/hit/lib.toml`.
  Give each its own `--out` under `/tmp/claude-1000/s/432661737460/scratchpad/hit/runs/aim-<mode>`.
  Most probes are cached, so report the CPU from the probe records, not the
  wall time.

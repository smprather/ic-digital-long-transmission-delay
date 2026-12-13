# π per Span and Calibration Implementation Plan

> **For agentic workers:** implement task by task; each task ends with its tests
> green and a report. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** replace `path.max_pi_segment_um` with `path.pi_per_span`, and add a
π-count calibration with a CLI command and a GUI dialog behind a new menu bar.

**Spec:** `docs/superpowers/specs/2026-12-13-pi-per-span-calibration-design.md`

## Global Constraints

- `uv run` for everything; no new ty findings; ruff clean on touched lines; spaces.
- Do not commit. Leave `optimize.toml` alone.
- Memory: 31 GB box; run the suite with `-n 8` at most; slow tests alone.

## Review Focus

- A config still carrying `max_pi_segment_um` fails with the replacement message,
  naming the new key, not a generic unknown-key error.
- An active route with staggered neighbors and shields: every victim span keeps at
  least `pi_per_span` pieces.
- Calibration where one π already meets the target: answer 1, one step per drive.
- Calibration cancelled mid-run: no answer, the dialog/CLI says cancelled, the job
  slot is released.
- Apply to this window: later solves in every tab use the new count; the cache
  keys differ from the old count's.

---

### Task 1: `path.pi_per_span`

**Files:** `src/longhaul/config.py`, `src/longhaul/deck.py`,
`src/longhaul/active_deck.py`, `src/longhaul/cache.py`, the shipped configs
(`src/longhaul/demo/*.toml`, `configs/*.toml`), `README.md`, tests that name
`max_pi_segment_um` (`test_config.py`, `test_convergence.py`,
`test_active_deck.py`), goldens under `tests/golden/`.

**Interfaces:** Produces `Config.pi_per_span: int`.

- [ ] **Step 1: Failing tests.** `test_config.py`: the shipped config reads
  `pi_per_span == 8`; `0`, `-1`, `2.5`, `true` are refused naming
  `path.pi_per_span`; a `[path]` with `max_pi_segment_um` fails with "was replaced
  by path.pi_per_span". `test_deck`: a lumped deck at 3 stages and
  `pi_per_span = 4` has exactly 4 series wire resistors per span.
  `test_active_deck.py`: with stagger 0.5 and a shield, every victim span holds at
  least `pi_per_span` pieces. `test_convergence.py`'s variant becomes
  `{"pi_per_span": 16}` (twice the shipped count).
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement.** Lumped: `m = cfg.pi_per_span`. Active:
  `mesh_positions(..., stage_um / cfg.pi_per_span)`. Cache run settings carry
  `pi_per_span`. Shipped configs: `pi_per_span = 8` with a comment (π segments per
  span; 8 keeps delay and transition within 1% of a fine golden on the demo;
  `longhaul calibrate` measures it). README: replace every
  `max_pi_segment_um` mention, including the formula near "modelled as".
- [ ] **Step 4: Regenerate goldens** (`UPDATE_GOLDEN=1 uv run pytest
  tests/test_golden_probe_inputs.py`); every deck and `run_settings.json` change,
  nothing else under `tests/golden/`.
- [ ] **Step 5: Full suite, slow convergence test alone**
  (`uv run pytest -q -m slow tests/test_convergence.py`). Report
  `pi-task1-report.md`.

### Task 2: calibration core and CLI

**Files:** create `src/longhaul/calibrate.py`, `tests/test_calibrate.py`; modify
`src/longhaul/cli.py`, `README.md`.

**Interfaces:**
- `calibrate_pi(tech, route, max_tran_ns, *, target_pct: float, golden_um: float,
  cancel=None, progress=None, simulate_fn=simulate) -> PiCalibration`
- `PiCalibration` (frozen dataclass): `target_pct`, `golden_um`, `golden_count`,
  `drives: tuple[DriveCalibration, ...]`, `answer: int`, `config_line() -> str`,
  `to_json() -> dict`.
- `DriveCalibration`: `drive`, golden delays/transitions, `steps:
  tuple[PiStep, ...]`, `answer: int`. `PiStep`: `m`, `delay_err_pct`,
  `tran_err_pct`, `passed`.
- `smallest_cell_width_um(catalog) -> float`.

- [ ] **Step 1: Failing tests** with a fake `simulate_fn` whose error is
  `e1 / m**2` (delay) and `t1 / m**2` (transition) against an exact golden:
  - `test_one_pi_meeting_the_target_answers_one` (one step per drive).
  - `test_gallop_then_bisect_finds_the_fewest_pi`: e1 = 6%, target 1% → answer 3
    (1.5% at 2 fails, 0.67% at 3 passes), steps m = 1, 2, 4, 3.
  - `test_transition_error_also_counts`: e1 small, t1 = 17% → answer from the
    transition.
  - `test_the_strongest_drive_is_also_run`: drives run are the route's and the
    family's strongest; answer is the larger.
  - `test_golden_count_caps_the_search`, `test_cancel_stops_without_an_answer`
    (raises the cancel error the rest of the code uses).
  - `test_calibration_uses_one_stage_over_the_full_length` (the fake records
    `n_stages == 1` and `route.length_um`).
  - CLI: `longhaul calibrate --config <demo> --target-pct 5 --json` with the fake
    patched in prints a record with `answer` and `config_line`.
  - One slow real test: demo route at 1000 µm, Metal4, target 1%: answer between
    2 and 8, and the answer's errors are <= 1%.
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement** per spec (period rule for active routes included).
- [ ] **Step 4: README** section "Calibrating the π count".
- [ ] **Step 5: Full suite, ruff, ty.** Report `pi-task2-report.md`.

### Task 3: menu bar and calibration dialog

**Files:** `src/longhaul/gui/main_window.py`, create
`src/longhaul/gui/calibrate_dialog.py`, `src/longhaul/gui/jobs.py`,
tests in `tests/test_gui_calibrate.py`, `README.md`.

**Interfaces:** `CALIBRATE = "calibrate"` job mode (study client);
`MainWindow.open_calibrate_dialog() -> CalibrateDialog`;
`MainWindow.apply_pi_per_span(n: int)`.

- [ ] **Step 1: Failing tests** (fake `calibrate_fn` injected like `solve_fn`):
  - the menu bar has File (Load solve…, Save solve…, Quit), Tools (Calibrate π
    segments…), Help (About longhaul);
  - the dialog is non-modal and reused; golden µm prefilled with the smallest cell
    width; target defaults to 1.0;
  - Start runs a `CALIBRATE` job, the table fills from progress, the answer
    shows; Cancel stops it and releases the slot; a solve runs alongside;
  - Apply to this window sets `pi_per_span` for the Solve, Sweep and Optimize tabs
    and triggers a re-solve; Copy config line puts `pi_per_span = N` on the
    clipboard.
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement**, following the side-routes dialog's style.
- [ ] **Step 4: README** (GUI section: the menu bar and the dialog).
- [ ] **Step 5: Full suite, ruff, ty;** an offscreen screenshot of the dialog after
  a real 1000 µm calibration saved to the scratchpad. Report `pi-task3-report.md`.

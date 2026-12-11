# Side routes, step 3: GUI and files — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every tab carries the neighbor settings through its own files and through Import: Solve gains TOML Save/Load of its full configuration, Sweep and Optimize gain the same Active side geometries checkbox, gear and dialog, Import Solve tab parameters copies the settings as an independent copy, and an active result's waveform tab plots the victim and its neighbors over the measured cycle.

**Architecture:** One new module, `solve_file.py`, owns the Solve file (parse, load, dump), sharing `parse_sides_table`/`dump_sides_table` and Sweep's typed field parsing. The CLI's `solve` and `gui` commands accept it, so active mode also runs from the command line. The Sweep and Optimize tabs each hold their own entered `SideRoutes` and one modeless `SideRoutesDialog(plan=False)`, as the Solve tab does. The waveform tab branches on the probe's `mode`.

**Tech Stack:** Python 3.14 via `uv`, PyQt6, matplotlib, pytest-qt.

**Spec:** `docs/superpowers/specs/2026-12-11-side-routes-design.md` (step 3 of its Delivery section, and its GUI section). Steps 1 and 2 are in `docs/superpowers/plans/2026-12-11-side-routes-step1.md` and `-step2.md`.

## Global Constraints

- Every Python command runs through `uv run`. `uv run ty check`: no new findings; type a heterogeneous dict as `dict[str, Any]` rather than adding `ty: ignore`. `uv run ruff check` clean on touched lines. Spaces, never tabs.
- Do not commit, push or change git state.
- No simulation behavior changes: deck goldens, probe keys and solve results are untouched by this step.
- An entered setting is kept even while the checkbox is off, in every tab and every file; only the route (and so the probe key) collapses an inactive setting to the defaults.
- One parser and one writer for `[sides]`: `sides.parse_sides_table` / `sides.dump_sides_table`.
- A file without `[sides]` loads inactive with the defaults.

## Review Focus

1. Import, then edit the Solve dialog: the Sweep or Optimize tab's settings do not move; and the reverse. (Task 3.)
2. A Solve file whose route the tab cannot show (an unknown layer, say): Load refuses whole, names the field, and leaves every control as it was. A period too short for the ramp is not such a route: it loads, and Solve reports it. (Task 2.)
3. Load a Solve file with `active = false` and entered neighbor settings, then tick the checkbox: the entered settings are the ones simulated. (Task 2.)
4. An active result whose chosen probe is the restorer's or the even fix's: the waveform tab plots that probe's cycle file, never another N's. (Task 4.)
5. An active `cannot_meet` with no feasible count (no probe): the waveform tab shows its blank state, and nothing raises. (Task 4.)

---

### Task 1: The Solve file, and the CLI reading it

**Files:**
- Create: `src/longhaul/solve_file.py`
- Modify: `src/longhaul/cli.py` (`longhaul solve --solve FILE`, `longhaul gui --solve FILE`, the `--set sides` refusal text)
- Modify: `README.md` (CLI section: `--solve`; a short "Solve file" section with the example below)
- Test: `tests/test_solve_file.py` (new), `tests/test_cli.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class SolveFile: values: dict[str, Any]; sides: SideRoutes` — `values` holds any subset of Sweep's `PARAMS` (every route scalar field, `max_tran_ns`, `sigma`), typed by `sweep_spec._coerce`; `sides` is as entered.
  - `parse_solve(doc: dict) -> SolveFile`, `load_solve(path: Path) -> SolveFile` (`PlanError` naming the path for unreadable or invalid TOML, and naming `solve.<key>` or `sides.<key>` for a bad value; an unknown key in `[solve]` is refused), `dump_solve(f: SolveFile) -> str` (every key it holds, `[solve]` then `[sides]`, always both tables).
  - `SolveFile.route(base: RouteInputs) -> RouteInputs`: `base` with every route field the file names replaced and `sides=self.sides` (the route applies `effective()`).
  - CLI: `longhaul solve --solve FILE` starts from `default_route`, applies the file, then `--set` and `--max-tran-ns` on top (both override the file); the file's `sigma` passes to `solve(..., sigma=)`. `--set sides=...` is refused with `sides cannot be set with --set; neighbor settings come from a solve, sweep or optimize file`. A bad file fails before `load_tech`, like a bad sweep file. `longhaul gui --solve FILE` loads it into the Solve tab at startup (before `--sweep`/`--opt`, so their first-open Import sees it).

File shape:

```toml
[solve]
length_um = 5000.0
vth = "std"
family = "buf"
drive = 4
layer = "Metal4"
ground_plane = "Metal3"
over_layer = "TopMetal1"
width_factor = 1.0
spacing_factor = 1.0
cap_multiplier = 1.1
via_cuts = 1
supply_pin_ohms = 50.0
end_load = true
max_tran_ns = 0.5
sigma = 3.0

[sides]
active = false
period_ns = 20.0
left = { mode = "opposite", phase_deg = 0.0, stagger = 0.0 }
right = { mode = "opposite", phase_deg = 0.0, stagger = 0.0 }
```

- [ ] **Step 1: Write the failing tests**

```python
def test_solve_file_round_trip(tmp_path):          # every PARAMS key + active sides: dump, load, equal
def test_inactive_sides_keep_their_entered_values(tmp_path):
def test_a_file_without_sides_loads_inactive(tmp_path):
def test_bad_values_name_their_key(tmp_path):      # drive = "x" -> "solve.drive"; sides.left.mode -> "sides.left.mode"
def test_unknown_solve_keys_are_refused(tmp_path):
def test_route_applies_the_file_over_a_base(pdk):  # unnamed fields keep the base's; sides effective()
# tests/test_cli.py, with the stubbed solver the file already uses:
def test_cli_solve_reads_a_solve_file(...):        # the solved route has the file's layer and active sides
def test_cli_set_overrides_the_solve_file(...):    # --set length_um wins over the file's
def test_cli_refuses_a_bad_solve_file_before_loading_the_tech(...):
def test_set_sides_names_the_solve_file(...):      # the new refusal text
```

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_solve_file.py tests/test_cli.py -q`.
- [ ] **Step 3: Implement.** Reuse `sweep_spec`'s `_coerce`, `_scalar` (or its public equivalents) so a Solve file and a Sweep file type and print a value identically.
- [ ] **Step 4: Run** the Step 2 command and the fast suite.
- [ ] **Step 5: Report** `s3-task1-report.md`, then ping.

---

### Task 2: Solve tab Save and Load

**Files:**
- Modify: `src/longhaul/gui/main_window.py`
- Modify: `src/longhaul/cli.py` (`window.preload(solve=...)`)
- Test: `tests/test_gui.py`

**Interfaces:**
- Consumes: `SolveFile`, `load_solve`, `dump_solve` (Task 1).
- Produces:
  - `MainWindow.solve_file() -> SolveFile`: every route scalar field from `route()`, `max_tran_ns()`, `sigma()`, and the entered settings with the checkbox's `active` (`side_settings()`).
  - `MainWindow.set_solve_file(f: SolveFile) -> None`: builds the route with `f.route(self.route())`, refuses it whole through `_reject_unusable` before any control moves, then sets the controls as `show_route` does, the sigma slider, and the entered settings and checkbox from `f.sides` (entered values even when inactive, unlike `show_route`). Schedules one solve.
  - `save_to(path)`, `load_from(path)`, and two buttons beside Copy JSON: **Save...** and **Load...** (`QFileDialog`, filter `Solve files (*.toml)`, default name `solve.toml`); an error from either goes to the status line, as the Sweep tab does.
  - `MainWindow.preload(solve=None, sweep=None, problem=None)`: a Solve file first.

- [ ] **Step 1: Write the failing tests**

```python
def test_solve_tab_round_trips_its_file(qtbot, gui_tech, tmp_path):
    # set non-default controls, an active dialog setting, sigma 2.5; save_to; reset the
    # window (a fresh window); load_from; solve_file() equals the saved one
def test_loading_keeps_entered_settings_while_inactive(qtbot, gui_tech, tmp_path):   # Review Focus 3
    # file with active = false, left same phase 45: after load the checkbox is off,
    # side_settings().left == Aggressor("same", 45.0, 0.0); ticking it gives that route
def test_a_file_the_tab_cannot_show_changes_nothing(qtbot, gui_tech, tmp_path):     # Review Focus 2
    # layer = "NoSuchLayer": load_from raises RouteError naming layer; every control as before
def test_gui_preloads_a_solve_file(launch, ...):   # the existing launch fixture: --solve file
```

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_gui.py -q -k "solve_file or round_trips or preload or cannot_show or entered"`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_gui.py -q` and the fast suite.
- [ ] **Step 5: Report** `s3-task2-report.md` with a screenshot of the Solve tab's new buttons, then ping.

---

### Task 3: The dialog in Sweep and Optimize, and Import

**Files:**
- Modify: `src/longhaul/gui/sweep_tab.py`, `src/longhaul/gui/optimize_tab.py`
- Modify: `src/longhaul/gui/side_routes.py` (tooltips)
- Test: `tests/test_gui_sweep.py`, `tests/test_gui_optimize.py`, `tests/test_gui_side_routes.py`

**Interfaces:**
- Produces, on both `SweepTab` and `OptimizeTab`:
  - `side_check` (QCheckBox "Active side geometries") and `side_button` (the ⚙ QToolButton, tooltip and accessible name "Side-route settings"), placed directly under the Import Solve tab parameters button; `open_side_dialog() -> SideRoutesDialog` (one modeless `SideRoutesDialog(self, plan=False)` per tab, created on first use); `side_settings() -> SideRoutes` (entered values with `active` from the checkbox).
  - `spec()` / `problem()` return `side_settings()`; `set_spec()` / `set_problem()` set the entered values and the checkbox from the study's `sides` (as entered) without emitting edits.
  - A checkbox toggle or a dialog edit is a draft edit: the Sweep tab calls `_mark_changed()`; the Optimize tab marks its problem changed the way its other inputs do.
  - `copy_from_main()` also copies `self.main.side_settings()` into the tab (entered values and active), replacing the step-1 `values.pop("sides", None)`. `SideRoutes` is frozen, so the copy is independent by construction; the tab's dialog, when open, shows the copied values.
- `SideRoutesDialog` tooltips (exact text):
  - Mode: `What the neighbor wire does: switch with the victim, switch against it, hold low, or act as a grounded shield tied down every shield_tap_um.`
  - Phase lag: `Delay of this neighbor's edges after the victim's, as a fraction of the period: 180° is half a period.`
  - Stagger: `Shift of this neighbor's repeaters toward B, as a fraction of a stage. Polarity is set at A, so in an inverter chain the stretch before a shifted repeater switches with the victim's wire.`
  - Period: `Switching period of the victim and its neighbors. Half of it must exceed the input ramp; a stage count that cannot settle inside a half-period is reported infeasible.`

- [ ] **Step 1: Write the failing tests**

```python
# both tab test files:
def test_the_tab_has_its_own_side_dialog(qtbot, ...):        # no plan view; modeless; reused
def test_spec_carries_the_entered_settings(qtbot, ...):     # checkbox off keeps entered values in spec().sides
def test_loading_a_study_sets_the_dialog(qtbot, ...):       # set_spec/set_problem with active sides -> checkbox, dialog
def test_import_copies_the_solve_settings(qtbot, ...):
def test_edits_after_import_stay_in_their_tab(qtbot, ...):  # Review Focus 1, both directions
def test_a_side_edit_is_a_draft_edit(qtbot, ...):           # Sweep: revision advances; Optimize: marked changed
def test_study_file_round_trip_through_the_tab(qtbot, tmp_path, ...):  # save_to then load_from keeps sides
# test_gui_side_routes.py:
def test_dialog_tooltips(qtbot):                             # the four exact texts
```

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_gui_sweep.py tests/test_gui_optimize.py tests/test_gui_side_routes.py -q`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the Step 2 command, `tests/test_gui.py`, and the fast suite.
- [ ] **Step 5: Report** `s3-task3-report.md` with screenshots of the Sweep and Optimize tabs showing the new row, then ping.

---

### Task 4: The active waveform plot

**Files:**
- Modify: `src/longhaul/gui/main_window.py` (`_draw_waveform` branches on `probe.mode`)
- Test: `tests/test_gui.py`

**Interfaces:**
- Consumes: the probe's `cycle_wave.dat` (columns: time, `v(in)`, victim target, left source, left far end, right source, right far end; step 2 Task 3), `ProbeResult.mode`, `result.route.sides`, `CycleTiming` (step 2 Task 3).
- Produces: for an active probe, one plot of the measured cycle, x from the rise window's start to the fall window's end (ns):
  - victim at A (dashed) and victim end of line (solid) in the first series colour, labelled `victim at A` and `victim end of line`;
  - each driven neighbor's source and far end, labelled `left neighbor at A`, `left neighbor at B` (and right), in their own colours, thinner; a shield side is not drawn (its columns are the constant-zero placeholders);
  - the two windows shaded lightly and labelled `rise window` / `fall window` at the top;
  - each window's delay bracket and threshold lines as the lumped plot draws them, the input crossing found at or after the window's start, the delays from `probe.delay_rise_s` / `delay_fall_s`;
  - lumped probes draw exactly as today.
- A missing or unreadable `cycle_wave.dat`, or no probe, shows the existing blank state.

- [ ] **Step 1: Write the failing tests** with canned `cycle_wave.dat` files written into a fake probe's `run_dir` (as the existing waveform tests build lumped ones):

```python
def test_active_waveform_plots_victim_and_driven_neighbors(qtbot, gui_tech, tmp_path):
    # left opposite, right shield: lines labelled victim at A, victim end of line,
    # left neighbor at A, left neighbor at B; no right-neighbor line; two shaded spans
    # labelled rise window / fall window; x limits equal the measured cycle in ns
def test_active_delay_brackets_start_in_their_windows(qtbot, gui_tech, tmp_path):
    # the canned input crosses 50% in both cycles: each bracket starts at the second
    # cycle's crossing, not the first
def test_the_chosen_probes_cycle_file_is_plotted(qtbot, gui_tech, tmp_path):       # Review Focus 4
def test_no_probe_leaves_the_waveform_blank(qtbot, gui_tech, tmp_path):            # Review Focus 5
```

The step 2 test `test_the_waveform_tab_stays_blank_for_an_active_result` is replaced by these.

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_gui.py -q -k waveform`.
- [ ] **Step 3: Implement.** Read rows with every column (the lumped `_read_wave` keeps exactly three; give the active path its own reader or generalize it without changing what the lumped plot reads).
- [ ] **Step 4: Run** `uv run pytest tests/test_gui.py -q`, then the whole suite `uv run pytest -q`, `uv run ty check`, `uv run ruff check` on touched files.
- [ ] **Step 5: Report** `s3-task4-report.md` with a screenshot of an active result's waveform tab from a real demo solve (Metal4, buf_4, 2000 µm, left opposite, right same, phase 0, 20 ns), then ping.

---

### Task 5: README for the GUI

**Files:**
- Modify: `README.md` (the GUI section)

- [ ] **Step 1: Write** the GUI section's additions: the Solve tab's Save/Load and the Solve file; the Active side geometries checkbox and gear in all three tabs, what each dialog field means (the tooltips' content in prose), the plan view and how to read it (`0.26 µm ≥ 0.18 µm`, `=` on an exact fit, dashed skipped tracks); that settings are fixed study inputs and never swept or searched; Import's independent copy; the active waveform plot; infeasible counts in the progress and the `[sides]` warning; the active energy labels and that a per-edge victim energy can be negative when coupled charge returns to the supply.
- [ ] **Step 2: Check** every option, label and file key named in the section exists in the code (`rg` each one).
- [ ] **Step 3: Report** `s3-task5-report.md`, then ping.

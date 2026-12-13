# Aligned Side Routes Implementation Plan

> **For agentic workers:** implement task by task; each task ends with its tests
> green and a report. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** an opt-in `[sides] timing = "aligned"` mode that triggers every neighbor
and outer-route repeater from a copy of the victim's same-stage input.

**Architecture:** a `timing` field on `SideRoutes`; `build_active_circuit` swaps the
flanking chains' repeater inputs for E-source copies; the side-routes dialog gets a
choice with a tooltip.

**Spec:** `docs/superpowers/specs/2026-12-12-aligned-side-routes-design.md`

## Global Constraints

- `uv run` for everything; no new ty findings; ruff clean on touched lines; spaces.
- Launched decks byte-identical: every golden under `tests/golden/` unchanged.
- Do not commit.

## Review Focus

- A launched route with `timing` absent from an old JSON record or TOML file
  must load and key exactly as before.
- Aligned with one side `static0` or `shield`: that side is untouched.
- Restorer end: the victim stage inputs copied are the victim's own stage ends,
  never the restorer output.
- The GUI: switching back to launched re-enables phase/stagger without losing a
  value the user typed before.

---

### Task 1: model and deck

**Files:** `src/longhaul/sides.py`, `src/longhaul/active_deck.py`,
`src/longhaul/model.py` (or wherever `validate_route` checks sides),
tests in `tests/test_sides.py`, `tests/test_active_deck.py`.

**Interfaces:**
- Produces: `SideRoutes.timing: str` (`TIMINGS = ("launched", "aligned")`,
  `TIMING_LABELS = {"launched": "Launched together", "aligned": "Re-aligned at
  every stage"}` in `sides.py`); `to_json`/`from_json`/`parse_sides_table` carry it.

- [ ] **Step 1: Failing tests.**
  - `test_timing_defaults_to_launched_and_round_trips` (sides): default
    `"launched"`; `from_json` of an old record without `timing` is launched;
    `parse_sides_table({"active": True, "timing": "aligned", ...})` round-trips
    through `to_json`; an unknown timing raises `PlanError` (table) /
    `ValueError` (json).
  - `test_effective_drops_timing_without_a_switching_side`: aligned with both
    sides static0/shield → `effective().timing == "launched"`.
  - `test_aligned_refuses_phase_and_stagger`: aligned with left opposite
    `phase_deg=45` → `RouteError` naming `phase_deg`; with `stagger=0.5` → naming
    `stagger`.
  - `test_aligned_neighbor_repeaters_copy_the_victim_stage_inputs` (deck, 3
    stages, left opposite, right same, end load): `Xl1..Xl3` inputs are `la1..la3`;
    `Ela1` reads `vddn` and `in`, `Ela2`/`Ela3` read `vddn` and the victim's stage
    ends 1 and 2 (the nodes the victim's `X2`/`X3` read); right side `Era{k}` are
    uninverted (`<node> 0`); no `Vlsrc`/`Vrsrc`; waveform signal 2 is `v(la1)`.
  - `test_aligned_stage_ends_keep_the_pin_load`: every neighbor stage end that no
    longer feeds a repeater carries a `Cpin` equal to the cell's `input_cap_f`; the
    outer route likewise (`Cpinlx{k}`), and its end cell is unchanged.
  - `test_launched_decks_are_unchanged`: the golden tests pass untouched.
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement** per spec.
- [ ] **Step 4: Tests, full suite, slow active tests**
  (`uv run pytest -q -m slow tests/test_active_sim.py tests/test_sides.py`), plus one
  real aligned simulation added as a slow test:
  `test_aligned_neighbors_stay_with_the_victim` — 5 mm demo route, both sides
  opposite, aligned: solve succeeds and the neighbor far-end VDD/2 crossings in each
  window are within one victim end-of-line transition of the victim's.
  Report `aligned-task1-report.md`.

### Task 2: GUI, files, README

**Files:** `src/longhaul/gui/side_routes.py` (and the tabs sharing it),
`README.md`, tests in `tests/test_gui*.py`, solve/sweep/optimize file tests if
they pin `[sides]` keys.

- [ ] **Step 1: Failing tests.**
  - `test_the_side_dialog_offers_neighbor_timing`: a "Neighbor timing" choice with
    the two `TIMING_LABELS`, tooltip equal to the spec's exact copy; choosing
    re-aligned sets `side_settings().timing == "aligned"` and disables the phase and
    stagger fields of same/opposite sides; choosing launched again restores the
    values typed before.
  - A solve file with `timing = "aligned"` preloads into the dialog; saving writes
    it back.
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement.** Follow the dialog's existing control and tooltip
  style.
- [ ] **Step 4: README**: in the side-routes section, the timing option, what each
  means (the tooltip's substance), why aligned exists (STA comparison), and the
  phase/stagger restriction.
- [ ] **Step 5: Full suite, ruff, ty.** Report `aligned-task2-report.md`.

# Outer Side Routes Implementation Plan

> **For agentic workers:** implement task by task; each task ends with its tests
> green and a report. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** give each `same`/`opposite` neighbor of an active side route a real outer
route, a copy of the victim chain, so the neighbors are aggressed on both sides
like the victim.

**Architecture:** `build_active_circuit` adds the outer chains to the common mesh;
the cycle waveform grows from 7 to 9 columns; the GUI side panel draws the outer
far ends and their leads.

**Tech Stack:** Python 3.14+, ngspice/Spectre decks, PyQt6 + Matplotlib, pytest.

**Spec:** `docs/superpowers/specs/2026-12-12-outer-side-routes-design.md`

## Global Constraints

- Run everything through `uv run` (never `.venv/bin/python`).
- No new `ty check` findings; ruff clean on touched lines; spaces, never tabs.
- Lumped decks, lumped goldens and `tests/golden/run_settings.json` must not change.
- Do not commit.

## Review Focus

- A staggered neighbor (stagger 0.5): its outer route's repeaters must sit at the
  victim's positions, not the neighbor's.
- One side `opposite`, the other `shield` or `static0`: only one outer route, and
  the other side's outer column is the constant-zero placeholder.
- Restorer end: the outer copy's restorer and fanout must not land on the victim's
  route rail (`vdd_r`) or load rail (`vddl_r`): energy must stay the victim's.
- An old 7-column `cycle_wave.dat` still plots.
- Node names must not collide with existing ones (`ro` is the restorer output).

---

### Task 1: outer routes in the active deck

**Files:**
- Modify: `src/longhaul/active_deck.py` (`build_active_circuit`)
- Test: `tests/test_active_deck.py`
- Regenerate: `tests/golden/deck_active_buf4_n3.sp`, `tests/golden/spectre_active_buf4_n3.sp`

**Interfaces:**
- Produces: the cycle `Circuit.waveform` order `(in, target, l source, l far,
  r source, r far, l outer far, r outer far)`; outer far is `v({side}xw{last})`,
  or `v({side}xfar)` driven by `V{side}xfar {side}xfar 0 0` when the side has no
  outer route.
- Names: outer mesh nodes `{side}xw{j}` (mesh prefix `{side}xw`), repeater tags
  `{side}x{k}` (k = 1..N), stage ends `{side}xp{k}`, end cells tagged `{side}xL`,
  `{side}xR`, `{side}xF` with outputs `{side}xeo` / `{side}xro`.

- [ ] **Step 1: Write the failing tests** (use the file's existing `_circuit`,
  `_cap_sum` helpers; `L = 300.0` as in `test_capacitance_totals`):
  - `test_outer_routes_follow_same_and_opposite_neighbors`: sides
    (`opposite`, `same`) → both outer chains present (an element line containing
    `lxw` and one containing `rxw`); sides (`static0`, `shield`) → no element line
    contains `xw`.
  - `test_an_outer_route_copies_the_victim_chain`: left `Aggressor("opposite",
    stagger=0.5)`, right shield, 3 stages: the outer's first repeater instance
    (tag `lx1`) has input node `in`; its N repeater outputs (via `Ruplx{k}` when
    via_up > 0) reach the mesh nodes at the victim's repeater indices (`{k}*stage`
    positions), not the neighbor's staggered ones; its cells draw from `vddn`.
  - `test_outer_route_copies_the_victim_end`: with an end-load route, an instance
    tagged `lxL` on `vddn`; with a restorer route, `lxR` and `lxF` (fanout `m`)
    on `vddn`, and no outer cell line mentions `vdd_r` or `vddl_r`.
  - `test_capacitance_totals` (update): with left `opposite`, right `shield`:
    `Cgvw` = c_ground·L; `Cglw` = c_ground·L (no coupling term now);
    `Cglxw` = (c_ground + couple_half)·L; `Cllw` = `Clrw` = `Cllxw` =
    couple_half·L, where couple_half = `wire.c_couple_unscaled_f_per_um / 2`.
  - `test_multiplier_scales_only_ground_terms` (extend): `Cllxw` unchanged by the
    cap multiplier.
  - `test_the_cycle_waveform_saves_both_outer_far_ends`: left `opposite`, right
    `shield`: `circuit.waveform[6] == Signal("v", f"lxw{last}")`,
    `circuit.waveform[7] == Signal("v", "rxfar")`, and `Vrxfar rxfar 0 0` is an
    element.

- [ ] **Step 2: Run them; they fail.**
  `uv run pytest tests/test_active_deck.py -q`

- [ ] **Step 3: Implement in `build_active_circuit`.** Per spec: for each side
  whose mode is `same`/`opposite`, a victim-chain copy with
  `repeater_at[f"{side}xw"] = victim_repeaters`, driven from `in`, rail `vddn`,
  the victim's via resistances and resolved end; nodesets as the victim's driver
  and end-cell outputs. In the mesh loop add the outer prefixes; the neighbor's
  ground term drops `couple_half` when it has an outer route, the outer gets
  `c_ground + couple_half`; lateral caps `Cl{side}xw{j}a/b` between the neighbor
  node and the outer node at each piece end. Waveform per Interfaces.

- [ ] **Step 4: Tests pass**, then regenerate only the active goldens:
  `UPDATE_GOLDEN=1 uv run pytest tests/test_golden_probe_inputs.py -k active -q`,
  then `uv run pytest tests/test_golden_probe_inputs.py -q` passes and
  `git diff --stat tests/golden` lists only the two active files.

- [ ] **Step 5: Full suite and slow active tests.**
  `uv run pytest -q -n 12` and `uv run pytest -q -m slow -k "active or side"`
  (report counts and times). Write the report to the scratchpad as
  `outer-task1-report.md`.

### Task 2: the side panel shows the outer routes; README

**Files:**
- Modify: `src/longhaul/gui/main_window.py` (`_read_cycle_wave`,
  `_draw_active_waveform`, `_mark_leads`), `README.md`
- Test: `tests/test_gui.py`

**Interfaces:**
- Consumes: the 9-column cycle file of Task 1.

- [ ] **Step 1: Failing tests** in `tests/test_gui.py`, extending
  `_cycle_wave_text` with an `outer=True` option that appends two columns: left
  outer far end `vin(t - 0.35)` (the victim's polarity, 50 ps behind the victim's
  end) and right outer `0`:
  - `test_the_side_panel_draws_the_outer_route`: the side axes has a line
    labelled `outer left route at B` (gid `trace:lx:B`) and none for the right
    (shield).
  - `test_the_side_panel_names_the_outer_lead`: the side title contains
    `outer left trails by 50 ps` for both windows.
  - The existing 7-column tests still pass unchanged.

- [ ] **Step 2: Run them; they fail.**

- [ ] **Step 3: Implement.** `_read_cycle_wave` accepts rows of 7 or 9 columns (one
  width per file). On a 9-column file, draw each outer far end for a side whose
  mode is `same`/`opposite`: that side's colour, `linestyle="-."`, linewidth 1.0.
  `_mark_leads` adds `outer {side} leads/trails by N ps` after the neighbors,
  marker gid `lead:{side}x:{edge}`.

- [ ] **Step 4: README.** In the active side-routes section, a paragraph: each
  same- or opposite-polarity neighbor gets an outer route beyond it, a copy of the
  victim (stimulus, repeater placement, end), so the neighbor is aggressed on both
  sides like the victim; one pair, coupling stays nearest-neighbor; why (the
  measured leads in the spec). In the waveform paragraph, mention the outer far
  ends in the lower panel.

- [ ] **Step 5: Full suite**, ruff, ty; report as `outer-task2-report.md`.

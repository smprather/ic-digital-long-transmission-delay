# Wire Loading Redesign Implementation Plan

**Goal:** Replace the single cap multiplier with the loading model the user specified:
same-layer neighbors are either simulated (active side routes) or quiet and grounded,
and are never scaled; the layers below and above each have an enable, a density and
a scale; the cap to FOX/substrate is never scaled.

**The user's words (2026-12-14):** "Same layer coupling: enable/disable. if enabled,
the *only* option is active loading, so no need to mention a scale factor (that is
meant to emulate switching aggression, which we exactly have). over route loading:
enable/disable. density config. scale setting. same for under-route with the exception
that cap to FOX should never be scaled (it's not switching, after all)."

**Settled in conversation:**
- There is no isolated wire. Every route is extracted with its two neighbors at its
  own space. "Same-layer off" means the neighbors are there but quiet and grounded:
  the lumped deck, unscaled. On means the active deck with the per-side modes.
- Secondary (outer) routes stay as they are: a same- or opposite-direction neighbor
  gets one (a copy of the victim chain), and a shield or static0 neighbor gets none.
  Do not touch `outer_sides` in `active_deck.py`.
- A space beyond a site table's reach is the backend's to refuse. The existing
  plan-time `rc_precheck` already turns that refusal into a skipped point or candidate.

**Rules:**
- TDD, and `uv run` for everything.
- Spaces only, and no new ty or ruff findings against the base commit.
- Commit as you go.
- Probe keys, decks and the technology revision may change; expect one round of
  cache misses. At scale 1.0, every deck element must equal what the old code gave at
  `cap_multiplier = 1.0`. Golden decks that used a multiplier other than 1.0 change:
  update those deliberately and list them in the report.
- Active-deck tests are slow. Pin new behavior with the lumped path, `wire_model`
  with a fake cap, or the GUI's `fake_solve`.

## Decisions (mine; implement exactly)

1. **Route fields.**
   - In `RouteInputs` (`model.py`), delete `cap_multiplier`. Add
     `below_scale: float = 1.0` and `above_scale: float = 1.0` after `above_density`.
   - `__post_init__` forces `below_scale` to 1.0 when `below_layer == "FOX"`, and
     `above_scale` to 1.0 when `above_layer == "none"`, so a scale on an absent plane
     cannot split a probe key.
   - `validate_route` checks both against their config minimum, as it did for
     `cap_multiplier`.
2. **Config.**
   - Add `[wire.below_scale]` and `[wire.above_scale]`: optional `Range` tables
     (`Config.below_scale`, `Config.above_scale`). An absent table is
     `Range(default=1.0, min=0.0, max=2.0, step=0.05)`. (Amended after the user's note: the scale is an effective Miller factor for switching on the signal routes above/below, so below 1 is same-direction switching.)
   - Delete `Config.cap_multiplier`.
   - A config that still has `[wire.cap_multiplier]` raises `ConfigError`:
     `"wire.cap_multiplier was removed in 0.10.0: same-layer coupling is never scaled
     (Active side routes simulate switching neighbors); [wire.below_scale] and
     [wire.above_scale] scale the caps to the layers below and above. Delete
     [wire.cap_multiplier]."`
   - `cache._config_settings` records the two new ranges in place of the old one.
   - Update `demo.toml`, `demo-variation.toml`, `lsf.toml` and
     `configs/sg13cmos5l_slow.toml`. Each gets both tables, default 1.0, with a
     comment: the factor multiplies only the cap to that layer's stripes, to emulate
     switching on crossing routes; the cap to the substrate and to same-layer
     neighbors is never scaled.
   - Delete `cap_multiplier` from `configs/delay-example.optimize.toml`.
3. **What gets scaled.** One rule, in `wire_from_backend` and `wire_model`:
   - effective ground = `c_below × below_scale + c_above × above_scale + c_sub`;
   - coupling is always as extracted;
   - effective total = effective ground + coupling.
   - In the lumped deck the coupling goes to ground unscaled. In the active deck it
     is lateral, as now.
4. **`WireModel` / `RouteFacts`.**
   - In `WireModel`, delete `cap_multiplier` and `c_couple_unscaled_f_per_um`, and
     add `below_scale`, `above_scale` (default 1.0) and `c_ground_raw_f_per_um`.
   - `c_couple_f_per_um` is as extracted. `c_below/c_above/c_sub_f_per_um` become
     the extracted (raw) values. `c_f_per_um` and `c_ground_f_per_um` are effective.
   - `active_deck.py` and `stage_seed.py` read `c_couple_f_per_um` where they read
     the unscaled field.
   - In `RouteFacts`, replace `cap_multiplier` with `below_scale` and `above_scale`.
     The `*_raw_*` fields come straight from the wire.
   - `probe.unscaled_cap_per_um` becomes `extracted_cap_per_um(wire)`, which returns
     `c_couple + c_ground_raw`.
   - In `cache.py`, the wire digest pops `below_scale` and `above_scale` (along with
     the split fields), since `c_f`/`c_ground` already carry them.
5. **Scales need the split.** A scale other than 1.0 needs the backend's
   under/over/substrate split.
   - Add `scale_refusal(rc: RCPerUm, route: RouteInputs, backend_name: str) ->
     str | None` in `model.py`. When the split is None and either scale ≠ 1, it
     returns `"wire RC: <name>: reports no under/over/substrate split, so
     below_scale and above_scale must be 1"`.
   - `wire_from_backend` raises it as a `ConfigError`.
   - `Tech.rc_refusal(route)` returns it after the precheck, so sweeps and the
     optimizer skip those points with that reason.
6. **Backend API.**
   - Drop `cap_multiplier` from `WireRCBackend.rc_per_um` and from every backend:
     Magic, analytical, `tests/rc_seams_site_backend.py`, `tests/helpers.py`, and
     the test classes with named parameters. Drop it from `_checked_rc`'s call.
   - The analytical backend reports its ground cap as `c_sub_f_per_um` (with
     `c_below = c_above = 0`), since it models no metal planes.
   - In `load_tech`, right after `load_site_wire_backend`, raise `ConfigError` when
     `inspect.signature(backend.rc_per_um)` has a parameter literally named
     `cap_multiplier`: `"wire RC backend <name>: rc_per_um still takes
     cap_multiplier, which was removed in 0.10.0; delete the parameter (longhaul
     scales the plane caps itself)"`. `**kwargs` alone passes.
7. **Study files.**
   - `cap_multiplier` is refused with a `PlanError`, following the `ground_plane`
     precedent. The message reads `"<where>.cap_multiplier was removed in 0.10.0:
     coupling is never scaled; use below_scale and above_scale for the layers below
     and above"`, at each of these places:
     - `solve.cap_multiplier`;
     - a sweep axis `param = "cap_multiplier"`;
     - `sweep.fixed.cap_multiplier`;
     - optimizer `lock`/`fixed`.
   - `below_scale` and `above_scale` join `sweep_spec.NUMERIC`,
     `sweep._RANGE_PARAMS` and `optimize_spec.FIXED_FIELDS`. Their comment there:
     "a larger scale is always more capacitance". They are never free knobs.
   - Sweeping `below_scale` with below FOX, or `above_scale` with above none, is
     refused exactly as density is (`sweep.py:515` and `:590`).
8. **Text.**
   - The deck wire header (`deck._wire_header`) states each scale ≠ 1:
     `x 1.2 on the cap to Metal3 below; x 1.1 on the cap to TopMetal1 above
     (extracted: … fF ground + … fF coupling)`.
   - The RC detail (`outputs._rc_components_detail`): effective values scale only
     under and over. The closing line is either `under x 1.2, over x 1.1; substrate
     and coupling as extracted` or, when both scales are 1, `as extracted`. In an
     active probe, append `; the active deck simulates the neighbors`.
   - Labels are `"below_scale": "Below scale"` and `"above_scale": "Above scale"`.
     Delete `"cap_multiplier"`.
9. **GUI.** All three tabs get the same arrangement, built from shared helpers
   wherever two tabs build the same row.
   - **Sections** (Solve tab; the Optimize tab's Fixed parameters follow the same
     order):
     - **Geometry:** Width, Spacing, Via cuts.
     - **Same layer:** the existing **Active side routes** checkbox and ⚙. Its
       tooltip: "Off: the neighbors are quiet and grounded (the fast lumped deck).
       On: they switch as the side-route settings say."
     - **Below:** a checkbox **Metal below**, then the layer combo on the same row.
       Under it, **Below density** and **Below scale**.
     - **Above:** a checkbox **Metal above**, the combo, **Above density** and
       **Above scale**.
   - **Enable checkboxes:** each one is a view over the existing encoding.
     Unchecked means `FOX`/`none` (or the rules `fox`/`none` in the Optimize and
     Sweep tabs), and it grays the combo, density and scale. The combo then lists
     only metals (or `one_below`/`one_above` and metals). Rechecking restores the
     last metal choice, or the default rule.
     - A backend whose choices hold no metal disables the checkbox, with the
       existing unsupported tooltip.
     - Files keep `FOX`/`none`; nothing new is saved.
   - **Scale sliders:** in the Solve tab and the Optimize tab's Fixed parameters.
     The Sweep tab's prefill ranges read them in place of `cap_slider`. The
     Optimize detail panel's "Cap mult" row goes; the Below/above row shows
     `Metal3 (0.3, ×1.2)`.
   - The Sweep tab's rule combos get the same enable checkboxes.
10. **No automatic all-shield fast path.** Shield matched lumped only for taps no
    longer than a pi section (10 and 50 µm tested). The unchecked box is the fast path.

## Review Focus

1. A site backend still declaring `cap_multiplier` is refused at load, with the
   message from decision 6. Test it with a minimal backend in a temp module.
2. An old config with `[wire.cap_multiplier]` is refused with the message from
   decision 2.
3. A GUI-saved Solve file with `cap_multiplier = 1.1`, an old sweep, and an old
   optimize file are each refused, naming the key and the replacement. Session
   preload shows that error and does not crash: test with `MainWindow` and the
   `fake_tech` fixture.
4. `below_scale = 2.0` on a FOX route is forced to 1.0: the same probe key as 1.0,
   and the effective cap is unchanged. The GUI grays Below scale when Metal below is
   unchecked.
5. A backend that returns no split refuses `below_scale = 1.2` with the decision-5
   reason, as a skipped sweep point and not an exception mid-run.

## Tasks

### Task 1: Core

Covers decisions 1–7, with tests: model, config, backends, decks, cache, study files,
sweep and optimizer.

Tests to write first:
- `test_below_scale_scales_only_the_cap_below`: with a fake split of 10/20/30 aF/µm
  (below/above/sub) and 100 aF/µm coupling, `below_scale = 2`, the wire gives
  `c_ground = 20 + 20 + 30`, `c_couple = 100`, `c_f = 170`.
- `test_above_scale_scales_only_the_cap_above` (the mirror case).
- `test_the_substrate_is_never_scaled`: FOX below, `below_scale = 2`, so the route
  scale reads 1.0 and `c_ground` equals the extracted value.
- `test_lumped_deck_at_scale_one_matches_the_old_multiplier_one`: golden elements.
- Review Focus 1, 2, 3 (file side), 4 (model side) and 5.
- The sweep refusal for scale with FOX/none.

### Task 2: Text

Covers decision 8: the deck header, RC detail and labels, with tests on the strings.

### Task 3: GUI

Covers decision 9, with offscreen tests:
- the checkbox ↔ FOX/none round trip in each tab;
- graying;
- a disabled checkbox for a backend without planes;
- slider values reaching `route()` and the optimize fixed values;
- Review Focus 3 (GUI side) and 4 (GUI side).

### Task 4: Docs

- README: the config reference, the Solve/Optimize/Sweep sections, Side routes ("It
  sits under the cap multiplier" goes), the RC group (Raw/Effective C) and the
  backend API (the `rc_per_um` signature; the analytical split).
- Retake the README screenshots with
  `uv run python -I ~/.cache/longhaul/research/readme-shots/readme_shots.py docs/images`.

## Verification

- Full suite with `-n 8`, plus `-m slow`.
- ty and ruff: no new findings.
- `longhaul demo` runs, and its numbers move only by the removed ×1.1.

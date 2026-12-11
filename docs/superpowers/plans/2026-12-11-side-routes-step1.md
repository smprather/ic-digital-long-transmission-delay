# Side routes, step 1: track snapping and the dialog — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every route's neighbors sit on tech-LEF routing tracks and extraction uses that snapped gap; the neighbor settings exist on the route; the Solve tab has the Active side geometries toggle, a settings dialog and a live plan view the user can try before any active simulation exists.

**Architecture:** One function (`model.track_geometry`) turns a route's layer, width and spacing into track-snapped geometry; `wire_geometry`, extraction, the probe key, the reported results and the plan view all read it. A frozen `SideRoutes` value (new `longhaul/sides.py`) becomes a canonicalised field on `RouteInputs`. The dialog and plan view live in a new `gui/side_routes.py`; `MainWindow` owns the toggle and the settings. Active mode is refused by `validate_route` until step 2.

**Tech Stack:** Python 3.14 via `uv`, PyQt6 (QPainter only), `lef_tools`, pytest + pytest-qt.

**Spec:** `docs/superpowers/specs/2026-12-11-side-routes-design.md` (step 1 of its Delivery section). Read it before starting.

## Global Constraints

- Every Python command runs through `uv run`; never `.venv/bin/python`.
- `uv run ty check`: no new findings. `uv run ruff check` clean on touched lines.
- Indent with spaces, never tabs; keep each file's existing width.
- The GUI runs without a GPU: QPainter only, no OpenGL.
- Do not commit, push or change git state; leave the working tree for review.
- Lumped-mode circuit and multiplier behavior are unchanged; only the gap moves.
- The step-1 refusal text is exactly: `sides: active side geometries are not simulated yet`.

## Review Focus

1. A site LEF layer with no `PITCH` or no `DIRECTION`: a `RouteError` naming the layer; Solve does not run; a Sweep point on that layer is skipped with the reason; the plan view shows the message instead of a drawing. (Task 1, Task 4.)
2. Floating-point noise at an exact fit (demo Metal1 at 1.5× width: 0.42 − 0.24 = 0.18 µm; a pitch 0.3 / width 0.1 / spacing 0.2 layer): must not skip a track, and the label shows `=`. (Task 1, Task 4.)
3. Wires as wide as or wider than the pitch (TopMetal1 at 2× and 3×): `k` must still be the smallest that clears the minimum. (Task 1.)
4. Records written before `sides` existed (`solves.jsonl`, Sweep history): read without error and simply miss. (Task 3.)
5. The dialog open while the layer, width or spacing changes, including to a value that makes the route invalid: no exception, the plan view shows the route error. (Task 5.)

---

### Task 1: Track geometry, extraction at the snapped gap, analytical two-neighbor total

**Files:**
- Modify: `src/longhaul/techlef.py` (`RoutingLayer`, `_routing_layer`)
- Modify: `src/longhaul/model.py` (`TrackGeometry`, `track_geometry`, `wire_geometry`, `validate_route`)
- Modify: `src/longhaul/wire_rc.py` (`AnalyticalWireRCBackend.rc_per_um`, `.identity`)
- Modify: `README.md` (the spacing description: requested minimum gap, snapped to tracks)
- Test: `tests/test_tracks.py` (new), `tests/test_backends.py`, `tests/test_sweep_plan.py`

**Interfaces:**
- Produces:
  - `RoutingLayer` gains fields `direction: str | None`, `pitch_x_um: float | None`, `pitch_y_um: float | None`, `offset_x_um: float | None`, `offset_y_um: float | None`, read from the `lef_tools` layer (a single-value `PITCH` sets both pitches; absent `OFFSET` is `None`).
  - `model.GRID_UM = 1e-6`
  - `@dataclass(frozen=True) class TrackGeometry: layer: str; direction: str; pitch_um: float; offset_um: float | None; width_um: float; min_gap_um: float; tracks: int; gap_um: float` with properties `skipped -> int` (`tracks - 1`) and `exact -> bool` (gap equals the minimum on the grid).
  - `model.track_geometry(stack: LayerStack, route: RouteInputs) -> TrackGeometry`, raising `RouteError` whose text starts with `layer: `.
  - `wire_geometry(stack, route)` keeps its signature; its spacing is `track_geometry(...).gap_um`.

- [ ] **Step 1: Write the failing tests** in `tests/test_tracks.py`, using `route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack), layer=..., width_factor=..., spacing_factor=...)`:

```python
@pytest.mark.parametrize("layer,wf,sf,direction,pitch,tracks,width,min_gap,gap", [
    ("Metal1", 1.0, 1.0, "HORIZONTAL", 0.42, 1, 0.16, 0.18, 0.26),  # #12's sketch
    ("Metal2", 1.0, 1.0, "VERTICAL", 0.48, 1, 0.20, 0.21, 0.28),
    ("Metal1", 1.5, 1.0, "HORIZONTAL", 0.42, 1, 0.24, 0.18, 0.18),  # exact fit
    ("Metal2", 1.5, 1.0, "VERTICAL", 0.48, 2, 0.30, 0.21, 0.66),    # one skipped track
    ("Metal1", 1.0, 1.5, "HORIZONTAL", 0.42, 2, 0.16, 0.27, 0.68),  # spacing skips a track
    ("TopMetal1", 1.0, 1.0, "HORIZONTAL", 3.28, 1, 1.64, 1.64, 1.64),
    ("TopMetal1", 2.0, 1.0, "HORIZONTAL", 3.28, 2, 3.28, 1.64, 3.28),  # width = pitch
    ("TopMetal1", 3.0, 1.0, "HORIZONTAL", 3.28, 2, 4.92, 1.64, 1.64),  # width > pitch
])
def test_track_geometry(pdk, layer, wf, sf, direction, pitch, tracks, width, min_gap, gap): ...
    # assert g.direction == direction, g.tracks == tracks, and pytest.approx for
    # pitch_um, width_um, min_gap_um, gap_um; g.skipped == tracks - 1

def test_exact_fit_is_exact(pdk):            # Metal1 1.5x: g.exact is True; Metal1 1.0x: False
def test_float_noise_does_not_skip_a_track(tmp_path, pdk):
    # LEF: one routing layer M1, DIRECTION HORIZONTAL, PITCH 0.3, WIDTH 0.1, SPACING 0.2
    # (0.3 - 0.1 < 0.2 in floating point): tracks == 1, gap_um == approx(0.2), exact
def test_width_search_crosses_a_track_boundary(pdk):
    # Metal1: width 1.5x -> tracks 1, gap 0.18; width 2.0x -> tracks 2, gap 0.52
def test_wire_geometry_spacing_is_the_snapped_gap(pdk):
    # wire_geometry(pdk.stack, route)[1] == track_geometry(pdk.stack, route).gap_um
def test_missing_pitch_is_a_route_error(tmp_path, pdk):
    # LEF layer M2 with DIRECTION VERTICAL and no PITCH ->
    # pytest.raises(RouteError, match=r"^layer: M2 has no track pitch")
def test_missing_direction_is_a_route_error(tmp_path, pdk):
    # LEF layer M2 with PITCH and no DIRECTION ->
    # pytest.raises(RouteError, match=r"^layer: M2 has no preferred routing direction")
def test_validate_route_reports_missing_track_data(tmp_path, pdk):
    # validate_route(pdk.cfg, pdk.catalog, stack_from_that_lef,
    #                replace(route, layer="M2", ground_plane="FOX", over_layer="none"))
    # raises RouteError matching "layer: M2 has no track pitch"
```

In `tests/test_backends.py`:

```python
def test_extraction_uses_the_snapped_gap(pdk):
    # RecordingWireRCBackend; route Metal1, 1.0x, 1.0x, FOX, none:
    # backend.seen["spacing_um"] == pytest.approx(0.26)   (not the 0.18 minimum)
def test_analytical_backend_reports_both_neighbors(pdk):
    # width 0.2, spacing 0.5, thickness 0.5, eps_air 1.0, cap_multiplier 1.0:
    pair = 8.854e-12 * 1.0 * math.pi / math.log1p(2 * 0.5 / 0.5) * 1e-6
    # rc.c_couple_f_per_um == pytest.approx(2 * pair, rel=1e-12)
    # "neighbors=2" in AnalyticalWireRCBackend().identity
```

In `tests/test_sweep_plan.py`:

```python
def test_sweep_skips_a_layer_without_track_data(pdk):
    # a stack whose Metal1 is dataclasses.replace(layer, pitch_y_um=None);
    # sweep x = layer values ["Metal1", "Metal2"]: the Metal1 point is skipped and
    # its reason contains "Metal1 has no track pitch"; the Metal2 point is planned
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_tracks.py tests/test_backends.py tests/test_sweep_plan.py -q`
Expected: FAIL (`track_geometry` not defined; analytical coupling is one pair; Metal1 point not skipped).

- [ ] **Step 3: Implement**

`track_geometry` in `model.py`. The `k` search runs on integers so floating point cannot skip a track:

```python
P, W, G = (round(x / GRID_UM) for x in (pitch, width, min_gap))
k = max(1, -(-(G + W) // P))          # smallest k >= 1 with k*P - W >= G
gap_um = (k * P - W) * GRID_UM
```

`width = route.width_factor * layer.min_width_um`; `min_gap = route.spacing_factor * layer.min_spacing(width)`. HORIZONTAL uses `pitch_y_um`/`offset_y_um`, VERTICAL uses `pitch_x_um`/`offset_x_um`. Error texts: `f"layer: {name} has no preferred routing direction in the tech LEF"` and `f"layer: {name} has no track pitch across its {direction.lower()} routes in the tech LEF"` (missing, non-finite or not above 0). `validate_route` calls `track_geometry` right after the unknown-layer check. Analytical backend: `c_couple = 2 × pair` (docstring: the total to both same-layer neighbors, each the coplanar pair formula); identity gains `:neighbors=2`. README: the `wire.spacing_factor` description says it sets the minimum gap, and neighbors sit on the nearest LEF track that meets it.

- [ ] **Step 4: Run the tests and the suite**

Run: `uv run pytest tests/test_tracks.py tests/test_backends.py tests/test_sweep_plan.py -q`, then `uv run pytest -m "not slow" -q`, then `uv run pytest -m slow -q`.
Expected: all pass. Update only the tests whose numbers moved because of the gap or the analytical doubling, and list each one in the report with why.

- [ ] **Step 5: Report** in `taskN-report.md` (files changed, test counts for both suites, ty and ruff), then ping.

---

### Task 2: Report the geometry

**Files:**
- Modify: `src/longhaul/solve.py` (`SolveResult.geometry`, set in `solve`, `to_json`)
- Modify: `src/longhaul/cache.py` (`probe_key`)
- Modify: `src/longhaul/outputs.py` (three registry entries)
- Modify: `src/longhaul/cli.py` (`_print_summary`)
- Modify: `src/longhaul/optimize.py` (`CandidateRow`, `_row`), `src/longhaul/optimize_io.py` (columns)
- Test: `tests/test_solve.py`, `tests/test_cache.py`, `tests/test_outputs.py`, `tests/test_cli.py`, `tests/test_optimize_wave.py`, `tests/test_optimize_io.py`, `tests/test_sweep_run.py`

**Interfaces:**
- Consumes: `TrackGeometry`, `track_geometry` (Task 1).
- Produces:
  - `SolveResult.geometry: TrackGeometry | None = None`, set by `solve` right after `validate_route` for every status; `to_json()["geometry"]` is `asdict(geometry)` or `None`.
  - Registry entries, group `"wire"`, unit `"um"`, `display=("um", 1.0)`, deriving from `result.geometry`: `min_gap_um` ("Requested min gap", plottable False), `gap_um` ("Actual gap", plottable True), `track_pitch_um` ("Track pitch", plottable False).
  - `CandidateRow.gap_um: float | None = None`, `CandidateRow.track_pitch_um: float | None = None`.

- [ ] **Step 1: Write the failing tests**

```python
# test_solve.py, with the file's stubbed simulate:
def test_solve_records_track_geometry(...):
    # result.geometry == track_geometry(tech.stack, route) for a met solve and for a
    # cannot_meet one; result.to_json()["geometry"]["gap_um"] == pytest.approx(geometry.gap_um)

# test_cache.py, with fake_tech:
def test_probe_key_covers_the_resolved_geometry(...):
    # same route, two stacks differing only in the route layer's cross pitch
    # (dataclasses.replace on the RoutingLayer): the probe keys differ

# test_outputs.py:
def test_geometry_outputs(...):
    # with result.geometry set: values(result)["gap_um"] == geometry.gap_um, likewise
    # min_gap_um and track_pitch_um; all three None when geometry is None;
    # "gap_um" in plottable_names(); "min_gap_um" and "track_pitch_um" are not;
    # format_output(by_name("gap_um"), 0.26) == "0.260 um"

# test_cli.py:
def test_summary_prints_the_geometry_for_met_and_cannot_meet(...):
    # both statuses print a "geometry:" block with the three labels, e.g.
    # "  Actual gap: 0.260 um"

# test_optimize_wave.py, through the real solve with the file's stubbed simulate:
def test_width_candidates_cross_a_track_boundary(...):
    # Metal1 candidates at width 1.5x and 2.0x: rows' gap_um == (0.18, 0.52) approx,
    # track_pitch_um == 0.42

# test_optimize_io.py:
def test_candidate_columns_carry_the_geometry():
    # "gap_um" and "track_pitch_um" follow "n_stages" in RAW_COLUMNS, CSV_COLUMNS
    # and PARETO_COLUMNS

# test_sweep_run.py, through the real solve with the file's stubbed simulate:
def test_width_sweep_crosses_a_track_boundary(...):
    # Metal1, width_factor values [1.5, 2.0]: points' result.geometry.tracks == (1, 2);
    # the points CSV has a gap_um column with 0.18 and 0.52
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_solve.py tests/test_cache.py tests/test_outputs.py tests/test_cli.py tests/test_optimize_wave.py tests/test_optimize_io.py tests/test_sweep_run.py -q`
Expected: FAIL (no `geometry` attribute, no registry entries, missing columns).

- [ ] **Step 3: Implement**

`probe_key` adds `"geometry": dataclasses.asdict(track_geometry(tech.stack, route))` to the digested dict. `_print_summary` prints the `geometry:` block (the three entries, by registry label and `format_output`) after `status:` for `met` and `cannot_meet`. `_row` reads the two values through `_derive`. The Sweep CSV gains the columns through the registry with no further change.

- [ ] **Step 4: Run the tests and the fast suite**

Run: the Step 2 command, then `uv run pytest -m "not slow" -q`.
Expected: all pass.

- [ ] **Step 5: Report** in `taskN-report.md`, then ping.

---

### Task 3: `SideRoutes` on the route

**Files:**
- Create: `src/longhaul/sides.py`
- Modify: `src/longhaul/model.py` (`RouteInputs.sides`, `__post_init__`, `ROUTE_SCALAR_FIELDS`, `validate_route`)
- Modify: `src/longhaul/cli.py` (`_parse_sets`), `src/longhaul/optimize_spec.py` (`KNOBS`, `LOCKABLE`, `_FIELD_KINDS`), `src/longhaul/sweep.py` (`fixed_defaults`), `src/longhaul/sweep_io.py` and `src/longhaul/optimize_io.py` (route columns), `src/longhaul/gui/sweep_tab.py` (`copy_from_main`)
- Test: `tests/test_sides.py` (new), `tests/test_cli.py`, `tests/test_optimize_spec.py`, `tests/test_sweep_plan.py`, `tests/test_gui_sweep.py`

**Interfaces:**
- Produces (in `longhaul/sides.py`, which imports nothing from `model`):
  - `MODES = ("same", "opposite", "static0", "shield")`
  - `MODE_LABELS = {"same": "Same polarity", "opposite": "Opposite polarity", "static0": "Static 0", "shield": "Grounded shield"}`
  - `@dataclass(frozen=True) class Aggressor: mode: str = "opposite"; phase_deg: float = 0.0; stagger: float = 0.0`
  - `@dataclass(frozen=True) class SideRoutes: active: bool = False; period_ns: float = 20.0; left: Aggressor = Aggressor(); right: Aggressor = Aggressor()` (use `field(default_factory=Aggressor)` if the checker requires it)
  - `SideRoutes.effective(self) -> SideRoutes`: `SideRoutes()` when not active; when active, a shield's phase and stagger and a Static 0's phase are 0.0.
  - `SideRoutes.to_json(self) -> dict` and `SideRoutes.from_json(doc: Mapping | None) -> SideRoutes` (`None` gives `SideRoutes()`; an unknown key, unknown mode or non-number raises `ValueError`).
  - `validate_sides(sides: SideRoutes) -> None`: only when active; `RouteError` texts start with `sides.period_ns:`, `sides.left.mode:`, `sides.left.phase_deg:`, `sides.left.stagger:` (and `right`).
- Produces (in `model.py`): `RouteInputs.sides: SideRoutes = SideRoutes()` as the last field; `__post_init__` replaces it with `self.sides.effective()` (via `object.__setattr__`), so no route carries non-effective settings; `ROUTE_SCALAR_FIELDS: tuple[str, ...]` = every field name but `"sides"`.

- [ ] **Step 1: Write the failing tests** in `tests/test_sides.py`:

```python
def test_defaults():
    s = SideRoutes()
    assert (s.active, s.period_ns) == (False, 20.0)
    assert s.left == s.right == Aggressor("opposite", 0.0, 0.0)

def test_inactive_settings_collapse_to_the_default():
    s = SideRoutes(False, 5.0, Aggressor("same", 90.0, 0.25), Aggressor("shield"))
    assert s.effective() == SideRoutes()

def test_ignored_fields_are_zeroed_when_active():
    s = SideRoutes(True, 10.0, Aggressor("shield", 90.0, 0.3), Aggressor("static0", 45.0, 0.25))
    e = s.effective()
    assert e.left == Aggressor("shield", 0.0, 0.0)
    assert e.right == Aggressor("static0", 0.0, 0.25)
    assert SideRoutes(True, 10.0, Aggressor("same", 90.0, 0.5)).effective().left.phase_deg == 90.0

def test_json_round_trip_and_old_records():
    s = SideRoutes(True, 12.5, Aggressor("same", 180.0, 0.5), Aggressor("static0", 0.0, 0.1))
    assert SideRoutes.from_json(s.to_json()) == s
    assert SideRoutes.from_json(None) == SideRoutes()
    # from_json({"active": True, "bogus": 1}) and a left mode "bogus" raise ValueError

@pytest.mark.parametrize("sides,field", [
    (SideRoutes(True, 0.0), "sides.period_ns"),
    (SideRoutes(True, math.inf), "sides.period_ns"),
    (SideRoutes(True, 20.0, Aggressor("same", 181.0)), "sides.left.phase_deg"),
    (SideRoutes(True, 20.0, Aggressor(), Aggressor("same", 0.0, 0.6)), "sides.right.stagger"),
    (SideRoutes(True, 20.0, Aggressor("bogus")), "sides.left.mode"),
])
def test_validation_names_the_field(sides, field):
    with pytest.raises(RouteError, match=rf"^{re.escape(field)}:"):
        validate_sides(sides)

def test_route_carries_the_effective_value(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes(False, 5.0, Aggressor("same")))
    assert route.sides == SideRoutes()

def test_active_routes_are_refused_until_step_2(pdk):
    route = replace(default_route(...), sides=SideRoutes(active=True))
    with pytest.raises(RouteError, match="^sides: active side geometries are not simulated yet"):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)

def test_sides_is_not_a_scalar_route_field():
    assert "sides" not in ROUTE_SCALAR_FIELDS
    # and not in optimize_spec.KNOBS, LOCKABLE, sweep_io.CSV_COLUMNS, optimize_io.ROUTE_COLUMNS

def test_old_history_records_miss_without_error(tmp_path, ...):
    # a solves.jsonl line whose "route" lacks "sides": SolveHistory loads it and
    # finds nothing for the same route
```

Elsewhere: `test_cli.py` — `_parse_sets(["sides=x"])` raises `RouteError` matching `sides`; `test_sweep_plan.py` — `"sides" not in fixed_defaults(...)` and every planned route has `sides == SideRoutes()`; `test_gui_sweep.py` — Import Solve tab parameters works and adds no `sides` row.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_sides.py tests/test_cli.py tests/test_sweep_plan.py tests/test_gui_sweep.py tests/test_optimize_spec.py -q`
Expected: FAIL (`longhaul.sides` does not exist).

- [ ] **Step 3: Implement**

`validate_route` calls `validate_sides(route.sides)` and then, when active, raises the step-1 refusal (Global Constraints). Each derived field list switches to `ROUTE_SCALAR_FIELDS`. `_parse_sets` refuses `sides` with `"sides cannot be set with --set; neighbor settings come from a sweep or optimize file"`. The Sweep tab's `copy_from_main` drops `sides` from the imported values (step 3 imports it properly).

- [ ] **Step 4: Run the tests, the fast suite and the checkers**

Run: the Step 2 command, then `uv run pytest -m "not slow" -q`, `uv run ty check`, `uv run ruff check`.
Expected: all pass; no new ty findings.

- [ ] **Step 5: Report** in `taskN-report.md`, then ping.

---

### Task 4: The plan view and the side-routes dialog

**Files:**
- Create: `src/longhaul/gui/side_routes.py`
- Test: `tests/test_gui_side_routes.py` (new)

**Interfaces:**
- Consumes: `TrackGeometry`, `track_geometry` (Task 1); `SideRoutes`, `Aggressor`, `MODES`, `MODE_LABELS` (Task 3).
- Produces:
  - `format_um(value: float) -> str`: `f"{round(value, 4):g} µm"` (U+00B5).
  - `@dataclass(frozen=True) class PlanText: gap: str; comparison: str; centerlines: str; width: str`
  - `plan_text(geometry: TrackGeometry) -> PlanText`: `gap = format_um(gap_um)`; `comparison = f"{format_um(gap_um)} {'=' if geometry.exact else '≥'} {format_um(min_gap_um)}"`; `centerlines` = `format_um(tracks × pitch)`, followed by `f" ({tracks} × {format_um(pitch)})"` when `tracks > 1`; `width = f"{format_um(width_um)} wire width"`.
  - `class TrackPlanView(QWidget)`: `set_geometry(geometry: TrackGeometry | None, error: str | None = None) -> None`; `texts() -> tuple[str, ...]` (every string it draws); `track_xs() -> tuple[float, ...]` (drawn centerlines, px, left to right); `wire_rects() -> tuple[QRectF, QRectF, QRectF]` (left, victim, right).
  - `class SideRoutesDialog(QDialog)`: `__init__(self, parent: QWidget | None = None, *, plan: bool = False)`; `changed = pyqtSignal()`; `settings() -> SideRoutes` (as entered, `active=False`; the tab owns the toggle); `set_settings(sides: SideRoutes) -> None` (does not emit `changed`); `plan_view: TrackPlanView | None`; per side `"left"`/`"right"`: `mode_combo[side]`, `phase_spin[side]`, `stagger_spin[side]`; `period_spin`.

Layout: window title "Side routes"; a Left group and a Right group (Mode, Phase lag 0–180 °, Stagger 0–0.5 × stage), then Period (ns), then the plan view when `plan`. Not modal. Phase is enabled for same/opposite; stagger for same/opposite/static0. The plan view, matching #12's sketch: the cross-route axis is horizontal; three wires drawn as vertical strips, each centered on its track at its true width, on the same scale as the pitch; every centerline from −k to +k (skipped ones included) as dashed lines; dimensions: centerline-to-centerline on each side (`centerlines`), wire edge to wire edge on each side (`gap`), the requested clearance marked from each victim edge with the `comparison` label under it, and the victim's width (`width`); captions "Left neighbor", "Victim", "Right neighbor".

- [ ] **Step 1: Write the failing tests**

```python
def test_plan_text_for_the_sketch(pdk):     # Metal1 1.0x, 1.0x
    t = plan_text(track_geometry(pdk.stack, route))
    assert (t.gap, t.comparison, t.centerlines, t.width) == (
        "0.26 µm", "0.26 µm ≥ 0.18 µm", "0.42 µm", "0.16 µm wire width")
def test_plan_text_exact_fit(pdk):          # Metal1 1.5x -> "0.18 µm = 0.18 µm"
def test_plan_text_skipped_track(pdk):      # Metal2 1.5x -> centerlines "0.96 µm (2 × 0.48 µm)"
def test_plan_view_draws_every_track_to_scale(qtbot, pdk):
    # Metal2 1.5x (tracks 2): len(track_xs()) == 5; victim on the middle line;
    # victim rect width / (track_xs()[1] - track_xs()[0]) == approx(0.30 / 0.48, rel=0.02)
    # each neighbor rect centered on track_xs()[0] and track_xs()[4]
    # texts() contains "0.66 µm ≥ 0.21 µm" and "0.66 µm"
def test_plan_view_shows_an_error_instead_of_a_drawing(qtbot):
    # set_geometry(None, "layer: M2 has no track pitch ..."): texts() == (that text,),
    # track_xs() == ()
def test_dialog_is_modeless_and_round_trips(qtbot):
    # not isModal(); set_settings(SideRoutes(False, 12.5, Aggressor("same", 90.0, 0.25),
    # Aggressor("shield"))) then settings() returns the same value; set_settings emits nothing
def test_mode_enables_its_fields(qtbot):
    # left shield: phase and stagger disabled; static0: phase disabled, stagger enabled;
    # same: both enabled
def test_editing_emits_changed(qtbot):
    # changing period_spin or a mode_combo emits changed once per edit
def test_plan_view_only_when_asked(qtbot):
    # SideRoutesDialog().plan_view is None; SideRoutesDialog(plan=True).plan_view is a TrackPlanView
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_gui_side_routes.py -q`
Expected: FAIL (module does not exist).

- [ ] **Step 3: Implement** `gui/side_routes.py` per the Interfaces and layout above. Scale: one px-per-µm factor fits the span from the left neighbor's outer edge to the right neighbor's outer edge into the widget width with margins, shared by wires, tracks and dimensions.

- [ ] **Step 4: Run the tests and the GUI suites**

Run: `uv run pytest tests/test_gui_side_routes.py tests/test_gui.py -q`
Expected: all pass.

- [ ] **Step 5: Report** in `taskN-report.md` with a screenshot of the dialog at Metal1 1.0x and Metal2 1.5x (offscreen `widget.grab().save(...)` into the scratchpad), then ping.

---

### Task 5: The Solve tab's toggle, gear and live plan view

**Files:**
- Modify: `src/longhaul/gui/main_window.py`
- Test: `tests/test_gui.py`

**Interfaces:**
- Consumes: `SideRoutesDialog`, `TrackPlanView` (Task 4); `SideRoutes` (Task 3); `track_geometry` (Task 1).
- Produces on `MainWindow`: `side_check: QCheckBox` ("Active side geometries"); `side_button: QToolButton` (text "⚙", tooltip and accessible name "Side-route settings"); `side_settings() -> SideRoutes` (the dialog's settings with `active` from the checkbox); `open_side_dialog() -> SideRoutesDialog` (creates one `SideRoutesDialog(self, plan=True)` on first use, shows and raises it); `route()` passes `sides=self.side_settings()`.

Placement: one row in the Coupling section, below Cap mult: the checkbox, then the gear. The checkbox and dialog edits schedule a solve like any other input. The plan view refreshes (only while the dialog is visible) when the layer, width or spacing changes and when the dialog opens: `track_geometry(self.tech.stack, self.route())`, or the `RouteError` text in place of the drawing. Refreshing never submits a solve. `show_route` sets the checkbox from `route.sides.active` and, when active, the stored settings from `route.sides`.

- [ ] **Step 1: Write the failing tests** in `tests/test_gui.py`:

```python
def test_side_toggle_reaches_the_route_and_is_refused_for_now(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert w.route().sides == SideRoutes()
    w.side_check.setChecked(True)
    assert w.route().sides.active is True
    qtbot.waitUntil(lambda: "active side geometries are not simulated yet" in w.status_text())
def test_side_dialog_is_modeless_and_reused(qtbot, gui_tech):
    # open_side_dialog() twice returns the same dialog; not isModal(); plan_view not None
def test_plan_view_follows_width_spacing_and_layer(qtbot, gui_tech):
    # default Metal4 1.0x: plan texts contain "0.28 µm ≥ 0.21 µm"
    # width 1.5x: "0.66 µm ≥ 0.21 µm"; spacing 1.5x at width 1.0x: the gap equals
    # track_geometry(w.tech.stack, w.route()).gap_um; layer Metal1: "0.26 µm ≥ 0.18 µm"
def test_dialog_settings_survive_the_toggle(qtbot, gui_tech):
    # set a left mode "same" in the dialog, toggle off: route().sides == SideRoutes();
    # toggle on: route().sides.left.mode == "same"
def test_plan_view_shows_a_route_error(qtbot, gui_tech):
    # an empty length makes route() raise: the plan view's texts() is the error text
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_gui.py -q -k "side or plan_view"`
Expected: FAIL (no `side_check`).

- [ ] **Step 3: Implement** per the Interfaces and placement above.

- [ ] **Step 4: Run the GUI suites, the fast suite and the checkers**

Run: `uv run pytest tests/test_gui.py tests/test_gui_side_routes.py tests/test_gui_sweep.py tests/test_gui_optimize.py -q`, then `uv run pytest -m "not slow" -q`, `uv run ty check`, `uv run ruff check`.
Expected: all pass; no new ty findings.

- [ ] **Step 5: Report** in `taskN-report.md` with a screenshot of the Solve tab with the dialog open, then ping.

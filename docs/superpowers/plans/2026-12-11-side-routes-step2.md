# Side routes, step 2: active simulation — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With Active side geometries on, every probe runs one three-wire transient (victim plus a left and a right aggressor, each independently configured) at the study's period and measures both victim edges from it; a stage count that misses its window is infeasible at that period and the scan moves on. Sweep and Optimize files carry the settings, so the CLI runs active studies, locally or on LSF.

**Architecture:** Step 1 put a canonical `SideRoutes` on `RouteInputs`. This step adds: the multiplier split in the wire model; window-aware, optional measurements in the simulator-neutral measure layer; a new `active_deck.py` that builds the active `Circuit` (both renderers reuse it) and turns its crossing times into the per-edge values the lumped path already produces; named decks through every executor; an active branch in the probe; infeasibility in solve; `[sides]` in the study files.

**Tech Stack:** Python 3.14 via `uv`, ngspice, Spectre (PSF ASCII; rendering and Python evaluation only, no Spectre installed), pytest.

**Spec:** `docs/superpowers/specs/2026-12-11-side-routes-design.md` (step 2 of its Delivery section). Step 1's plan, `docs/superpowers/plans/2026-12-11-side-routes-step1.md`, defines `TrackGeometry`, `track_geometry`, `SideRoutes`, `Aggressor`, `validate_sides` and `ROUTE_SCALAR_FIELDS`.

## Global Constraints

- Every Python command runs through `uv run`. `uv run ty check`: no new findings. `uv run ruff check` clean on touched lines. Spaces, never tabs.
- Do not commit, push or change git state.
- Lumped mode is unchanged: the lumped golden decks (`tests/golden/deck_*.sp`, `spectre_*.sp`) must not change in this step. `tests/golden/run_settings.json` changes once, for `shield_tap_um`.
- ngspice and Spectre parity: both render the same `Circuit`; every measurement is a `Measure`, evaluated by ngspice `meas` lines or by `measure.evaluate`, with the same semantics.
- Infeasible is a result, not an error: no stage count is ever `failed` because a crossing missed its window.
- Active-mode energy is the victim route rail only, leakage included, no subtraction.

## Review Focus

1. A period that fits the ramps but not the route: Solve walks up the stage counts, reports each infeasible count in progress, and ends `cannot_meet` with the `[sides]` warning, or `met` at a larger N. (Task 6, Task 8.)
2. Phase 180° on a switching aggressor: its last edge starts at `t0 + 2T`, the stop time; the PWL must still be strictly increasing, and its edges inside the measured cycle must land where the phase says. (Task 3.)
3. A route shorter than the shield tap interval, and one whose length is an exact multiple of it (a tap coincides with B): taps at A and B only, and no duplicate mesh position. (Task 3.)
4. Stagger 0.5 with N = 1: one aggressor repeater at S/2, a lead-in of S/2 and a tail of S/2. (Task 3.)
5. A farm worker that omits optional crossings must be accepted; one that omits a required value (`q_rise`, `q_fall`, `i_init`) or adds an unknown name must be refused. (Task 5.)

---

### Task 1: Shield tap config and the capacitance multiplier split

**Files:**
- Modify: `src/longhaul/config.py` (`Config.shield_tap_um`, read `side_routes.shield_tap_um`, optional, default 50.0, positive and finite)
- Modify: `src/longhaul/cache.py` (`_config_settings` gains `"shield_tap_um"`)
- Modify: `src/longhaul/model.py` (`WireModel.c_couple_unscaled_f_per_um`, `wire_from_backend`, `wire_model`)
- Modify: every shipped config (`src/longhaul/demo/demo.toml`, `src/longhaul/demo/demo-variation.toml`, `src/longhaul/demo/lsf.toml`, `configs/sg13cmos5l_slow.toml`): a `[side_routes]` section with a comment and `shield_tap_um = 50.0`
- Test: `tests/test_config.py`, `tests/test_backends.py`, `tests/test_cache.py` (golden `run_settings.json`)

**Interfaces:**
- Produces: `Config.shield_tap_um: float`; `WireModel.c_couple_unscaled_f_per_um: float` (required field, the total lateral coupling to both neighbors per µm before the multiplier). The existing `c_f_per_um`, `c_ground_f_per_um`, `c_couple_f_per_um` keep today's scaled meaning exactly.

- [ ] **Step 1: Write the failing tests**

```python
def test_shield_tap_defaults_to_50_um(tmp_path): ...   # a config without [side_routes]: 50.0
def test_shield_tap_must_be_positive(tmp_path): ...    # 0 and -1 and inf: ConfigError naming side_routes.shield_tap_um
def test_backend_sees_no_multiplier_and_the_model_scales(pdk):
    # RecordingWireRCBackend, route cap_multiplier 1.5:
    # backend.seen["cap_multiplier"] == 1.0
    # model.c_couple_unscaled_f_per_um == pytest.approx(rc.c_couple_f_per_um)   (the unscaled return)
    # model.c_couple_f_per_um == pytest.approx(1.5 * rc.c_couple_f_per_um)
    # model.c_ground_f_per_um == pytest.approx(1.5 * rc.c_ground_f_per_um)
    # model.c_f_per_um == pytest.approx(1.5 * (rc.c_ground_f_per_um + rc.c_couple_f_per_um))
def test_wire_model_carries_the_unscaled_coupling(pdk):
    # wire_model with fake_cap (couple 500 aF/um), multiplier 1.1:
    # c_couple_unscaled_f_per_um == pytest.approx(500e-18)
```

The existing `test_wire_from_backend_forwards_geometry_pvt_and_cancel` assertion on `cap_multiplier` changes to `== 1.0`.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_config.py tests/test_backends.py tests/test_cache.py -q` — Expected: FAIL.

- [ ] **Step 3: Implement.** `wire_from_backend` calls `rc_per_um(..., cap_multiplier=1.0, ...)` and multiplies ground and coupling by `route.cap_multiplier` itself. Regenerate `tests/golden/run_settings.json` the way its test documents.

- [ ] **Step 4: Run** the Step 2 command, then `uv run pytest -m "not slow" -q`. Expected: all pass; the lumped deck goldens unchanged (`git diff --stat tests/golden` shows only `run_settings.json`).

- [ ] **Step 5: Report** `s2-task1-report.md`, then ping.

---

### Task 2: Windowed, optional measurements and multi-signal waveforms

**Files:**
- Modify: `src/longhaul/measure.py` (`Crossing.after_s`, fixed-stop `integ`, `check_measurements` optional names, JSON)
- Modify: `src/longhaul/deck.py` (`Deck.optional`, `Circuit.optional`, `deck_from_circuit`, `ngspice_meas_line`, `render_ngspice` wrdata)
- Modify: `src/longhaul/ngspice.py` (`parse_measurements(..., optional=())`, `run_deck` passes `deck.optional`)
- Modify: `src/longhaul/spectre.py` (`_values` passes `deck.optional`; the wave file carries every `deck.waveform` signal)
- Modify: `src/longhaul/probe.py` (`_wave_rows`, `_decimate_waveforms` for any deck name and any column count)
- Test: `tests/test_measure.py`, `tests/test_ngspice.py`, `tests/test_spectre.py`, `tests/test_probe.py`

**Interfaces:**
- Produces:
  - `Crossing.after_s: float = 0.0` — the crossing is the first one at or after `after_s`. ngspice renders it as `td=<after_s>` on `when` and on each side of `trig`/`targ`, only when non-zero (so lumped deck text is unchanged).
  - `Measure(kind="integ")` with `stop_at=None` and `stop_s` set integrates over `[start_s, stop_s]`; ngspice renders `to=<stop_s>` in the existing time format.
  - `check_measurements(found, names, optional: Sequence[str] = ()) -> dict[str, float]`: a missing or non-finite optional name is left out; required names behave as today.
  - `Deck.optional: tuple[str, ...] = ()` and `Circuit.optional: tuple[str, ...] = ()`, carried by `deck_from_circuit`; `measure_to_json`/`measure_from_json` carry `after_s` (absent means 0.0).
  - Wave files: `<deck.edge>_wave_full.dat` holds time plus one column per `deck.waveform` signal, in order (ngspice `wrdata` lists every signal; Spectre writes the same layout). The published `<edge>_wave.dat` keeps every column; decimation runs for every `*_wave_full.dat` in the staging directory.

- [ ] **Step 1: Write the failing tests**

```python
def test_crossing_after_skips_earlier_crossings():
    # a square wave crossing 0.5 rising at 1 ns and 3 ns:
    # evaluate([Measure("t", "when", targ=Crossing(Signal("v","a"), 0.5, "rise", after_s=2e-9))], ...)
    # -> {"t": approx(3e-9)}
def test_fixed_stop_integral():          # integ of a constant 2.0 over [1, 3] -> 4.0
def test_optional_names_may_be_missing():
    # check_measurements({"a": 1.0}, ("a", "b"), optional=("b",)) == {"a": 1.0}
    # check_measurements({}, ("a", "b"), optional=("b",)) raises MeasurementMissing
def test_ngspice_renders_window_start_and_fixed_stop():
    # when with after_s=2e-9: "... when v(a)=0.5 rise=1 td=2000p"
    # integ with stop_s=3e-9: "... from=1000p to=3000p"
    # a Crossing with after_s=0 renders exactly as today (no td=)
def test_parse_measurements_skips_missing_optional():   # stdout lacking "b" with optional=("b",)
def test_measure_json_round_trips_after_s():
def test_wave_rows_keep_every_column(tmp_path):
    # a 5-column wrdata file: _wave_rows returns 5-tuples; _decimate_waveforms writes
    # cycle_wave.dat with all 5 columns and removes cycle_wave_full.dat
def test_spectre_wave_file_has_every_waveform_signal(tmp_path):   # with a stub PSF
```

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_measure.py tests/test_ngspice.py tests/test_spectre.py tests/test_probe.py -q`.

- [ ] **Step 3: Implement** per Interfaces. `_crossing_time` starts its search at the first sample at or after `after_s` (interpolating a crossing that straddles `after_s` only if the crossing time itself is at or after it).

- [ ] **Step 4: Run** the Step 2 command, then `uv run pytest -m "not slow" -q`. Expected: all pass; lumped goldens unchanged.

- [ ] **Step 5: Report** `s2-task2-report.md`, then ping.

---

### Task 3: The active circuit

**Files:**
- Create: `src/longhaul/active_deck.py`
- Modify: `src/longhaul/deck.py` (`build_circuit` dispatches to the active builder when `route.sides.active`)
- Create: `tests/golden/deck_active_buf4_n3.sp`, `tests/golden/spectre_active_buf4_n3.sp`
- Test: `tests/test_active_deck.py` (new), `tests/test_golden_probe_inputs.py` (or the file holding the deck goldens)

**Interfaces:**
- Consumes: `SideRoutes`, `Aggressor` (step 1); `WireModel.c_couple_unscaled_f_per_um`, `Config.shield_tap_um` (Task 1); `Crossing.after_s`, fixed-stop `integ`, `Circuit.optional` (Task 2).
- Produces (in `active_deck.py`):
  - `CYCLE = "cycle"` — the active deck's name (its `edge`, its file prefix).
  - `@dataclass(frozen=True) class CycleTiming: t0_s: float; period_s: float` with `window(edge: str) -> tuple[float, float]` (rise `(t0+T, t0+1.5T)`, fall `(t0+1.5T, t0+2T)`) and `tstop_s` (`t0 + 2T`). `t0_s` is `deck.QUIET_S`.
  - `mesh_positions(length_um: float, stage_um: float, staggers: Sequence[float], taps_um: Sequence[float], max_piece_um: float) -> tuple[float, ...]` — sorted, unique on the 1e-6 µm grid, from 0 to `length_um`, every gap at most `max_piece_um`.
  - `build_active_circuit(cfg, pvt, th, catalog, route, wire, n_stages, end=None, *, netlists, max_tran_ns=None) -> Circuit` with `edge == CYCLE`, `tstop_s == timing.tstop_s`, `optional` = every crossing name.
  - Measure names, `e` in `("rise", "fall")`, `k` = 1..M over the measured nodes (stage ends, then the restorer output): `a_{e}` (input `in` at the input threshold), `lo{k}_{e}` and `hi{k}_{e}` (the node's lower and upper slew levels for its own arrival edge), `at{k}_{e}` (its delay-target level); then required `q_rise`, `q_fall` (fixed-stop `integ` of `i(VSENSE)` over each window) and `i_init` (`avg` over `[0, t0]`). Every crossing has `after_s` = its window's start.
  - Waveform signals, in order: `v(in)`, the victim target node, each aggressor's source node and its far-end node at B (left then right; a shield's far end is its B node).

Topology (from the spec's Active-mode circuit section; the decisions the builder cannot make alone):
- Victim cells, vias, end load, restorer and their node names are the lumped deck's (`in`, `o{k}`, `p{k}`, `ro`, `eo`, rails `vdd_r`, `vddl_r`); only the wire between them is re-meshed. Mesh wire nodes are `vw{j}`, `lw{j}`, `rw{j}` for mesh index `j`; where a repeater sits at index `j`, the arriving wire ends on `{x}w{j}` and the leaving wire starts on `{x}w{j}b`. Aggressor cell and via nodes start with `l` or `r`. A shield's tap positions use node `0` as the mesh node.
- Neighbor rail: `VDDN vddn 0 <vdd>`; aggressor cells draw from `vddn` through the route's supply pin resistance (`_cell_lines(..., rail="vddn")`). Nothing measures it.
- Per mesh interval of length `ℓ`, for each wire: `R = r_ohm_per_um × ℓ`; to ground at each end, victim `c_ground_f_per_um × ℓ / 2`, aggressor (any mode, shield included) `(c_ground_f_per_um + c_couple_unscaled_f_per_um / 2) × ℓ / 2`; lateral, between the victim node and the neighbor node at each end, `(c_couple_unscaled_f_per_um / 2) × ℓ / 2`.
- Victim input `VIN`: PWL `0 v0`, then edges starting at `t0 + i·T/2` for `i = 0..3` (rise, fall, rise, fall), each ramp as the lumped deck's for that edge (`max_tran_ramp_seconds` with a limit, `ramp_seconds` without).
- Switching aggressor source: the victim's sequence (inverted for `opposite`, so its first edge is a fall), every edge delayed by `phase_deg / 360 × T`, each ramp the one for its own direction; it holds its pre-edge level until its first edge. Static 0: a DC 0 source.
- Driven aggressor repeaters at `(k + stagger) × S`, `k = 0..N−1`, `S = length / N`: via down from the wire into each input, via up from each output. Aligned: the source drives the first repeater's input directly. Staggered: the source drives `{x}w0` directly and the lead-in ends in a via down into the first repeater. The last repeater's via up feeds the wire to B, which ends open. A stage-0 aggressor repeater has no via down when aligned, like the victim's first cell.
- `.nodeset` every aggressor cell output to its pre-edge level, like the victim's.
- Polarity is defined at A: an `opposite` aggressor's source is the inverse of the victim's input, a `same` one equals it. In an inverter chain with stagger the lead-in carries the source level, so the stretch between the victim's repeater and the aggressor's repeater switches with the victim's wire, not against it. That is the physics of a staggered chain (the lead-in is the tail of the aggressor's previous stage), not an error: do not re-invert it.
- `cfg.pull_ohms > 0` never reaches this builder (Task 6 refuses it in `validate_route`); raise `ValueError` if it does, rather than modeling the pull resistors.
- The victim's ramps, cells, restorer and end structure are resolved exactly as `build_circuit` does for each edge; `end_spec` is edge-independent, and `measured_arrivals(cell, n, e, restorer)` gives each window's arrival edges.

- [ ] **Step 1: Write the failing tests** in `tests/test_active_deck.py`. Parse the circuit's `elements` (a small helper: element name, nodes, value) and assert on topology and sums, not on element names:

```python
def test_timing_windows():
    t = CycleTiming(1e-10, 20e-9)
    assert t.window("rise") == pytest.approx((20.1e-9, 30.1e-9))
    assert t.window("fall") == pytest.approx((30.1e-9, 40.1e-9))
    assert t.tstop_s == pytest.approx(40.1e-9)

@pytest.mark.parametrize("length,stage,staggers,taps,piece,expected", [
    (300.0, 100.0, (0.0,), (), 1000.0, (0, 100, 200, 300)),
    (300.0, 100.0, (0.5,), (), 1000.0, (0, 50, 100, 150, 200, 250, 300)),
    (300.0, 100.0, (0.0,), (0, 50, 100, 150, 200, 250, 300), 1000.0, (0, 50, 100, 150, 200, 250, 300)),
    (100.0, 100.0, (0.0,), (0, 100), 30.0, (0, 25, 50, 75, 100)),
])
def test_mesh_positions(length, stage, staggers, taps, piece, expected): ...

def test_capacitance_totals(fake inputs, 3 stages, 300 um, left opposite, right shield):
    # victim-to-ground sum == c_ground * L; victim-to-left lateral sum and
    # victim-to-right lateral sum each == c_couple_unscaled / 2 * L;
    # left-to-ground sum == (c_ground + c_couple_unscaled / 2) * L  (rel 1e-9)
def test_multiplier_scales_only_ground_terms(...):
    # same geometry, cap_multiplier 1.0 vs 1.5: every lateral capacitor equal;
    # every victim ground capacitor scaled by 1.5
def test_aggressor_repeater_positions(...):
    # N=3, S=100, left stagger 0.5: left cells sit after the mesh positions 50, 150, 250;
    # left stagger 0: three left cells, the first driven straight from its source node
def test_stagger_half_with_one_stage(...):        # Review Focus 4
def test_shield_taps(...):
    # 30 um route, tap 50: the shield touches node 0 only at A and B;
    # 150 um route: at 0, 50, 100, 150 and no duplicate mesh position
def test_static0_source_is_dc_zero(...):
def test_phase_shifts_the_aggressor_edges(...):
    # phase 0: aggressor PWL edge starts == victim's; phase 180: each shifted by T/2,
    # so the last edge starts at t0 + 2T == tstop_s; PWL times strictly increasing
    # (points past tstop_s are allowed; the simulator ignores them)   (Review Focus 2)
def test_opposite_polarity_inverts_the_source(...):
def test_measures_are_windowed_and_optional(...):
    # every crossing measure's after_s is its window's start; circuit.optional == the
    # crossing names; q_rise/q_fall/i_init are required
def test_lumped_circuit_unchanged_when_inactive(...):
    # build_circuit with sides inactive == today's build (the existing goldens pass)
```

Add the two active goldens (ngspice and Spectre rendering of `buf_4`, N=3, left `opposite`, right `shield`, phase 0, stagger 0.25 on the left) next to the lumped ones and test them the same way.

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_active_deck.py -q`.

- [ ] **Step 3: Implement** `active_deck.py` and the dispatch. Reuse `deck.py`'s `_cell_lines`, `port_nodes`, ramp functions, `measured_arrivals`, `delay_target_level`, `initial_level`, `_slew_pcts`.

- [ ] **Step 4: Run** `uv run pytest tests/test_active_deck.py tests/test_deck.py tests/test_spectre.py -q`, then `uv run pytest -m "not slow" -q`. Then run the golden deck through ngspice once by hand (`ngspice -b`) and report that it converges and prints every measure.

- [ ] **Step 5: Report** `s2-task3-report.md`, then ping.

---

### Task 4: From crossing times to per-edge values

**Files:**
- Modify: `src/longhaul/active_deck.py`
- Test: `tests/test_active_deck.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class CycleValues: edges: dict[str, dict[str, float]]; infeasible: str | None; charge_c: dict[str, float]; i_init_a: float`
  - `derive_cycle(values: Mapping[str, float], timing: CycleTiming, measured: int) -> CycleValues`. For each edge `e`, node `k`: `tr_k = |hi{k}_e − lo{k}_e|`, `d_1 = at1_e − a_e`, `d_k = at{k}_e − at{k−1}_e`, `delay = at{M}_e − a_e`, keyed exactly as the lumped deck names them (`"delay"`, `"tr_k"`, `"d_k"`), so `stage_sigmas`, `trans` and `stage_delays` work unchanged. `charge_c = {"rise": q_rise, "fall": q_fall}`.
  - Infeasible when any crossing is missing or later than its window's end; then `edges == {}` and `infeasible` is the first problem found, rise window first, stage order: `f"{e}-input window: stage {k} end does not reach {what} by {end_ns:.4g} ns"` (`what` is `the delay target` or `the slew band`; the restorer is `the restorer output`; a missing `a_e` is `the input threshold`).
  - `edge_view(deck: Deck, edge: str, measured: int) -> Deck`: the cycle deck with `edge` and the lumped names (`("delay", tr_1..tr_M, d_1..d_M)`), for the per-edge consumers.

- [ ] **Step 1: Write the failing tests** with synthetic value dicts:

```python
def test_derive_cycle_matches_the_lumped_definitions():
    # M=2, crossing times chosen by hand inside both windows: delay, tr_1, tr_2, d_1, d_2
    # for both edges equal the hand-computed differences; d_1 + d_2 == delay
def test_a_missing_crossing_is_infeasible():
    # drop at2_fall: infeasible starts with "fall-input window: stage 2 end"; edges == {}
def test_a_late_crossing_is_infeasible():
    # hi1_rise after the rise window's end: infeasible starts with "rise-input window: stage 1"
def test_rise_problems_are_reported_first():
def test_edge_view_names_match_the_lumped_deck():
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_active_deck.py -q` and the fast suite.
- [ ] **Step 5: Report** `s2-task4-report.md`, then ping.

---

### Task 5: Named decks through every executor

**Files:**
- Modify: `src/longhaul/execution.py` (`ProbeJob.decks`, `LocalExecutor.run_probe`)
- Modify: `src/longhaul/lsf.py` (`_prepare`, `_validate`)
- Modify: `src/longhaul/farm_worker.py` (`_deck`, `_run_edge`, versions)
- Test: `tests/test_execution.py`, `tests/test_lsf.py`, `tests/test_farm_worker.py`

**Interfaces:**
- Produces: `ProbeJob.decks: tuple[str, ...] = ("rise", "fall")`. Executors run exactly the named decks (in parallel locally, one worker thread per deck) and key `ProbeOutcome.edges` by those names; `EdgeFailure.edge` is the deck's name. With `retries=0`, one attempt per deck. Farm request and response `version` 3; each attempt carries `"optional": [...]`; a response is valid when its value names are a subset of the deck's names that contains every required one. The farm worker builds its `Deck` with `optional`, so a missing optional crossing is not a `MeasurementMissing`.

- [ ] **Step 1: Write the failing tests**

```python
def test_local_executor_runs_only_the_named_decks():
    # job decks ("cycle",): make_deck called with "cycle" only; outcome.edges keys == {"cycle"}
def test_lsf_request_lists_one_cycle_deck_without_retries(...):   # one attempt, "optional" present
def test_lsf_accepts_a_response_missing_optional_values(...):
def test_lsf_refuses_missing_required_or_unknown_values(...):     # Review Focus 5
def test_farm_worker_keeps_a_run_with_missing_optional_crossings(...):
def test_farm_versions_are_3():
```

Existing rise/fall tests keep passing with the default `decks`.

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_execution.py tests/test_lsf.py tests/test_farm_worker.py -q`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the Step 2 command and the fast suite.
- [ ] **Step 5: Report** `s2-task5-report.md`, then ping.

---

### Task 6: The active probe, the cache key and infeasibility in Solve

**Files:**
- Modify: `src/longhaul/probe.py` (`ProbeResult.mode`, `.infeasible`, `_validate`, `worst_tran_s`, `_probe` active branch)
- Modify: `src/longhaul/cache.py` (`probe_key` hashes the decks the route runs)
- Modify: `src/longhaul/solve.py` (period check, progress, `best_n`, warnings, polarity messages)
- Modify: `src/longhaul/model.py` (`validate_route`: drop the step-1 refusal; refuse `pull_ohms`)
- Modify: `src/longhaul/outputs.py` (`label(output, result)`), `src/longhaul/cli.py` and `src/longhaul/gui/main_window.py` (use it)
- Test: `tests/test_probe.py`, `tests/test_cache.py`, `tests/test_solve.py`, `tests/test_outputs.py`, `tests/test_sides.py`, `tests/test_gui.py`

**Interfaces:**
- Consumes: Tasks 2–5.
- Produces:
  - `ProbeResult.mode: str = "lumped"` (`"lumped"` or `"active"`), `ProbeResult.infeasible: str | None = None`. Both required in `from_json` (older records miss). An infeasible result stores delays `0.0`, empty transition, stage-delay and stage-sigma tuples, energies and settle times `None`, `i_init_*` as measured; `_validate` accepts that shape exactly when `infeasible` is set. `worst_tran_s()` returns `math.inf` when infeasible.
  - Active probe: `ProbeJob(decks=(CYCLE,), retries=0, ...)`; energies `vdd × charge_c[e]` per edge (no leakage subtraction); `i_init_rise_a == i_init_fall_a ==` the measured `i_init`; `t_settle_*` `None`; `tran_step_ps` from the cycle deck. Infeasible results are published and cached like any other.
  - `probe_key` builds and hashes `(CYCLE,)` for an active route and `("rise", "fall")` otherwise.
  - `active_deck.check_period(tech, route, max_tran_ns: float | None) -> None`, called by `solve` after `validate_route` for an active route: `RouteError` `f"sides.period_ns: half the period ({T/2 ns:.4g} ns) must exceed the input ramp ({ramp ns:.4g} ns)"` when `T/2` is not above the slower of the two input ramps.
  - `validate_route`: active with `cfg.pull_ohms > 0` raises `RouteError("sides: active side geometries need experimental.pull_ohms = 0")`.
  - `outputs.label(output: Output, result: SolveResult) -> str`: for an active result, `energy_rise_j` → `"Victim E(0->1), incl. leakage"`, `energy_fall_j` → `"Victim E(1->0), incl. leakage"`, `energy_cycle_j` → `"Victim supply energy / cycle, incl. leakage"`; otherwise `output.label`. The CLI summary and the Solve panel and summary metrics use it.
  - Solve: an infeasible probe's progress line is `f"N={n}: infeasible at {T:g} ns ({reason})"`; `best_n` ignores infeasible counts; a `cannot_meet` with any infeasible count adds the warning `f"[sides] infeasible at the {T:g} ns period: N={', '.join(...)}"`; an infeasible restorer probe adds `f"[polarity] the restorer probe at N={n} is infeasible at the {T:g} ns period ({reason})"` and is not used; an infeasible even count does not pass.

- [ ] **Step 1: Write the failing tests**

```python
# test_probe.py (stub executor returning canned cycle values, as the file's lumped tests do):
def test_active_probe_runs_one_cycle_deck_and_measures_both_edges(...)
def test_active_energy_is_the_victim_rail_with_leakage(...)   # energy_rise_j == vdd * q_rise
def test_an_infeasible_probe_is_cached_and_round_trips(...)   # second simulate() is a cache hit
def test_infeasible_shape_is_validated(...)                    # infeasible with a delay != 0 is refused
# test_cache.py:
def test_active_and_lumped_keys_differ(...)
def test_inactive_keys_ignore_the_dialog_settings(...)         # canonical route: same key
def test_active_keys_follow_every_setting(...)                 # period, each side's mode, phase, stagger
def test_ignored_fields_do_not_split_active_keys(...)          # shield phase 0 vs 90: same key
# test_solve.py (stub simulate):
def test_infeasible_counts_are_skipped_not_failed(...)         # N=1,2 infeasible, N=3 met -> met at 3
def test_all_infeasible_is_cannot_meet_with_a_warning(...)
def test_period_shorter_than_the_ramp_is_a_route_error(...)
def test_an_infeasible_restorer_is_not_used(...)               # odd inverter count
# test_sides.py (replaces the step-1 refusal test at tests/test_sides.py:71):
def test_active_routes_validate_now(...)                       # the step-1 refusal is gone
def test_pull_resistor_is_refused_in_active_mode(...)
# test_outputs.py:
def test_active_energy_labels(...)
# test_gui.py: test_side_toggle_reaches_the_route_and_is_refused_for_now becomes
# test_side_toggle_reaches_the_route (route().sides.active; no refusal in the status).
# show_route validated active routes away in step 1, so this one waits until now:
def test_showing_an_active_route_brings_its_settings(qtbot, gui_tech):
    # show_route with SideRoutes(active=True, period_ns=10.0, right=Aggressor(mode="shield")):
    # side_check checked; w.route().sides == that value's effective(); the dialog's
    # period_spin reads 10.0
```

- [ ] **Step 2: Run them and see them fail** — `uv run pytest tests/test_probe.py tests/test_cache.py tests/test_solve.py tests/test_outputs.py tests/test_sides.py tests/test_gui.py -q`.
- [ ] **Step 3: Implement.** The lumped `_probe` path is unchanged; the active branch shares admission, staging, publication and the journal.
- [ ] **Step 4: Run** the Step 2 command, the fast suite, `uv run ty check`, `uv run ruff check`.
- [ ] **Step 5: Report** `s2-task6-report.md`, then ping.

---

### Task 7: `[sides]` in the Sweep and Optimize files

**Files:**
- Modify: `src/longhaul/sides.py` (`parse_sides_table`, `dump_sides_table`)
- Modify: `src/longhaul/sweep_spec.py` (`SweepSpec.sides`, `parse_sweep`, `dump_sweep`), `src/longhaul/sweep.py` (`plan_sweep` base route)
- Modify: `src/longhaul/optimize_spec.py` (`Problem.sides`, parse, `dump_problem`, `base_route`)
- Modify: `src/longhaul/gui/sweep_tab.py`, `src/longhaul/gui/optimize_tab.py` (keep a loaded file's `sides` and return it from `spec()` / the problem unchanged; the dialog comes in step 3)
- Modify: `configs/delay-example.optimize.toml`, `optimize.toml` (a commented `[sides]` table with `active = false`)
- Modify: `README.md` (the Sweep and Optimize file sections: the `[sides]` table and what each key means; the config's `[side_routes]`)
- Test: `tests/test_sides.py`, `tests/test_sweep_spec.py`, `tests/test_optimize_spec.py`, `tests/test_sweep_plan.py`, `tests/test_cli.py`

**Interfaces:**
- Produces:
  - `parse_sides_table(raw: object, where: str = "sides") -> SideRoutes` (`PlanError` naming `sides.<key>`; keys `active`, `period_ns`, `left`, `right`; aggressor keys `mode`, `phase_deg`, `stagger`; every key optional with the `SideRoutes()` defaults).
  - `dump_sides_table(sides: SideRoutes) -> str` — the `[sides]` table, inline aggressor tables as in the spec.
  - `SweepSpec.sides: SideRoutes = SideRoutes()` and `Problem.sides: SideRoutes = SideRoutes()`, both as entered (a route applies the effective value). A file without `[sides]` gives `SideRoutes()`. Dumps always write the table.

- [ ] **Step 1: Write the failing tests**

```python
def test_sides_table_round_trip():            # dump then parse == the original, active and not
def test_sides_table_errors_name_the_key():   # period_ns = "x" -> PlanError "sides.period_ns"
def test_older_files_load_inactive():         # sweep and optimize files without [sides]
def test_sweep_routes_carry_the_sides():      # active spec: every planned route's sides.active
def test_problem_candidates_carry_the_sides():
def test_inactive_study_keeps_the_settings_in_its_file():   # dump keeps left/right as entered
def test_cli_sweep_runs_an_active_file(...):  # with the stubbed solver the CLI tests use:
                                              # every solved route has sides.active
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the Step 2 tests, `tests/test_gui_sweep.py tests/test_gui_optimize.py`, and the fast suite.
- [ ] **Step 5: Report** `s2-task7-report.md`, then ping.

---

### Task 8: End-to-end on ngspice

**Files:**
- Test: `tests/test_active_sim.py` (new, `@pytest.mark.slow`, the real `tech` fixture)

Real decks, real ngspice, the demo PDK. Route: `buf_4` (and `inv_4` where named), Metal4, default width and spacing, 1000 µm, N fixed at 2 through `simulate` unless the test solves.

- [ ] **Step 1: Write the tests**

```python
def test_both_edges_from_one_transient(tech):        # active probe: one cycle.sp, both delays > 0
def test_opposite_switching_is_slower_than_same(tech):
    # both sides opposite vs both same, phase 0: delay_rise and delay_fall each larger
def test_quiet_neighbors_sit_between(tech):          # static0 both sides: same < static0 < opposite
def test_shield_on_a_route_longer_than_the_tap(tech) # 1000 um with a 50 um tap: runs, feasible
def test_shield_on_a_route_shorter_than_the_tap(tech)# 30 um: runs, feasible
def test_phase_and_stagger_endpoints_run(tech):      # phase 0 and 180, stagger 0 and 0.5: all feasible
def test_short_period_rejects_a_count_without_ending_solve(tech):
    # solve at a period long enough for the ramps but too short for N=1: status is met at
    # a larger N or cannot_meet with the [sides] warning, never failed
def test_odd_inverter_count_restores_in_active_mode(tech):   # inv_4 route whose answer is odd
def test_multiplier_moves_only_ground_capacitance(tech):     # deck text: lateral caps equal at 1.0 vs 1.5
def test_lumped_mode_still_matches(tech):            # inactive probe equals a lumped probe at the same route
```

- [ ] **Step 2: Run** `uv run pytest tests/test_active_sim.py -q` — Expected: PASS. A failure here is a finding: report it with the deck and log, do not loosen the assertion.
- [ ] **Step 3: Run** the whole suite: `uv run pytest -q`, `uv run ty check`, `uv run ruff check`.
- [ ] **Step 4: Report** `s2-task8-report.md` with the measured delays for the mode comparisons, then ping.

---

### Task 9: Simulator parity and farm execution in active mode

Step 2's acceptance in the spec names ngspice/Spectre parity and local/LSF execution; Tasks 5 and 8 cover neither end to end for an active probe. Mirror the existing lumped tests.

**Files:**
- Test: `tests/test_measure.py`, `tests/test_spectre.py`, `tests/test_lsf.py`

- [ ] **Step 1: Write the tests**

```python
# tests/test_measure.py, next to test_the_python_engine_agrees_with_ngspice_meas (slow):
@pytest.mark.parametrize(...)  # (a) buf_4, 2000 um, N=3, left opposite stagger 0.25, right shield;
                               # (b) inv_4, 2000 um, N=2 with a restorer end, left same phase 90, right static0
def test_the_python_engine_agrees_with_ngspice_meas_on_the_cycle_deck(...):
    # same splice as the lumped test (numdgt=12, an extra wrdata of saved_signals);
    # every name ngspice printed agrees with evaluate() at rel 1e-3 (q_rise, q_fall,
    # i_init at 1e-2); and the set of names evaluate() finds equals the set ngspice printed
# tests/test_spectre.py, next to test_spectre_output_built_from_ngspice_waveforms_measures_like_ngspice (slow):
def test_spectre_measures_an_active_cycle_like_ngspice(...):
    # case (a) above: ngspice waveforms written as PSF, the Spectre backend's values
    # equal ngspice's per name at the same tolerances
# tests/test_lsf.py, next to test_farm_and_local_execution_publish_the_same_probe:
def test_farm_and_local_execution_publish_the_same_active_probe(pdk, tmp_path, monkeypatch):
    # LocalFakeScheduler with a runner returning canned cycle values (crossings inside
    # both windows, as tests/test_probe.py's _cycle_values builds them); one "cycle" edge
    # in the request; farm and local results equal up to run_dir and seconds; same key
def test_an_infeasible_active_probe_comes_back_from_the_farm(pdk, tmp_path, monkeypatch):
    # the runner omits one optional crossing: the worker keeps the run, the submitter
    # validates the response, and the published result is infeasible with the reason
```

- [ ] **Step 2: Run** `uv run pytest tests/test_measure.py tests/test_spectre.py tests/test_lsf.py -q` (slow tests included by naming the files). Expected: PASS. A disagreement between engines is a finding: report the names, both values and the deck; do not widen the tolerance.
- [ ] **Step 3: Run** `uv run pytest -q`, `uv run ty check`, `uv run ruff check` on the touched files.
- [ ] **Step 4: Report** `s2-task9-report.md`, then ping.

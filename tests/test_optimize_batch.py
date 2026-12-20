import itertools
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
from helpers import fake_tech

from longhaul.batch_search import (
    Encoding,
    TrustRegion,
    batch_size,
    edge_probes,
    expected_slots_per_point,
    improves_score,
    pattern_core,
)
from longhaul.ngspice import CancelToken
from longhaul.optimize import (
    CandidateIdentity,
    Schedule,
    apply,
    search,
)
from longhaul.optimize_spec import KnobRange, Problem
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult

WIDTH = KnobRange(1.0, 4.0, 0.5)


def _result(route, limit, delay, *, feasible=True, simulated=1, cached=0):
    probe = None
    status = "met"
    if feasible:
        probe = ProbeResult(
            key=f"k-{route.layer}-{route.width_factor}-{route.drive}", n_stages=3,
            stage_length_um=route.length_um / 3, delay_rise_s=delay,
            delay_fall_s=delay, tran_rise_s=(1e-11,) * 3,
            tran_fall_s=(1e-11,) * 3, run_dir=Path("/nonexistent"),
            seconds=0.0, ngspice_runs=2, cached=cached > 0,
            energy_rise_j=1e-12, energy_fall_j=1e-12)
    else:
        status = "cannot_meet"
    return SolveResult(
        route=route, max_tran_s=limit * 1e-9, status=status,
        n_stages=3 if feasible else None, probe=probe, best_n=3,
        best_worst_tran_s=1e-11, probe_keys=(), simulated=simulated, cached=cached,
        ngspice_runs=2, seconds=0.0, cell_count=3 if feasible else None,
        cell_area_um2=100.0, error=None)


def problem(**kw):
    base: dict[str, Any] = dict(  # noqa: C408 - keyword form matches the other optimizer tests
        name="t",
        locked={"length_um": 5000.0, "max_tran_ns": 0.5,
                "spacing_factor": 1.0, "below_layer": "one_below",
                "above_layer": "one_above", "family": "buf", "end_load": True,
                "supply_pin_ohms": 50.0, "below_scale": 1.0, "above_scale": 1.0,
                "via_cuts": 1},
        free={"layer": "all", "drive": [1, 2, 4, 8, 16], "width_factor": WIDTH},
        weights={"delay": 1.0, "energy": 0.0, "area": 0.0,
                 "window": 0.0, "um_per_bit": 0.0},
        max_tran_ns=0.5, jobs=2, search="batch")
    base.update(kw)
    return Problem(**base)


def _tech(pdk, tmp_path, *, workers=24):
    tech = fake_tech(pdk, tmp_path)
    tech.workers = workers
    return tech


def _key(candidate):
    return candidate.identity.key()


def test_encoding_round_trips_every_knob_kind(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)
    locked = {k: v for k, v in problem().locked.items()
              if k not in {"family", "spacing_factor"}}
    locked.pop("max_tran_ns", None)
    p = problem(
        locked=locked,
        free={
            "vth": ["std"],
            "family": ["buf", "inv"],
            "drive": [1, 2, 4],
            "layer": ["Metal1", "Metal2", "Metal3"],
            "width_factor": (1.0, 1.5, 2.0),
            "spacing_factor": [1.0, 2.0],
            "shielded": [False, True],
            "max_tran_ns": [0.4, 0.5],
        },
        max_tran_ns=0.5)
    encoding = Encoding(p, tech)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    route = apply(p, tech.stack, base, rules=p.rules(tech.cfg),
                  vth="std", family="inv", drive=4, layer="Metal2",
                  width_factor=1.5, spacing_factor=2.0, shielded=True)
    candidate = CandidateIdentity(route, 0.4)
    vector = encoding.encode(candidate)
    assert len(vector) == encoding.dim
    assert encoding.dim == 2 + 3 + (1 + 2 + 2)
    assert np.allclose(vector, vector.clip(0.0, 1.0))

    # Ordinal drive/layer use grid-index scaling; numerics use value scaling;
    # vth/family/shielded are one-hot.
    assert np.allclose(vector[encoding.slice("drive")], [1.0])
    assert np.allclose(vector[encoding.slice("layer")], [1.0 / 2.0])
    assert np.allclose(vector[encoding.slice("width_factor")], [0.5])
    assert np.allclose(vector[encoding.slice("spacing_factor")], [1.0])
    assert np.allclose(vector[encoding.slice("max_tran_ns")], [0.0])
    assert np.allclose(vector[encoding.slice("vth")], [1.0])
    assert np.allclose(vector[encoding.slice("family")], [0.0, 1.0])
    assert np.allclose(vector[encoding.slice("shielded")], [0.0, 1.0])

    again = encoding.decode(vector)
    assert again == candidate
    assert np.allclose(encoding.encode(again), vector)

    # Decoding an arbitrary continuous vector and re-encoding it lands on a
    # domain candidate with the same exact encoded point.
    rng = np.random.default_rng(7)
    for _ in range(10):
        x = rng.random(encoding.dim)
        candidate = encoding.decode(x)
        assert encoding.decode(encoding.encode(candidate)) == candidate


class _RowStub:
    def __init__(self, *, simulated=0, cached=0):
        self.simulated = simulated
        self.cached = cached


def test_wave_size_formula_and_trust_region_updates():
    assert expected_slots_per_point([]) == 3.0
    assert batch_size(16, []) == 5
    assert batch_size(50, []) == 16
    rows = [_RowStub(simulated=2) for _ in range(3)]
    assert expected_slots_per_point(rows) == 2.0
    assert batch_size(16, rows) == 8
    assert batch_size(1, rows) == 1
    cached = [_RowStub(simulated=0, cached=4) for _ in range(2)]
    assert expected_slots_per_point(cached) == 0.0
    assert batch_size(16, cached) == 16

    region = TrustRegion()
    assert region.side == 0.5
    dims = 5
    q = 2
    failures_needed = math.ceil(dims / q) + 1
    assert failures_needed == 4
    for _ in range(3):
        region.update(True, dims=dims, wave_size=q)
    assert region.side == 1.0
    region.update(True, dims=dims, wave_size=q)
    assert region.side == 1.0  # capped
    for _ in range(3):
        region.update(False, dims=dims, wave_size=q)
    assert region.side == 1.0
    region.update(False, dims=dims, wave_size=q)
    assert region.side == 0.5
    # Alternating success/failure restarts the consecutive-count thresholds.
    region.update(True, dims=dims, wave_size=q)
    region.update(False, dims=dims, wave_size=q)
    assert region.side == 0.5
    for _ in range(2):
        region.update(True, dims=dims, wave_size=q)
    assert region.side == 0.5
    region.update(True, dims=dims, wave_size=q)
    assert region.side == 1.0

    assert not improves_score(1.0, 1.0)
    assert not improves_score(1.0, 1.0 - 5e-10)
    assert improves_score(1.0, 1.0 - 2e-9)
    assert improves_score(1.0, 0.5)


def test_exhaustive_small_domain_runs_in_fixed_order(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=12)  # Q starts at 4; 6 <= 3*Q
    p = problem(free={"drive": [1, 2], "width_factor": (1.0, 1.5, 2.0)})
    delays = {
        (1, 1.0): 5.0, (1, 1.5): 4.0, (1, 2.0): 3.0,
        (2, 1.0): 2.0, (2, 1.5): 1.0, (2, 2.0): 1.5,
    }
    waves = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        delay = delays.get((route.drive, route.width_factor), 9.0)
        return _result(route, limit, delay * 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake,
                       on_wave=lambda rows: waves.append([r.identity for r in rows]))
    assert found.stopped == "exhausted"
    order = [
        (drive, width)
        for drive, width in itertools.product([1, 2], [1.0, 1.5, 2.0])
    ]
    domain_rows = [
        (r.route.drive, r.route.width_factor)
        for r in found.rows
        if r.identity != CandidateIdentity(
            p.base_route(tech.cfg, tech.catalog, tech.stack), p.max_tran_ns)
    ]
    assert domain_rows == order
    assert waves[0][0] == CandidateIdentity(
        p.base_route(tech.cfg, tech.catalog, tech.stack), p.max_tran_ns)
    assert len(waves[0]) == 4  # reference plus Q-1 domain points
    assert found.best is not None and found.best.route.drive == 2
    assert found.best.route.width_factor == 1.5


def test_large_domain_wave_one_is_deterministic_and_unique(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)  # Q starts at 8; 28 > 3*Q
    locked = {k: v for k, v in problem().locked.items() if k != "family"}
    p = problem(
        locked=locked,
        free={"family": ["buf", "inv"], "drive": [1, 4],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    # 2 * 2 * 7 = 28 points, above the exhaustive threshold.

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        idx = 1.0 if route.family == "buf" else 2.0
        delay = (abs(route.width_factor - 2.5) + abs(math.log2(route.drive)) + idx)
        return _result(route, limit, delay * 1e-9)

    def run():
        seen = []
        with Schedule(tech, jobs=4) as schedule:
            found = search(schedule, p, solve_fn=fake,
                           _batch_variant="barriers",
                           on_wave=lambda rows: seen.append(
                               [r.identity for r in rows]))
        return found, seen

    first, first_waves = run()
    second, second_waves = run()
    assert first_waves == second_waves
    assert [r.identity for r in first.rows] == [r.identity for r in second.rows]
    assert first_waves[0] and len(first_waves[0]) == 8
    assert len(set(first_waves[0])) == 8
    all_identities = [identity for wave in first_waves for identity in wave]
    assert len(all_identities) == len(set(all_identities))
    assert first.stopped == "exhausted"
    assert first.best is not None


def test_pattern_core_and_edge_probes_cover_ordinal_and_numeric_neighbours(
        pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)
    locked = {k: v for k, v in problem().locked.items()
              if k not in {"spacing_factor", "family"}}
    locked.pop("max_tran_ns", None)
    p = problem(
        locked=locked,
        free={"vth": ["std"], "family": ["buf", "inv"],
              "drive": [1, 2, 4, 8], "layer": ["Metal1", "Metal2", "Metal3"],
              "width_factor": (1.0, 1.5, 2.0, 2.5, 3.0),
              "spacing_factor": [1.0, 2.0], "shielded": [False, True],
              "max_tran_ns": [0.4, 0.5]},
        max_tran_ns=0.5)
    grids = {k: p.grid(tech, k) for k in p.free_knobs}
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    route = apply(p, tech.stack, base, rules=p.rules(tech.cfg),
                  vth="std", family="buf", drive=4, layer="Metal2",
                  width_factor=2.0, spacing_factor=1.0, shielded=False)
    incumbent = CandidateIdentity(route, 0.4)
    rules = p.rules(tech.cfg)

    core = pattern_core(p, tech, incumbent, grids, rules)
    assert core
    assert len(core) == len(set(core))
    # Ordinal drive/layer move only one grid index each way.
    assert {(c.route.drive, c.route.layer) for c in core
            if c.route.drive != incumbent.route.drive} == {(2, "Metal2"), (8, "Metal2")}
    assert {c.route.layer for c in core
            if c.route.layer != incumbent.route.layer} == {"Metal1", "Metal3"}
    assert {c.max_tran_ns for c in core if c.max_tran_ns != incumbent.max_tran_ns} == {
        0.5}
    # Numeric neighbours are one grid value each way.
    assert {c.route.width_factor for c in core
            if c.route.width_factor != incumbent.route.width_factor} == {1.5, 2.5}
    assert {c.route.spacing_factor for c in core
            if c.route.spacing_factor != incumbent.route.spacing_factor} == {2.0}
    # Categorical knobs offer every other value.
    assert {c.route.family for c in core
            if c.route.family != incumbent.route.family} == {"inv"}
    assert {c.route.shielded for c in core
            if c.route.shielded != incumbent.route.shielded} == {True}
    assert all(sum(1 for k in p.free_knobs
                   if (c.max_tran_ns if k == "max_tran_ns" else getattr(c.route, k))
                   != (incumbent.max_tran_ns if k == "max_tran_ns"
                       else getattr(incumbent.route, k))) == 1
               for c in core)

    edges = edge_probes(p, tech, incumbent, grids, rules)
    assert len(edges) == len(set(edges))
    width_idx = list(grids["width_factor"].values).index(2.0)
    expected_width = {
        grids["width_factor"].values[i]
        for i in (width_idx - 8, width_idx - 4, width_idx - 2,
                  width_idx + 2, width_idx + 4, width_idx + 8, 0,
                  len(grids["width_factor"].values) - 1)
        if 0 <= i < len(grids["width_factor"].values) and i != width_idx
    }
    assert {c.route.width_factor for c in edges
            if c.route.width_factor != incumbent.route.width_factor} == expected_width
    assert {c.route.drive for c in edges} - {incumbent.route.drive} == {1, 8}
    assert {c.max_tran_ns for c in edges} - {incumbent.max_tran_ns} == {0.5}
    assert any(c.route.width_factor == 3.0 for c in edges)  # grid end, unclipped


def test_pattern_core_is_in_the_first_later_wave(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)
    locked = {k: v for k, v in problem().locked.items() if k != "family"}
    p = problem(
        locked=locked,
        free={"family": ["buf", "inv"], "drive": [1, 2, 4, 8],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    waves = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        idx = {"buf": 0.0, "inv": 0.2}[route.family]
        delay = 1e-9 * (abs(route.width_factor - 2.0) + idx
                        + 0.1 * abs(math.log2(route.drive)))
        return _result(route, limit, delay)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=fake, _batch_variant="barriers",
                       on_wave=lambda rows: waves.append(rows))
    assert found.best is not None
    grids = {k: p.grid(tech, k) for k in p.free_knobs}
    first_wave = waves[0]
    incumbent = min((row for row in first_wave if row.feasible),
                    key=lambda row: (row.delay_late_s, row.identity.key()))
    core = pattern_core(p, tech, incumbent.identity, grids, p.rules(tech.cfg))
    # The seed wave is first; the next wave has every still-unevaluated core
    # candidate before any surrogate fill.
    first_ids = {row.identity for row in first_wave}
    expected_core = [candidate for candidate in core if candidate not in first_ids]
    later = [row.identity for row in waves[1]]
    assert expected_core and set(expected_core) <= set(later)
    assert len(found.rows) == len({r.identity for r in found.rows})


def test_batch_convex_objective_reaches_the_known_optimum(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        drive_i = [1, 2, 4, 8, 16].index(route.drive)
        delay = 1e-9 * ((drive_i - 2) ** 2 + 4.0 * (route.width_factor - 2.5) ** 2
                        + 1.0)
        return _result(route, limit, delay)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.stopped == "exhausted"
    assert found.best is not None
    assert found.best.route.drive == 4
    assert found.best.route.width_factor == 2.5
    assert len(found.rows) == len({r.identity for r in found.rows})


def test_batch_wave_sizes_follow_the_slot_budget(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=16)  # initial Q = 16 // 3 = 5
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    sizes = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        delay = 1e-9 * (abs(route.width_factor - 2.5)
                        + abs([1, 2, 4, 8, 16].index(route.drive) - 2))
        return _result(route, limit, delay, simulated=2)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=fake, _batch_variant="barriers",
                       on_wave=lambda rows: sizes.append(len(rows)))
    assert found.stopped == "exhausted"
    # 35 domain points including the reference, which is itself in-domain:
    # wave 1 uses Q=5, then each solve's two simulations make Q=16//2=8.
    assert sizes == [5, 8, 8, 8, 6]
    assert len(found.rows) == 35


def test_batch_never_stops_at_the_grid_resolution_and_exhausts_the_domain(
        pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=16)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    seen = []

    def flat(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        seen.append((route.drive, route.width_factor))
        return _result(route, limit, 1e-9)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=flat)
    assert found.stopped == "exhausted"
    assert len(seen) == 35
    assert len(set(seen)) == 35
    assert len(found.rows) == 35


def test_batch_large_domain_without_a_feasible_point_reports_infeasible(
        pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)
    locked = {k: v for k, v in problem().locked.items() if k != "family"}
    p = problem(
        locked=locked,
        free={"family": ["buf", "inv"], "drive": [1, 4],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})

    def never(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        return _result(route, limit, 1e-9, feasible=False)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=never)
    assert found.stopped == "infeasible"
    assert found.best is None
    assert len(found.rows) == 28
    assert len({r.identity for r in found.rows}) == 28


def test_batch_time_limit_ends_the_run_and_keeps_completed_rows(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=16)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)},
        max_minutes=1.0)
    clock = [0.0]
    calls = [0]

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        calls[0] += 1
        if calls[0] == 1:
            clock[0] = 120.0
        return _result(route, limit, 1e-9)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=fake, clock=lambda: clock[0])
    assert found.stopped == "time_limit"
    assert calls[0] == 1
    assert len(found.rows) == 1


def test_batch_cancel_keeps_finished_rows_and_stops(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=16)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    token = CancelToken()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        return _result(route, limit, 1e-9)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=fake, cancel=token,
                       on_wave=lambda rows: token.cancel())
    assert found.stopped == "cancelled"
    assert found.rows and found.best is not None
    assert found.waves >= 1


def test_batch_abort_on_failure_stops_the_run(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    from longhaul.errors import SimulationFailed

    tech = _tech(pdk, tmp_path, workers=16)
    tech.cfg = dc_replace(tech.cfg, abort_on_failure=True)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    calls = [0]

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        calls[0] += 1
        if calls[0] == 2:
            raise SimulationFailed("boom")
        return _result(route, limit, 1e-9)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.stopped == "aborted"
    assert found.aborted_by is not None and found.aborted_by.reason == "boom"
    assert found.waves == 1


def test_mixed_gp_is_finite_deterministic_and_capped_training_rows(pdk, tmp_path):
    from longhaul.batch_search import (
        GP_MAX_ROWS,
        MixedGP,
        _select_training_rows,
    )

    tech = _tech(pdk, tmp_path, workers=16)
    p = problem()
    encoding = Encoding(p, tech)
    rng = np.random.default_rng(3)
    X = rng.random((60, encoding.dim))
    y = np.sum(X[:, encoding.continuous_dims] ** 2, axis=1)
    first = MixedGP(encoding).fit(X, y)
    second = MixedGP(encoding).fit(X, y)
    mean_first, var_first = first.predict(X[:5])
    mean_second, var_second = second.predict(X[:5])
    assert np.all(np.isfinite(mean_first)) and np.all(np.isfinite(var_first))
    assert np.all(var_first >= 0)
    assert np.array_equal(mean_first, mean_second)
    assert np.array_equal(var_first, var_second)
    cov = first.posterior_covariance(X[:10])
    assert np.allclose(cov, cov.T)
    assert np.all(np.linalg.eigvalsh(cov) > -1e-9)

    # The surrogate cap keeps the 500 closest rows, and never more than 500.
    class _Row:
        def __init__(self, i, identity):
            self.i = i
            self.identity = identity

    base_route = encoding.base
    rows = []
    for index in range(520):
        route = apply(p, tech.stack, base_route, rules=p.rules(tech.cfg),
                      width_factor=1.0 + 0.001 * index)
        rows.append(_Row(index, CandidateIdentity(route, 0.5)))
    selected = _select_training_rows(rows, encoding, rows[0].identity)
    assert len(selected) == GP_MAX_ROWS
    assert len({row.i for row in selected}) == GP_MAX_ROWS


def test_thompson_fill_skips_evaluated_and_returns_unique_candidates(pdk, tmp_path):
    from types import SimpleNamespace

    from longhaul.batch_search import thompson_candidates
    from longhaul.optimize import CandidateRow, _domain_candidates

    tech = _tech(pdk, tmp_path, workers=16)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.5)})
    encoding = Encoding(p, tech)
    grids = {k: p.grid(tech, k) for k in p.free_knobs}
    domain = list(_domain_candidates(
        p, grids, tech, encoding.candidate({"drive": 4, "width_factor": 1.0}),
        encoding.rules))

    def delay(candidate):
        di = [1, 2, 4, 8, 16].index(candidate.route.drive)
        return 1e-9 * ((candidate.route.width_factor - 2.5) ** 2 + (di - 2) ** 2 + 1)

    rows = []
    for candidate in domain:
        di = [1, 2, 4, 8, 16].index(candidate.route.drive)
        feasible = (di >= 1 and candidate.route.width_factor >= 1.5)
        row = CandidateRow(
            route=candidate.route, status="met" if feasible else "cannot_meet",
            max_tran_ns=candidate.max_tran_ns,
            delay_late_s=delay(candidate) if feasible else None)
        rows.append(row)
    incumbent = CandidateRow(
        route=encoding.candidate({"drive": 4, "width_factor": 2.0}).route,
        status="met", max_tran_ns=p.max_tran_ns, delay_late_s=delay(
            encoding.candidate({"drive": 4, "width_factor": 2.0})))
    evaluated = {row.identity: row for row in rows[:12]}
    fake_run = SimpleNamespace(
        problem=p, rows=rows, refs={"delay": 1e-9}, evaluated=evaluated)
    rng = np.random.default_rng(11)
    chosen = thompson_candidates(fake_run, encoding, incumbent.identity, 0.5,
                                 3, rng, excluded={rows[12].identity})
    assert len(chosen) <= 3
    assert len(set(chosen)) == len(chosen)
    assert all(c not in evaluated for c in chosen)
    assert all(c != rows[12].identity for c in chosen)
    assert all(c != incumbent.identity for c in chosen)
    # Same seed draws the same joint posterior samples and the same batch.
    again = thompson_candidates(fake_run, encoding, incumbent.identity, 0.5,
                                3, np.random.default_rng(11),
                                excluded={rows[12].identity})
    assert chosen == again


def test_batch_finds_a_two_basin_global_optimum_that_pattern_misses(
        pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=24)
    p = problem(
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 4.0, 0.25)})
    # Two bowls with a diagonal barrier: the start is in the shallow local
    # basin, while the global minimum is at the far corner. Coordinate moves
    # near the local minimum only go uphill.
    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        di = [1, 2, 4, 8, 16].index(route.drive)
        wi = round((route.width_factor - 1.0) / 0.25)
        local = 0.10 + 0.20 * ((di - 1) ** 2 + (wi - 0) ** 2)
        global_ = 0.01 + 0.20 * ((di - 4) ** 2 + (wi - 12) ** 2)
        return _result(route, limit, min(local, global_) * 1e-9)

    def run(mode, max_waves):
        token = CancelToken()

        def stop(rows):
            if wave_count[0] >= max_waves:
                token.cancel()

        wave_count = [0]

        def on_wave(rows):
            wave_count[0] += 1
            stop(rows)

        with Schedule(tech, jobs=4) as schedule:
            return search(schedule, replace(p, search=mode), cancel=token,
                          solve_fn=fake, on_wave=on_wave)

    pattern = run("pattern", 8)
    batch = run("batch", 8)
    assert pattern.best is not None
    assert batch.best is not None
    assert not (pattern.best.route.drive == 16
                and pattern.best.route.width_factor == 4.0)
    # The global basin optimum is at drive 16 and width 4.0 (the grid's corner).
    assert batch.best.route.drive == 16
    assert batch.best.route.width_factor == 4.0

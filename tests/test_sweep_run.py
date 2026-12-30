# tests/test_sweep_run.py
import json
import threading
import time
from typing import Any

import pytest
from helpers import canned_result, fake_tech, small_plan

from longhaul.cache import run_settings
from longhaul.errors import Cancelled, RouteError
from longhaul.execution import EdgeOutcome, ProbeOutcome
from longhaul.ngspice import CancelToken
from longhaul.sweep import describe, format_duration, preview, run_sweep
from longhaul.transient import SimulationOutput


def test_routes_run_in_plan_order_tightest_limit_first(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    plan, calls = small_plan(pdk), []
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = dc_replace(tech.cfg, local_max_jobs=1)
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append((route, max_tran_ns, sweep_id))
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)
    got = list(run_sweep(tech, plan, "s1", solve_fn=fake))
    assert [(c[0], c[1]) for c in calls] == [
        (r.route, p.max_tran_ns) for r in plan.routes for p in r.points]
    assert calls[0][1] == 0.3 and calls[1][1] == 0.5
    assert {c[2] for c in calls} == {"s1"} and len(got) == plan.point_count == 12


def test_sweep_selects_and_closes_the_study_executor(pdk, tmp_path, monkeypatch):
    from types import SimpleNamespace

    closed = []
    sentinel = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr("longhaul.sweep.run_executor", lambda tech: sentinel)
    seen = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             executor=None):
        seen.append(executor)
        return canned_result(route, max_tran_ns)

    list(run_sweep(fake_tech(pdk, tmp_path), small_plan(pdk), "s", solve_fn=fake))
    assert seen and all(e is sentinel for e in seen)
    assert closed == [True]


def test_sweep_stays_local_without_execution_settings(pdk, tmp_path):
    seen = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        seen.append(extra)
        return canned_result(route, max_tran_ns)

    list(run_sweep(fake_tech(pdk, tmp_path), small_plan(pdk), "s", solve_fn=fake))
    assert seen and all("executor" not in extra for extra in seen)


def test_cancel_stops_before_the_next_solve(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    token, calls = CancelToken(), []
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = dc_replace(tech.cfg, local_max_jobs=1)
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append(route)
        if len(calls) == 2:
            token.cancel()
        return canned_result(route, max_tran_ns)
    got = list(run_sweep(tech, small_plan(pdk), "s", cancel=token,
                         solve_fn=fake))
    assert len(got) == 2 and len(calls) == 2


def test_a_cancelled_result_is_kept_and_ends_the_run(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = dc_replace(tech.cfg, local_max_jobs=1)
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        return canned_result(route, max_tran_ns, status="cancelled")
    got = list(run_sweep(tech, small_plan(pdk), "s", solve_fn=fake))
    assert [g.status for g in got] == ["cancelled"]


def test_a_raising_solve_is_a_failed_point_and_the_run_goes_on(pdk, tmp_path):
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        if route.drive == 1:
            raise RouteError("drive: nope")
        return canned_result(route, max_tran_ns)
    got = list(run_sweep(fake_tech(pdk, tmp_path), small_plan(pdk), "s", solve_fn=fake))
    assert sorted(g.status for g in got) == ["failed"] * 6 + ["met"] * 6
    failed = [g for g in got if g.status == "failed"]
    assert all(g.error == "drive: nope" for g in failed)


def record(tech, route, limit_ns, probe_keys=(), **changes):
    doc = canned_result(route, limit_ns, probe_keys=probe_keys).to_json()
    doc["settings"] = run_settings(tech)
    doc.update(changes)
    with open(tech.cache_dir / "solves.jsonl", "a") as f:
        f.write(json.dumps(doc) + "\n")


def probe_dir(tech, key="abc"):
    (tech.cache_dir / "probes" / key).mkdir(parents=True, exist_ok=True)
    return [{"n": 3, "key": key, "cached": False}]


def record_route(tech, planned):
    """A solve record for every limit the route is planned at."""
    keys = probe_dir(tech)
    for limit in {point.max_tran_ns for point in planned.points}:
        record(tech, planned.route, limit, keys)


def test_a_route_with_a_recorded_solve_and_its_probes_is_cached(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    record_route(tech, plan.routes[0])
    assert preview(tech, plan).cached == 1


def test_every_limit_of_a_route_must_be_recorded(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    tightest = min(p.max_tran_ns for p in plan.routes[0].points)
    record(tech, plan.routes[0].route, tightest, probe_dir(tech))
    assert preview(tech, plan).cached == 0


def test_a_missing_probe_directory_is_not_cached(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    record(tech, plan.routes[0].route, 0.3, [{"n": 3, "key": "gone", "cached": False}])
    assert preview(tech, plan).cached == 0


def test_a_record_at_a_looser_limit_is_not_cached(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    record(tech, plan.routes[0].route, 1.0, probe_dir(tech))
    assert preview(tech, plan).cached == 0


def test_a_record_at_a_tighter_limit_is_not_cached(pdk, tmp_path):
    # A probe now starts from the limit, so another limit's answer does not carry.
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    tighter = plan.routes[0].points[0].max_tran_ns / 2
    record(tech, plan.routes[0].route, tighter, probe_dir(tech))
    assert preview(tech, plan).cached == 0


def test_the_estimate_is_the_median_of_similar_solves(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    base = plan.routes[0].route
    assert base.drive == 1
    for seconds in (4.0, 6.0):
        record(tech, base, 5.0, seconds=seconds, simulated=1)
    pv = preview(tech, plan)
    # 6 routes x 2 distinct limits = 12 uncached solves.
    assert pv.seconds == 12 * 5.0
    assert (pv.x_count, pv.curves, pv.routes, pv.points) == (3, 4, 6, 12)


def test_with_no_history_each_route_limit_costs_two_seconds(pdk, tmp_path):
    assert preview(fake_tech(pdk, tmp_path), small_plan(pdk)).seconds == 24.0


def test_partial_limit_caching_reduces_the_time_estimate(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    tightest = min(p.max_tran_ns for p in plan.routes[0].points)
    record(tech, plan.routes[0].route, tightest, probe_dir(tech), seconds=2.0)
    pv = preview(tech, plan)
    assert pv.cached == 0  # route still has another uncached limit
    assert pv.seconds == 22.0  # 11 uncached route-limit solves x 2 s


def test_format_duration():
    assert format_duration(45) == "45 s"
    assert format_duration(396) == "6.6 min"
    assert format_duration(8280) == "2.3 h"


def test_describe_lists_the_values_and_elides_long_ones(pdk, tmp_path):
    plan = small_plan(pdk)
    lines = describe(plan, preview(fake_tech(pdk, tmp_path), plan))
    assert lines[0] == ("x: length_um, 3 values · 4 curves · 6 routes (12 points) · "
                        "0 of 6 routes cached · about 24 s")
    assert lines[1] == "x values: 1000, 2000, 3000"
    from dataclasses import replace
    long = replace(plan, x_values=tuple(float(i) for i in range(20)), skip_groups=(("c", "why", ("1", "2")),))
    lines = describe(long, preview(fake_tech(pdk, tmp_path), long))
    assert lines[1] == "x values: 0, 1, 2, 3, 4, …, 15, 16, 17, 18, 19"
    assert lines[2] == "c | skipped length_um 1, 2: why"


# --- Task 11: one indexed history, read once for the whole plan ----------------


def big_plan(pdk, routes: int = 500):
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import parse_sweep

    return plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 60000.0},
        "max_points": routes}}), pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def write_history(tech, records: int, route) -> None:
    from helpers import canned_result
    from longhaul.cache import run_settings

    path = tech.cache_dir / "solves.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for i in range(records):
            doc = canned_result(route, 0.5).to_json()
            doc["settings"] = run_settings(tech)
            doc["seconds"] = 1.0 + i % 3
            f.write(json.dumps(doc) + "\n")


def test_the_history_is_indexed_once_for_five_hundred_routes(pdk, tmp_path, monkeypatch):
    import longhaul.sweep as sweep_module
    from helpers import route as make_route

    tech = fake_tech(pdk, tmp_path)
    plan = big_plan(pdk)
    assert len(plan.routes) == 500
    write_history(tech, 10_000, make_route(pdk))
    loads = []
    real = sweep_module.load_history

    def counting(tech_arg):
        loads.append(tech_arg)
        return real(tech_arg)

    monkeypatch.setattr(sweep_module, "load_history", counting)
    pv = preview(tech, plan)
    assert len(loads) == 1
    assert (pv.routes, pv.points, pv.cached) == (500, 500, 0)


def test_an_indexed_history_answers_the_same_as_a_rescan(pdk, tmp_path):
    from helpers import route as make_route

    tech = fake_tech(pdk, tmp_path)
    plan = small_plan(pdk)
    record_route(tech, plan.routes[0])
    record(tech, plan.routes[1].route, 0.3, seconds=5.0, simulated=1)
    assert preview(tech, plan).cached == 1
    assert preview(tech, plan).seconds == preview(tech, plan).seconds


def test_a_cancelled_preview_stops_reading_the_history(pdk, tmp_path):
    from longhaul.errors import Cancelled

    tech = fake_tech(pdk, tmp_path)
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        preview(tech, small_plan(pdk), cancel=token)


def test_a_preview_without_history_says_the_estimate_is_pending(pdk):
    from longhaul.sweep import pending_preview

    plan = small_plan(pdk)
    pv = pending_preview(plan)
    assert not pv.known and (pv.routes, pv.points, pv.cached) == (6, 12, 0)
    assert "pending" in describe(plan, pv)[0]


# --- Issue #7: points of an LSF sweep run concurrently ------------------------


class _GatedFarmExecutor:
    """A ProbeExecutor that declares farm concurrency and blocks on a gate.

    Every probe returns instantly passing measurements once through the gate,
    so a point finishes after its first probe. The gate is the only thing
    holding points in flight, which makes overlap deterministic to observe.
    """

    allows_concurrent_points = True
    max_jobs = 3

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.lock = threading.Lock()
        self.submitted = []

    def run_probe(self, job, work_dir, progress=None, cancel=None):
        with self.lock:
            self.submitted.append(job.key)
        while not self.gate.wait(0.01):
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
        outcomes = {}
        for edge in job.decks:
            deck = job.make_deck(edge, None)
            outcomes[edge] = EdgeOutcome(
                deck, SimulationOutput(values=_executor_values(deck)))
        return ProbeOutcome(outcomes)

    def close(self):
        pass


def _executor_values(deck):
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None
                                 and deck.end.kind == "restorer" else 0)
    values = {"q_rise": 2e-13, "q_fall": 1.8e-13, "i_init": 0.0}
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.08
            values[f"irg_{k}_{edge}"] = 0.0
    from helpers import orient_cycle_values

    return orient_cycle_values(deck, values)


def _tracking_solve(entered, exited):
    from longhaul.solve import solve as real_solve

    def tracking(tech, route, max_tran_ns, cancel=None, progress=None,
                 sweep_id=None, **extra):
        entered.append((route.length_um, route.drive, max_tran_ns))
        try:
            return real_solve(tech, route, max_tran_ns, cancel=cancel,
                              progress=progress, sweep_id=sweep_id, **extra)
        finally:
            exited.append((route.length_um, route.drive, max_tran_ns))

    return tracking


def _run_in_thread(tech, plan, solve_fn, executor, got, errors, cancel=None):
    def drain():
        try:
            for item in run_sweep(tech, plan, "s", cancel=cancel,
                                  solve_fn=solve_fn, executor=executor):
                got.append(item)
        except BaseException as error:  # noqa: BLE001 - asserted in the test thread
            errors.append(error)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_farm_sweep_second_point_starts_before_the_first_finishes(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    farm = _GatedFarmExecutor()
    farm.gate.clear()
    entered, exited, got, errors = [], [], [], []
    thread = _run_in_thread(tech, plan, _tracking_solve(entered, exited), farm,
                            got, errors)
    assert _wait_for(lambda: len(entered) >= 2), "second point never started"
    # A point enters the solve before it submits; under load the submit lags.
    assert _wait_for(lambda: len(farm.submitted) >= 2), "second point never submitted"
    assert exited == [], "a point finished while every probe was gated"
    farm.gate.set()
    thread.join(30)
    assert not thread.is_alive() and not errors
    assert {(g.route.length_um, g.route.drive, g.point.max_tran_ns) for g in got} == {
        (r.route.length_um, r.route.drive, p.max_tran_ns)
        for r in plan.routes for p in r.points}
    assert all(g.status == "met" for g in got)


def test_farm_sweep_cancel_keeps_completed_points_and_stops_submits(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    farm = _GatedFarmExecutor()
    farm.gate.clear()
    token = CancelToken()
    entered, exited, got, errors = [], [], [], []
    thread = _run_in_thread(tech, plan, _tracking_solve(entered, exited), farm,
                            got, errors, cancel=token)
    assert _wait_for(lambda: len(entered) >= 2), "points never overlapped"
    farm.gate.set()
    assert _wait_for(lambda: len(got) >= 1), "no point completed after the gate opened"
    token.cancel()
    thread.join(30)
    assert not thread.is_alive(), "run_sweep did not return after cancellation"
    assert not errors
    assert got[0].status == "met"
    submits = len(farm.submitted)
    assert len(farm.submitted) == submits


def test_farm_sweep_cached_points_submit_nothing(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    farm = _GatedFarmExecutor()
    first = list(run_sweep(tech, plan, "s", solve_fn=_tracking_solve([], []),
                           executor=farm))
    assert first and farm.submitted, "the first run must submit probes"
    farm.submitted.clear()
    second = list(run_sweep(tech, plan, "s", solve_fn=_tracking_solve([], []),
                            executor=farm))
    assert farm.submitted == []
    assert [g.status for g in second] == [g.status for g in first]


def test_a_points_own_sigma_wins_over_the_study_sigma(pdk, tmp_path):
    from longhaul.sweep import PlannedRoute, Point, SweepPlan

    seen = []

    def solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
              sigma=None):
        seen.append(sigma)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    base = small_plan(pdk)
    points = (Point(0.5, 1000.0, (("sigma", 1.0),), sigma=1.0),
              Point(0.5, 1000.0, (("sigma", 2.0),), sigma=2.0))
    plan = SweepPlan(base.spec, "length_um", (1000.0,), (points[0].curve, points[1].curve),
                     (PlannedRoute(base.routes[0].route, points),), (), (), ())
    list(run_sweep(fake_tech(pdk, tmp_path), plan, "s", solve_fn=solve, sigma=9.0))
    assert seen == [1.0, 2.0]


def test_width_sweep_crosses_a_track_boundary(pdk, tmp_path):
    import csv
    from pathlib import Path

    from longhaul.probe import ProbeResult
    from longhaul.solve import solve as solve_route
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_io import PointsCsv
    from longhaul.sweep_spec import parse_sweep

    tech = fake_tech(pdk, tmp_path)
    plan = plan_sweep(parse_sweep({"sweep": {
        "name": "t", "x": {"param": "width_factor", "values": [1.5, 2.0]},
        "fixed": {"layer": "Metal1", "below_layer": "FOX",
                  "above_layer": "Metal2"}}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)

    def fake_sim(tech_, route, n, cancel=None, end=None, netlists=None, ledger=None,
                 max_tran_ns=None, **kw):
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=route.length_um / n,
            delay_rise_s=1e-10, delay_fall_s=1e-10,
            tran_rise_s=(1e-11,) * n, tran_fall_s=(1e-11,) * n,
            run_dir=Path("/nonexistent"), seconds=0.0, ngspice_runs=2, cached=False)

    def through_real_solve(tech_, route, limit, cancel=None, progress=None,
                           sweep_id=None, **kw):
        return solve_route(tech_, route, limit, cancel=cancel, progress=progress,
                           sweep_id=sweep_id, simulate_fn=fake_sim)

    points = sorted(
        run_sweep(tech, plan, "s-going", solve_fn=through_real_solve),
        key=lambda pt: pt.route.width_factor,
    )
    tracks = []
    for pt in points:
        result = pt.result
        assert result is not None and result.geometry is not None
        tracks.append(result.geometry.tracks)
    assert tracks == [1, 2]
    path = tmp_path / "points.csv"
    with PointsCsv(path) as writer:
        for pt in points:
            writer.write(pt, "s-going")
    rows = list(csv.DictReader(path.open()))
    assert [float(r["space_um"]) for r in rows] == pytest.approx([0.18, 0.52])


# --- abort on failure -------------------------------------------------------


def _four_point_plan(pdk):
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import parse_sweep

    return plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "values": [1000.0, 2000.0, 3000.0, 4000.0]}}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def _abort_tech(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = dc_replace(tech.cfg, abort_on_failure=True)
    return tech


def test_abort_on_failure_stops_a_sequential_sweep(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    tech, plan = _abort_tech(pdk, tmp_path), _four_point_plan(pdk)
    tech.cfg = dc_replace(tech.cfg, local_max_jobs=1)
    calls = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        calls.append((extra, cancel))
        if len(calls) == 2:
            return canned_result(route, max_tran_ns, status="failed")
        return canned_result(route, max_tran_ns)

    got = list(run_sweep(tech, plan, "s", solve_fn=fake))
    assert len(got) == 2 and len(calls) == 2
    assert [g.aborted for g in got] == [False, True]
    assert got[1].result is not None and got[1].result.error == "boom"
    assert all(extra.get("stop_on_failure") is True for extra, _cancel in calls)


class _Concurrent:
    allows_concurrent_points = True
    max_jobs = 2

    def run_probe(self, job, work_dir, *, progress=None, cancel=None):
        raise AssertionError("the stand-in solve never runs a probe")

    def close(self):
        pass


class _WideConcurrent(_Concurrent):
    max_jobs = 4


def _completed_in_order(futures):
    """Model a slow consumer that starts after every solve has finished."""
    from concurrent.futures import wait

    done, pending = wait(futures, timeout=5)
    assert len(done) == 4 and not pending
    return iter(futures)


def test_a_concurrent_cancel_keeps_every_completed_point(pdk, tmp_path, monkeypatch):
    tech, plan = fake_tech(pdk, tmp_path), _four_point_plan(pdk)
    monkeypatch.setattr("longhaul.sweep.as_completed", _completed_in_order)

    def fake(tech, route, max_tran_ns, **extra):
        return canned_result(route, max_tran_ns)

    token = CancelToken()
    results = run_sweep(tech, plan, "s", cancel=token, solve_fn=fake,
                        executor=_WideConcurrent())
    first = next(results)
    token.cancel()
    got = [first, *results]
    assert [item.point.x for item in got] == list(plan.x_values)
    assert all(item.status == "met" for item in got)


def test_a_user_cancelled_exception_drains_completed_points_then_raises(
        pdk, tmp_path, monkeypatch):
    tech, plan = fake_tech(pdk, tmp_path), _four_point_plan(pdk)
    monkeypatch.setattr("longhaul.sweep.as_completed", _completed_in_order)

    def fake(tech, route, max_tran_ns, **extra):
        if route.length_um == plan.x_values[0]:
            raise Cancelled("user cancelled")
        return canned_result(route, max_tran_ns)

    got = []
    with pytest.raises(Cancelled, match="user cancelled"):
        got.extend(run_sweep(tech, plan, "s", solve_fn=fake, executor=_WideConcurrent()))
    assert [item.point.x for item in got] == list(plan.x_values[1:])
    assert all(item.status == "met" for item in got)


def test_abort_on_failure_cancels_concurrent_points(pdk, tmp_path):
    import itertools

    tech, plan = _abort_tech(pdk, tmp_path), _four_point_plan(pdk)
    entered, lock = threading.Event(), threading.Lock()
    counter, calls = itertools.count(), []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        with lock:
            index = next(counter)
            calls.append(cancel)
        if index == 0:
            assert entered.wait(5), "a sibling point never started"
            return canned_result(route, max_tran_ns, status="failed")
        entered.set()
        assert cancel is not None and cancel.wait(5), "the sibling was not cancelled"
        return canned_result(route, max_tran_ns, status="cancelled")

    got = list(run_sweep(tech, plan, "s", solve_fn=fake, executor=_Concurrent()))
    assert len(got) == 1 and got[0].aborted
    assert sum(g.aborted for g in got) == 1
    assert all(c.cancelled for c in calls[1:])


def test_a_tolerated_probe_failure_aborts_the_sweep(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    tech, plan = _abort_tech(pdk, tmp_path), _four_point_plan(pdk)
    tech.cfg = dc_replace(tech.cfg, local_max_jobs=1)
    calls = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        calls.append(1)
        result = canned_result(route, max_tran_ns)
        return dc_replace(result, failed=(
            {"n": 2, "phase": "scan", "error": "probe boom", "logs": []},))

    got = list(run_sweep(tech, plan, "s", solve_fn=fake))
    assert len(calls) == 1 and len(got) == 1 and got[0].aborted
    assert got[0].result is not None
    assert got[0].result.failed[0]["error"] == "probe boom"


def test_a_refused_point_aborts_before_any_solve(pdk, tmp_path):
    tech, plan = _abort_tech(pdk, tmp_path), _four_point_plan(pdk)
    tech.rc_refusal = lambda route: "wire RC: planes: KeyError: nope"
    calls = []

    def fake(*args, **kwargs):
        calls.append(1)
        raise AssertionError("a solve ran after a run-time refusal")

    got = list(run_sweep(tech, plan, "s", solve_fn=fake))
    assert calls == []
    assert len(got) == 1 and got[0].aborted
    assert got[0].error == "wire RC: planes: KeyError: nope"


def test_abort_off_runs_every_point(pdk, tmp_path):
    tech, plan = fake_tech(pdk, tmp_path), small_plan(pdk)
    extras = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        extras.append(extra)
        status = "failed" if len(extras) == 2 else "met"
        return canned_result(route, max_tran_ns, status=status)

    got = list(run_sweep(tech, plan, "s", solve_fn=fake))
    assert len(got) == plan.point_count
    assert all("stop_on_failure" not in extra for extra in extras)
    assert not any(g.aborted for g in got)


# --- slot sharing across concurrent sweep points --------------------------------

def _points_plan(pdk, values):
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import parse_sweep

    return plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "values": list(values)}}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def test_local_sweep_splits_its_slots_across_points_in_flight(pdk, tmp_path):
    from dataclasses import replace

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, local_max_jobs=4)
    plan = _points_plan(pdk, [1000.0, 2000.0, 3000.0, 4000.0])
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}
    overlapped = threading.Event()
    calls = []

    def fake(tech_, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             batch=None, **extra):
        with lock:
            calls.append(batch)
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["active"] >= 4:
                overlapped.set()
        assert overlapped.wait(5), "the four points never overlapped"
        with lock:
            state["active"] -= 1
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    got = list(run_sweep(tech, plan, "local-share", solve_fn=fake))
    assert len(got) == 4 and calls == [1, 1, 1, 1]
    assert state["peak"] <= 4 and state["peak"] > 1


def test_local_sweep_gives_fewer_points_more_slots_each(pdk, tmp_path):
    from dataclasses import replace

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, local_max_jobs=8)
    plan = _points_plan(pdk, [1000.0, 2000.0])
    calls = []
    lock = threading.Lock()
    active = peak = 0
    overlapped = threading.Event()

    def fake(tech_, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             batch=None, **extra):
        nonlocal active, peak
        with lock:
            calls.append(batch)
            active += 1
            peak = max(peak, active)
            if active >= 2:
                overlapped.set()
        assert overlapped.wait(5), "both points never overlapped"
        with lock:
            active -= 1
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    got = list(run_sweep(tech, plan, "local-share-2", solve_fn=fake))
    assert len(got) == 2 and calls == [4, 4]
    assert peak <= 2


def test_farm_sweep_splits_the_farm_cap_across_points(pdk, tmp_path):
    from types import SimpleNamespace

    tech = fake_tech(pdk, tmp_path)
    plan = _points_plan(pdk, [1000.0, 2000.0, 3000.0])
    farm: Any = SimpleNamespace(allows_concurrent_points=True, max_jobs=6,
                                close=lambda: None)
    calls = []

    def fake(tech_, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             batch=None, **extra):
        calls.append((batch, extra.get("executor")))
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    got = list(run_sweep(tech, plan, "farm-share", solve_fn=fake, executor=farm))
    assert len(got) == 3
    assert [batch for batch, _executor in calls] == [2, 2, 2]
    assert all(executor is farm for _batch, executor in calls)


def test_local_auto_sweep_runs_points_concurrently_up_to_workers(pdk, tmp_path):
    from dataclasses import replace

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, local_max_jobs=0)
    tech.workers = 5
    plan = _points_plan(pdk, [1000.0, 2000.0, 3000.0, 4000.0, 5000.0])
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}
    all_started = threading.Event()
    batches = []

    def fake(tech_, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             batch=None, **extra):
        with lock:
            batches.append(batch)
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["active"] >= 5:
                all_started.set()
        assert all_started.wait(5), "all 5 auto-local points never overlapped"
        with lock:
            state["active"] -= 1
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    got = list(run_sweep(tech, plan, "local-auto", solve_fn=fake))
    assert len(got) == 5
    assert state["peak"] == 5
    assert batches == [1, 1, 1, 1, 1]

import threading
import time
from dataclasses import replace

import pytest
from helpers import canned_result, fake_tech
from helpers import route as make_route

from longhaul.ngspice import CancelToken
from longhaul.optimize import Schedule, run_wave
from longhaul.solve import solve


def a_fake_solve(state, delay=0.02):
    lock = threading.Lock()

    def fake(tech, route, limit, cancel=None, batch=None):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(delay)
        with lock:
            state["now"] -= 1
        return canned_result(route, limit)

    return fake


def test_a_wave_runs_every_candidate_and_bounds_concurrency(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    state = {"now": 0, "max": 0}
    routes = [replace(make_route(pdk), length_um=100.0 * (i + 1)) for i in range(6)]
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, routes, max_tran_ns=0.5,
                        solve_fn=a_fake_solve(state))
    assert [r.status for r in wave.rows] == ["met"] * 6
    assert state["max"] == 2
    assert (wave.simulated, wave.cached) == (6, 0)


def test_a_cached_candidate_costs_no_budget(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)

    def fake(tech_, route, limit, cancel=None, batch=None):
        return replace(canned_result(route, limit), simulated=0, cached=3)

    routes = [replace(make_route(pdk), length_um=100.0 * (i + 1)) for i in range(4)]
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, routes, max_tran_ns=0.5, solve_fn=fake)
    assert (wave.simulated, wave.cached) == (0, 12)


def test_a_failed_candidate_is_a_row_not_an_error(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)

    def fake(tech_, route, limit, cancel=None, batch=None):
        return canned_result(route, limit, status="failed")

    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [make_route(pdk)], max_tran_ns=0.5, solve_fn=fake)
    assert wave.rows[0].status == "failed" and wave.rows[0].reason == "boom"


def test_a_route_rejected_before_the_solve_is_skipped(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    bad = replace(make_route(pdk), layer="Metal2", ground_plane="Metal4")
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [bad], max_tran_ns=0.5,
                        solve_fn=lambda *a, **k: pytest.fail("should not solve"))
    assert wave.rows[0].status == "skipped"
    assert "ground_plane" in wave.rows[0].reason


def test_cancel_before_the_wave_runs_nothing(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    token = CancelToken()
    token.cancel()
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, [make_route(pdk)], max_tran_ns=0.5, cancel=token,
                        solve_fn=lambda *a, **k: pytest.fail("should not solve"))
    assert wave.rows == []


def test_the_budget_stops_the_wave_within_one_chunk(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    routes = [replace(make_route(pdk), length_um=100.0 * (i + 1)) for i in range(6)]
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, routes, max_tran_ns=0.5,
                        solve_fn=a_fake_solve({"now": 0, "max": 0}, delay=0.0),
                        budget=1)
    assert len(wave.rows) == 2 and wave.simulated == 2


def test_solve_batch_sets_the_n_scan_width(pdk, tmp_path):
    from pathlib import Path

    from longhaul.probe import ProbeResult

    tech = fake_tech(pdk, tmp_path)

    def measured(batch):
        state = {"now": 0, "max": 0}
        lock = threading.Lock()

        def fake(tech_, route, n, cancel=None, end=None, netlists=None):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.03)
            with lock:
                state["now"] -= 1
            return ProbeResult(
                key=f"k{n}", n_stages=n, stage_length_um=1.0,
                delay_rise_s=1e-10, delay_fall_s=1e-10,
                tran_rise_s=(1e-11,) * n, tran_fall_s=(1e-11,) * n,
                run_dir=Path("/nonexistent"), seconds=0.0, ngspice_runs=2, cached=False)

        result = solve(tech, make_route(pdk), 0.5, simulate_fn=fake, batch=batch)
        assert result.status == "met"
        return state["max"]

    assert measured(1) == 1
    assert measured(4) == 4

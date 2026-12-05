import dataclasses
import json
import math
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from helpers import fake_tech, route as make_route
from longhaul import outputs
from longhaul.cache import run_settings
from longhaul.errors import Cancelled, RouteError, SimulationFailed
from longhaul.model import default_route
from longhaul.ngspice import CancelToken
from longhaul.probe import ProbeResult, simulate
from longhaul.solve import solve


@pytest.fixture
def tmp_tech(pdk, tmp_path):
    t = fake_tech(pdk, tmp_path)
    t.cfg = dataclasses.replace(pdk.cfg, max_stages=8)
    t.workers = 4
    return t


@pytest.fixture
def route(pdk):
    return make_route(pdk)


def fake(curve, seen=None, cached=False, fail=None, logs=None, on_call=None):
    """A simulate() stand-in. `cached` is a bool or the set of N served from cache; like a
    real cached probe, a cached one still reports the ngspice runs that produced it."""
    lock = threading.Lock()

    def sim(tech, route, n, cancel=None):
        if seen is not None:
            with lock:
                seen.append(n)
        if on_call is not None:
            on_call(n)
        if fail is not None and n in fail:
            if isinstance(fail[n], BaseException):
                raise fail[n]
            raise SimulationFailed(fail[n], logs.get(n) if logs else None)
        t = curve[n] * 1e-12
        hit = n in cached if isinstance(cached, (set, frozenset)) else cached
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=1.0, delay_rise_s=1e-9,
            delay_fall_s=1e-9, tran_rise_s=(t,) * n, tran_fall_s=(t,) * n,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=hit)

    return sim


def test_to_json_carries_every_registry_name(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake({1: 10, 2: 30}))
    doc = r.to_json()
    assert set(outputs.names()) <= set(doc)
    assert doc["n_stages"] == outputs.values(r)["n_stages"] == 1
    # No absolute floor: the default abs=1e-12 would pass a nanosecond value
    # that is wrong by a factor of two.
    assert doc["delay_worst_s"] == pytest.approx(1e-9, rel=1e-9, abs=0.0)
    assert doc["repeaters"] == 0
    assert doc["polarity_fix"] == "none"
    json.dumps(doc)


def test_to_json_without_a_probe_is_all_none(tmp_tech, route):
    r = solve(tmp_tech, route, 1e-12, simulate_fn=fake({n: 10 for n in range(1, 9)}))
    assert r.status == "cannot_meet" and r.probe is None
    doc = r.to_json()
    assert set(outputs.names()) <= set(doc)
    assert all(doc[name] is None for name in outputs.names())


def test_wire_warmed_once_before_any_probe(tmp_tech, route):
    calls = []
    real_wire = tmp_tech.wire
    lock = threading.Lock()

    def wire(r):
        with lock:
            calls.append("wire")
        return real_wire(r)

    tmp_tech.wire = wire
    inner = fake({n: 10 for n in range(1, 9)})

    def sim(tech, r, n, cancel=None):
        with lock:
            calls.append("sim")
        return inner(tech, r, n, cancel)

    solve(tmp_tech, route, 0.05, simulate_fn=sim)
    assert calls[0] == "wire" and calls.count("wire") == 1
    assert "sim" in calls


def test_non_monotonic_returns_smallest_pass(tmp_tech, route):
    curve = {1: 50, 2: 30, 3: 18, 4: 22, 5: 19, 6: 17, 7: 16, 8: 15}
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake(curve))
    assert (r.status, r.n_stages) == ("met", 3)
    assert r.cell_count == 3 and r.cell_area_um2 > 0


def test_pass_hidden_behind_later_fail(tmp_tech, route):
    curve = {1: 50, 2: 40, 3: 30, 4: 25, 5: 19, 6: 21, 7: 18, 8: 17}
    assert solve(tmp_tech, route, 0.020, simulate_fn=fake(curve)).n_stages == 5


def test_whole_batch_evaluated(tmp_tech, route):
    seen = []
    solve(tmp_tech, route, 0.020, simulate_fn=fake({1: 10, 2: 30}, seen))
    assert sorted(seen) == [1, 2]


def test_cannot_meet_after_all_counts(tmp_tech, route):
    curve = {n: 30 - n for n in range(1, 9)}
    r = solve(tmp_tech, route, 0.010, simulate_fn=fake(curve))
    assert (r.status, r.best_n, r.best_worst_tran_s) == ("cannot_meet", 8, pytest.approx(22e-12))
    assert len(r.probe_keys) == 8
    assert r.cell_count is None and r.n_stages is None


def test_records_every_solve(tmp_tech, route):
    solve(tmp_tech, route, 0.020, simulate_fn=fake({1: 10, 2: 10}, cached=True))
    rec = json.loads((tmp_tech.cache_dir / "solves.jsonl").read_text().splitlines()[-1])
    assert rec["status"] == "met" and rec["n_stages"] == 1 and rec["probe_keys"]
    assert rec["cached"] == 2 and rec["simulated"] == 0 and rec["timestamp"]
    assert rec["ngspice_runs"] == 0
    assert rec["settings"] == run_settings(tmp_tech)


def test_invalid_route_raises(tmp_tech, route):
    with pytest.raises(RouteError):
        solve(tmp_tech, replace(route, length_um=-1.0), 0.5, simulate_fn=fake({}))
    assert not (tmp_tech.cache_dir / "solves.jsonl").exists()


def test_cancel(tmp_tech, route):
    tok = CancelToken()
    tok.cancel()
    r = solve(tmp_tech, route, 0.5, cancel=tok, simulate_fn=fake({1: 10}))
    assert r.status == "cancelled"
    assert (tmp_tech.cache_dir / "solves.jsonl").exists()


def test_failed_reports_first_message(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "boom", 2: "bang"}))
    assert (r.status, r.error) == ("failed", "boom")


def test_failed_carries_first_log_paths(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "x", 2: "y"},
                               logs={1: [Path("/tmp/a.log")], 2: [Path("/tmp/b.log")]}))
    assert r.error_logs == ("/tmp/a.log",)
    assert r.to_json()["error_logs"] == ["/tmp/a.log"]


def test_cancelled_probe_gives_cancelled(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={2: Cancelled("cancelled")}))
    assert r.status == "cancelled"


def test_cancelled_is_a_type_not_a_message(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "cancelled"}))
    assert (r.status, r.error) == ("failed", "cancelled")


def test_runs_count_only_this_solve_and_keys_record_cached(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake({1: 50, 2: 10}, cached={1}))
    assert (r.status, r.n_stages) == ("met", 2)
    assert r.ngspice_runs == 2 and (r.simulated, r.cached) == (1, 1)
    assert list(r.probe_keys) == [{"n": 1, "key": "k1", "cached": True},
                                  {"n": 2, "key": "k2", "cached": False}]
    rec = json.loads((tmp_tech.cache_dir / "solves.jsonl").read_text().splitlines()[-1])
    assert rec["probe_keys"] == [{"n": 1, "key": "k1", "cached": True},
                                 {"n": 2, "key": "k2", "cached": False}]


def test_best_n_ties_go_to_the_smaller_n(tmp_tech, route):
    curve = {1: 40, 2: 25, 3: 30, 4: 25, 5: 26, 6: 27, 7: 28, 8: 29}
    r = solve(tmp_tech, route, 0.010, simulate_fn=fake(curve))
    assert (r.status, r.best_n) == ("cannot_meet", 2)


def test_failure_above_the_first_pass_does_not_mask_it(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake({1: 10, 2: 50}, fail={2: "boom"}))
    assert (r.status, r.n_stages, r.error) == ("met", 1, None)


def test_failure_below_the_first_pass_fails(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 10}, fail={1: "boom"},
                               logs={1: [Path("/tmp/a.log")]}))
    assert (r.status, r.n_stages, r.error) == ("failed", None, "boom")
    assert r.error_logs == ("/tmp/a.log",)


def test_cancelled_beats_failed(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "boom", 2: Cancelled("cancelled")}))
    assert (r.status, r.error) == ("cancelled", None)


def test_token_cancelled_during_first_batch_stops_before_the_second(tmp_tech, route):
    tok = CancelToken()
    seen = []

    def cancel_on_first(n):
        if n == 1:
            tok.cancel()

    r = solve(tmp_tech, route, 0.010, cancel=tok,
              simulate_fn=fake({n: 50 for n in range(1, 9)}, seen, on_call=cancel_on_first))
    assert r.status == "cancelled"
    assert sorted(seen) == [1, 2]


def test_progress(tmp_tech, route):
    msgs = []
    solve(tmp_tech, route, 0.020, progress=msgs.append, simulate_fn=fake({1: 10, 2: 10}))
    assert "probing N=1..2" in msgs and any(m.startswith("N=1: worst") for m in msgs)


@pytest.mark.slow
def test_real_solve_meets_limit(tech):
    r = solve(tech, replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=3000.0), 0.5)
    assert r.status == "met" and r.probe.worst_tran_s() <= 0.5e-9
    if r.n_stages > 1:
        smaller = simulate(tech, r.route, r.n_stages - 1)
        assert smaller.worst_tran_s() > 0.5e-9


@pytest.mark.slow
def test_weak_driver_on_wide_wire_does_not_fail(tech):
    # buf_1 on a 10x-wide wire (2 cuts): the driver's R*C needs far more than the wire's RC.
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), drive=1,
                width_factor=10.0, via_cuts=2, length_um=5000.0)
    for n in (1, 2):
        p = simulate(tech, r, n)
        assert math.isfinite(p.worst_tran_s()) and p.worst_tran_s() > 0
    res = solve(tech, r, 2.5)
    assert res.status in ("met", "cannot_meet"), res.error

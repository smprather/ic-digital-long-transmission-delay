import dataclasses
import json
import math
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from helpers import cycle_values, fake_tech, patch_runner
from helpers import route as make_route

from longhaul import outputs
from longhaul import probe as probe_module
from longhaul.cache import run_settings
from longhaul.errors import Cancelled, RouteError, SimulationFailed
from longhaul.model import default_route
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.probe import ProbeResult, simulate
from longhaul.solve import solve as _solve


def solve(tech, route, max_tran_ns, *args, **kwargs):
    """Call the real solve, injecting a test-pinned configured start when asked."""
    import longhaul.solve as solve_module

    seed = getattr(tech, "_test_seed", None)
    sim = kwargs.get("simulate_fn")
    if seed is not None and "seed_fn" not in kwargs and sim is not solve_module.simulate:
        kwargs["seed_fn"] = lambda *_: seed
    return _solve(tech, route, max_tran_ns, *args, **kwargs)


@pytest.fixture
def tmp_tech(pdk, tmp_path):
    t = fake_tech(pdk, tmp_path)
    t.cfg = dataclasses.replace(pdk.cfg, max_stages=8)
    t.workers = 4
    wire, netlists = t.wire, t.cell_netlists
    t.wire = lambda route, end_cell=None, cancel=None: wire(route, end_cell)
    t.cell_netlists = lambda cells, cancel=None: netlists(cells)
    return t


def pin_start(tech, k):
    """A copy of the fake Tech whose configured search starts at N=k."""
    import types
    return types.SimpleNamespace(**{**vars(tech), "_test_seed": k})


@pytest.fixture
def scan_one_tech(tmp_tech):
    """A pinned start at N=1, for tests of a scan that begins at 1."""
    return pin_start(tmp_tech, 1)


@pytest.fixture
def route(pdk):
    return make_route(pdk)


def replace_tech(tech, **changes):
    """The fake Tech (a SimpleNamespace) with its config replaced."""
    import types
    return types.SimpleNamespace(**{**vars(tech),
                                    "cfg": dataclasses.replace(tech.cfg, **changes)})


def fake(curve, seen=None, cached=False, fail=None, logs=None, on_call=None, default=30):
    """A simulate() stand-in. `cached` is a bool or the set of N served from cache; like a
    real cached probe, a cached one still reports the ngspice runs that produced it.
    An N missing from `curve` gets `default` ps, since a batch probes more counts than
    the test names."""
    lock = threading.Lock()

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        if seen is not None:
            with lock:
                seen.append(n)
        if on_call is not None:
            on_call(n)
        if fail is not None and n in fail:
            if isinstance(fail[n], BaseException):
                raise fail[n]
            raise SimulationFailed(fail[n], logs.get(n) if logs else None)
        t = curve.get(n, default) * 1e-12
        hit = n in cached if isinstance(cached, (set, frozenset)) else cached
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=1.0, delay_rise_s=1e-9,
            delay_fall_s=1e-9, tran_rise_s=(t,) * n, tran_fall_s=(t,) * n,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=hit)

    return sim


def test_to_json_carries_every_registry_name(tmp_tech, route):
    r = solve(tmp_tech, route, 0.020,
              simulate_fn=fake({n: 10 for n in range(1, 9)}))
    doc = r.to_json()
    assert set(outputs.names()) <= set(doc)
    assert doc["n_stages"] == outputs.values(r)["n_stages"] == 1
    # No absolute floor: the default abs=1e-12 would pass a nanosecond value
    # that is wrong by a factor of two.
    assert doc["delay_worst_s"] == pytest.approx(1e-9, rel=1e-9, abs=0.0)
    assert doc["delay_worst_s"] == exact(max(r.probe.delay_rise_s, r.probe.delay_fall_s))
    assert doc["polarity_fix"] is None  # a buffer needs no fix
    json.dumps(doc)


def test_solve_records_track_geometry(tmp_tech, route):
    from longhaul.model import track_geometry

    expected = track_geometry(tmp_tech.stack, route)
    met = solve(tmp_tech, route, 0.020,
                simulate_fn=fake({n: 10 for n in range(1, 9)}))
    assert met.status == "met"
    assert met.geometry == expected
    assert met.to_json()["geometry"]["space_um"] == pytest.approx(expected.space_um)
    unmet = solve(tmp_tech, route, 1e-12, simulate_fn=fake({n: 10 for n in range(1, 9)}))
    assert unmet.status == "cannot_meet"
    assert unmet.geometry == expected


def test_to_json_without_a_probe_is_all_none(tmp_tech, route):
    r = solve(tmp_tech, route, 1e-12, simulate_fn=fake({n: 10 for n in range(1, 9)}))
    assert r.status == "cannot_meet" and r.probe is None
    doc = r.to_json()
    assert set(outputs.names()) <= set(doc)
    # The geometry outputs read the route alone, so they survive a missing probe.
    geometry_names = (
        "min_space_um", "space_um", "um_per_bit", "tracks_per_bit",
        "track_pitch_um", "route_area_per_mm_um2",
    )
    assert all(doc[name] is None for name in outputs.names() if name not in geometry_names)
    assert all(doc[name] is not None for name in geometry_names)


def test_wire_warmed_once_before_any_probe(tmp_tech, route):
    calls = []
    real_wire = tmp_tech.wire
    lock = threading.Lock()

    def wire(r, end_cell=None, cancel=None):
        with lock:
            calls.append("wire")
        return real_wire(r, end_cell)

    tmp_tech.wire = wire
    inner = fake({n: 10 for n in range(1, 9)})

    def sim(tech, r, n, cancel=None, ledger=None, max_tran_ns=None):
        with lock:
            calls.append("sim")
        return inner(tech, r, n, cancel)

    solve(tmp_tech, route, 0.05, simulate_fn=sim)
    assert calls[0] == "wire" and calls.count("wire") == 1
    assert "sim" in calls


def test_solve_extracts_the_cells_before_the_first_probe(tmp_tech, route):
    events = []
    lock = threading.Lock()
    real = tmp_tech.cell_netlists

    def netlists(cells, cancel=None):
        with lock:
            events.append(("netlists", tuple(c.name for c in cells)))
        return real(cells)

    tmp_tech.cell_netlists = netlists
    inner = fake({n: 10 for n in range(1, 9)})

    def sim(tech, r, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        with lock:
            events.append(("sim", n))
        return inner(tech, r, n, cancel)

    solve(tmp_tech, route, 0.05, simulate_fn=sim)
    assert events[0] == ("netlists", ("sg13cmos5l_buf_4",))
    assert events[1][0] == "sim"


def test_non_monotonic_returns_smallest_pass(scan_one_tech, route):
    curve = {1: 50, 2: 30, 3: 18, 4: 22, 5: 19, 6: 17, 7: 16, 8: 15}
    r = solve(scan_one_tech, route, 0.020, simulate_fn=fake(curve))
    assert (r.status, r.n_stages) == ("met", 3)
    assert r.cell_count == 3 and r.cell_area_um2 > 0


def test_pass_hidden_behind_later_fail(scan_one_tech, route):
    curve = {1: 50, 2: 40, 3: 30, 4: 25, 5: 19, 6: 21, 7: 18, 8: 17}
    assert solve(scan_one_tech, route, 0.020, simulate_fn=fake(curve)).n_stages == 5


def test_configured_wary_cannot_meet_probes_the_geometric_round_and_stops(
        tmp_tech, route):
    seen = []
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake({n: 50 for n in range(1, 9)}, seen))
    assert r.status == "cannot_meet"
    # The default local slot budget is all 4 workers, so round 1 queues the
    # four-count geometric spread [1, 2, 4, 8]; max_stages failing decides it.
    # N=8 alone makes the bracket unsatisfiable, so if it finishes before other
    # window probes start, those are cancelled before they run: which of 1/2/4
    # get recorded is a scheduling race, but all seen counts are in the spread.
    assert 8 in seen and set(seen) <= {1, 2, 4, 8}


def test_cannot_meet_after_all_counts(tmp_tech, route):
    curve = {n: 30 - n for n in range(1, 9)}
    r = solve(tmp_tech, route, 0.010, simulate_fn=fake(curve))
    assert (r.status, r.best_n, r.best_worst_tran_s) == (
        "cannot_meet", 8, pytest.approx(22e-12, rel=1e-9, abs=0.0))
    # Four-slot initial spread is [1, 2, 4, 8]; all fail, and N=8 alone proves
    # cannot_meet, so the other three may be cancelled before starting depending
    # on which probe finishes first.
    ns = {k["n"] for k in r.probe_keys}
    assert 8 in ns and ns <= {1, 2, 4, 8}
    assert 1 <= len(r.probe_keys) <= 4
    assert r.cell_count is None and r.n_stages is None


def test_records_every_solve(tmp_tech, route):
    # Monotone curve: smallest pass is 2 from any start; every probe is cached.
    curve = {1: 50, **{n: 10 for n in range(2, 9)}}
    solve(tmp_tech, route, 0.020, simulate_fn=fake(curve, cached=True), batch=1)
    rec = json.loads((tmp_tech.cache_dir / "solves.jsonl").read_text().splitlines()[-1])
    assert rec["status"] == "met" and rec["n_stages"] == 2 and rec["probe_keys"]
    assert rec["cached"] == len(rec["probe_keys"]) and rec["simulated"] == 0 and rec["timestamp"]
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


def test_failed_reports_first_message(tmp_tech, route, monkeypatch):
    # Seed pinned at 2: one round probes N=1 and N=2 and both fail; the lower
    # count's message is the one reported.
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "boom", 2: "bang"}))
    assert (r.status, r.error) == ("failed", "boom")


def test_failed_carries_first_log_paths(tmp_tech, route, monkeypatch):
    # Seed pinned at 2: N=1 and N=2 fail in one round; the lower count's logs win.
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "x", 2: "y"},
                               logs={1: [Path("/tmp/a.log")], 2: [Path("/tmp/b.log")]}))
    assert r.error_logs == ("/tmp/a.log",)
    assert r.to_json()["error_logs"] == ["/tmp/a.log"]


def test_cancelled_probe_gives_cancelled(tmp_tech, route, monkeypatch):
    # Seed pinned at 2: the first window probes N=1,2, so the Cancelled from
    # the N=2 probe is the one that surfaces.
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={2: Cancelled("cancelled")}))
    assert r.status == "cancelled"


def test_cancelled_is_a_type_not_a_message(tmp_tech, route, monkeypatch):
    # Seed pinned at 1: the first count probed fails with the message
    # "cancelled" as text, which is a failure, not a cancellation.
    r = solve(_seeded(monkeypatch, tmp_tech, 1), route, 0.020,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "cancelled"}))
    assert (r.status, r.error) == ("failed", "cancelled")


def test_runs_count_only_this_solve_and_keys_record_cached(tmp_tech, route):
    # Monotone curve (smallest pass 2 from any start); only N=1 is cached.
    curve = {1: 50, **{n: 10 for n in range(2, 9)}}
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake(curve, cached={1}))
    assert (r.status, r.n_stages) == ("met", 2)
    # Only this solve's uncached probes count their runs (2 each in fake()).
    assert r.cached == 1 and r.simulated == len(r.probe_keys) - 1
    assert r.ngspice_runs == 2 * r.simulated
    cached_by_n = {k["n"]: k["cached"] for k in r.probe_keys}
    assert cached_by_n[1] is True
    assert all(cached is False for n, cached in cached_by_n.items() if n != 1)
    rec = json.loads((tmp_tech.cache_dir / "solves.jsonl").read_text().splitlines()[-1])
    assert rec["probe_keys"] == list(r.probe_keys)


def test_best_n_ties_go_to_the_smaller_n(tmp_tech, route, monkeypatch):
    # Seed pinned at 2: the probing then reaches both tied counts (2 and 4
    # at 25 ps), which the tie-break must choose between.
    curve = {1: 40, 2: 25, 3: 30, 4: 25, 5: 26, 6: 27, 7: 28, 8: 29}
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.010, simulate_fn=fake(curve))
    assert (r.status, r.best_n) == ("cannot_meet", 2)


def test_failure_above_the_first_pass_does_not_mask_it(scan_one_tech, route):
    r = solve(scan_one_tech, route, 0.020, simulate_fn=fake({1: 10, 2: 50}, fail={2: "boom"}))
    assert (r.status, r.n_stages, r.error) == ("met", 1, None)


def test_failure_below_the_first_pass_fails(scan_one_tech, route):
    r = solve(scan_one_tech, route, 0.020,
              simulate_fn=fake({1: 50, 2: 10}, fail={1: "boom"},
                               logs={1: [Path("/tmp/a.log")]}))
    assert (r.status, r.n_stages, r.error) == ("failed", None, "boom")
    assert r.error_logs == ("/tmp/a.log",)


def test_cancelled_beats_failed(tmp_tech, route, monkeypatch):
    # Seed pinned at 2, so the first window probes N=1,2 together: dispatch
    # stops on the cancel, and cancelled must win over the N=1 failure.
    token = CancelToken()

    def cancel_on_call(n):
        token.cancel()

    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020, cancel=token,
              simulate_fn=fake({1: 50, 2: 50}, fail={1: "boom", 2: Cancelled("cancelled")},
                               on_call=cancel_on_call))
    assert (r.status, r.error) == ("cancelled", None)


def test_cancel_during_a_round_stops_before_the_next_round(tmp_tech, route, monkeypatch):
    # Seed pinned at 1: the first window is N=1..3 and its first probe cancels
    # the token, so no count from the next round may be probed.
    tok = CancelToken()
    seen = []

    def cancel_on_first(n):
        if n == 1:
            tok.cancel()

    r = solve(_seeded(monkeypatch, tmp_tech, 1), route, 0.010, cancel=tok,
              simulate_fn=fake({n: 50 for n in range(1, 9)}, seen, on_call=cancel_on_first))
    assert r.status == "cancelled"
    assert 1 in seen and set(seen) <= {1, 2, 3}


def test_progress(tmp_tech, route, monkeypatch):
    # Seed pinned at 2 with all four local slots: the first window covers the
    # widened range N=1..4, and the completed probes report their own lines.
    msgs = []
    solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020, progress=msgs.append,
          simulate_fn=fake({1: 10, 2: 10}))
    assert "simulating N=1..4" in msgs
    assert any(m.startswith("N=1: worst") for m in msgs)


@pytest.mark.slow
def test_real_solve_meets_limit(tech):
    # mesh=1e6: the asserts are relative (chosen N meets the limit,
    # N-1 does not), not absolute delays, and one pi per span is much
    # cheaper to simulate.
    tech = replace(tech, cfg=replace(tech.cfg, mesh=1e6))
    r = solve(tech, replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=3000.0), 0.5)
    assert r.status == "met" and r.probe.worst_tran_s() <= 0.5e-9
    if r.n_stages > 1:
        smaller = simulate(tech, r.route, r.n_stages - 1, max_tran_ns=0.5)
        assert smaller.worst_tran_s() > 0.5e-9


@pytest.mark.slow
def test_weak_driver_on_wide_wire_does_not_fail(tech):
    # mesh=1e6: asserts are finiteness/status only, not wire accuracy.
    tech = replace(tech, cfg=replace(tech.cfg, mesh=1e6))
    # buf_1 on a 10x-wide wire (2 cuts): the driver's R*C needs far more than the wire's RC.
    # 500 um (not 5000) at a 14 ns period: the pre-driver's short stimulus
    # ramp leaves a 7 ns half-window for the ~5.5 ns delay to settle; asserts
    # are finiteness/status only.
    from longhaul.sides import SideRoutes

    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), drive=1,
                width_factor=10.0, via_cuts=2, length_um=500.0,
                sides=SideRoutes(period_ns=14.0))
    # At N=1 and N=2 a single stage may not settle inside the 14 ns cycle
    # windows; where a count settles it must report a finite transition.
    for n in (1, 2):
        p = simulate(tech, r, n)
        if p.infeasible is None:
            assert math.isfinite(p.worst_tran_s()) and p.worst_tran_s() > 0
    res = solve(tech, r, 1.0)
    assert res.status in ("met", "cannot_meet"), res.error


# --- Task 11: polarity fixes, route facts and flat outputs ---------------------


def exact(value):
    return pytest.approx(value, rel=1e-9, abs=0.0)


@pytest.fixture
def inv_route(pdk):
    return make_route(pdk, family="inv", drive=4)


def fake_polarity(curve, restorer=None, seen=None, wave=None, fail=None, logs=None):
    """A simulate() stand-in that also answers the restorer end.

    `curve[n]` is the worst transition in ps for the base end; `restorer[n]` the
    same for the restorer end, with its delay. `wave[n]` overrides delays.
    `fail[(n, kind)]` makes that probe raise, with `logs[(n, kind)]` as its logs.
    """
    restorer = restorer or {}
    seen = seen if seen is not None else []
    fail = fail or {}
    logs = logs or {}
    lock = threading.Lock()

    def delays(n, end_kind):
        if wave and (n, end_kind) in wave:
            return wave[(n, end_kind)]
        base = 1e-9 + n * 1e-10
        return (base, base + 1e-11)

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        kind = end.kind if end is not None else "base"
        with lock:
            seen.append((n, kind))
        if (n, kind) in fail:
            raise SimulationFailed(fail[(n, kind)], logs.get((n, kind)))
        table = restorer if kind == "restorer" else curve
        t = table.get(n, 30) * 1e-12
        d_rise, d_fall = delays(n, kind)
        if kind == "restorer":
            transitions = (t,) * n + (t,)
        else:
            transitions = (t,) * n
        return ProbeResult(
            key=f"k{n}{'-r' if kind == 'restorer' else ''}", n_stages=n,
            stage_length_um=1.0, delay_rise_s=d_rise, delay_fall_s=d_fall,
            tran_rise_s=transitions, tran_fall_s=transitions,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False,
            end_kind=kind or ("end_load" if route.end_load else "open"),
            end_cell="sg13cmos5l_inv_2" if kind == "restorer" else "sg13cmos5l_buf_4",
            end_fanout=end.fanout if end is not None else 1)

    return sim


def _infeasible(probe, reason="rise-input window: stage 1 end does not reach the "
                              "delay target by 2.6 ns"):
    """A probe result in the infeasible active shape."""
    return replace(probe, infeasible=reason, delay_rise_s=0.0,
                   delay_fall_s=0.0, tran_rise_s=(), tran_fall_s=(),
                   stage_delay_rise_s=(), stage_delay_fall_s=(),
                   stage_sigma_rise_early_s=(), stage_sigma_rise_late_s=(),
                   stage_sigma_fall_early_s=(), stage_sigma_fall_late_s=(),
                   energy_rise_j=None, energy_fall_j=None,
                   i_init_rise_a=1e-6, i_init_fall_a=1e-6)


def fake_with_infeasible(curve, infeasible_at=(), **kwargs):
    """fake() with some counts answered by an infeasible active probe."""
    base = fake(curve, **kwargs)

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None,
            max_tran_ns=None):
        probe = base(tech, route, n, cancel, end=end, netlists=netlists,
                     ledger=ledger, max_tran_ns=max_tran_ns)
        return _infeasible(probe) if n in infeasible_at else probe

    return sim


def test_infeasible_counts_are_skipped_not_failed(scan_one_tech, route):
    from longhaul.sides import SideRoutes

    active = replace(route, sides=SideRoutes(period_ns=5.0))
    lines: list[str] = []
    sim = fake_with_infeasible({1: 50, 2: 40, 3: 18}, infeasible_at={1, 2})
    r = solve(scan_one_tech, active, 0.020, simulate_fn=sim, progress=lines.append)

    assert (r.status, r.n_stages) == ("met", 3)
    assert any(line.startswith("N=1: infeasible at 5 ns (") for line in lines)
    assert any(line.startswith("N=2: infeasible at 5 ns (") for line in lines)


def test_all_infeasible_is_cannot_meet_with_a_warning(tmp_tech, route):
    from longhaul.sides import SideRoutes

    active = replace(route, sides=SideRoutes(period_ns=5.0))
    sim = fake_with_infeasible({}, infeasible_at=set(range(1, 9)))
    r = solve(tmp_tech, active, 0.020, simulate_fn=sim)

    assert r.status == "cannot_meet"
    assert r.best_n is None and r.best_worst_tran_s is None
    # The warning names the counts probed (derived from probe_keys, not the estimate).
    probed = sorted(k["n"] for k in r.probe_keys)
    assert probed
    warning = "[sides] infeasible at the 5 ns period: N=" + ", ".join(str(n) for n in probed)
    assert warning in r.warnings


def test_period_shorter_than_the_ramp_is_a_route_error(tmp_tech, route):
    from longhaul.sides import SideRoutes

    active = replace(route, sides=SideRoutes(period_ns=0.01))
    with pytest.raises(RouteError, match=r"^sides\.period_ns: half the period"):
        solve(tmp_tech, active, 0.020, simulate_fn=fake({1: 10}))


def test_an_infeasible_restorer_is_not_used(tmp_tech, inv_route):
    from longhaul.sides import SideRoutes

    active = replace(inv_route, sides=SideRoutes(period_ns=5.0))
    base = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15})

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None,
            max_tran_ns=None):
        probe = base(tech, route, n, cancel, end=end, netlists=netlists,
                     ledger=ledger, max_tran_ns=max_tran_ns)
        if end is not None and end.kind == "restorer":
            return _infeasible(probe)
        return probe

    r = solve(tmp_tech, active, 0.020, simulate_fn=sim)

    assert (r.n_stages, r.polarity_fix) == (4, "even")
    assert any(w.startswith(
        "[polarity] the restorer probe at N=3 is infeasible at the 5 ns period (")
        for w in r.warnings)


CURVE_A = {n: 100 - 10 * n for n in range(1, 9)}  # answer 6 at a 0.045 ns limit
CURVE_B = {1: 90}  # answer 2 at a 0.045 ns limit (default 20 ps elsewhere)
CURVE_K = {n: 300 / n for n in range(1, 9)}  # 300/N ps: answer 7 at 0.045 ns


def _seeded(monkeypatch, tech, k):
    """Pin the configured search's start to k."""
    return pin_start(tech, k)


def _recording(base, seen):
    def sim(tech, route, n, cancel=None, **extra):
        seen.append(n)
        return base(tech, route, n, cancel, **extra)

    return sim


def test_aimed_seed_below_the_answer(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 4), route, 0.045, simulate_fn=sim, batch=2)

    assert r.n_stages == 7 and r.start_n == 4
    assert set(seen) == {3, 4, 6, 7}


@pytest.mark.parametrize(("override", "start"), [(8, 8), (None, 1)])
def test_aimed_seed_hook_changes_only_the_start(tmp_tech, route, monkeypatch, override, start):
    def seed_fn(cell, wire, candidate_route, limit, max_stages):
        assert cell.name and wire.r_ohm_per_um > 0
        assert (candidate_route, limit, max_stages) == (route, 0.045, 8)
        return override

    seen = []
    r = solve(_seeded(monkeypatch, tmp_tech, 4), route, 0.045,
              simulate_fn=_recording(fake(CURVE_K), seen), batch=1, seed_fn=seed_fn)

    assert seen[0] == r.start_n == start
    assert (r.status, r.n_stages) == ("met", 7)
    assert {6, 7} <= set(seen)


@pytest.mark.parametrize(("seed_n", "met"), [(6, False), (7, True), (8, True), (None, None)])
def test_fast_seed_records_configured_agreement(tmp_tech, route, monkeypatch, seed_n, met):
    from longhaul import coarse_search
    from longhaul.gui.state import solve_result_from_json, solve_result_to_json

    class CoarseSearch:
        def __init__(self, *_args, ledger=None, **_kwargs):
            self.ledger = ledger
            self.probes = [6, 7]
            self.fallback = "cannot_meet" if seed_n is None else None

        def __call__(self, *_args):
            if self.ledger is not None:
                for _ in range(50):
                    self.ledger.admit_search_probe()
            return seed_n

    monkeypatch.setattr(coarse_search, "FastStageSeed", CoarseSearch)
    tech = pin_start(tmp_tech, 4)
    tech.tmp_dir = tech.cache_dir / "tmp"
    sim = fake(CURVE_K)
    # A default solve (not an injected test double) runs the coarse pass.
    monkeypatch.setattr("longhaul.solve.simulate", sim)
    result = solve(tech, route, 0.045, simulate_fn=sim, batch=1)

    assert (result.status, result.n_stages, result.start_n) == (
        "met", 7, seed_n if seed_n is not None else 1)
    expected = {"seed_n": seed_n, "coarse_probes": 2,
                "fallback": "cannot_meet" if seed_n is None else None,
                "configured_met": met, "configured_min_n": 7,
                "decision": "configured_search" if seed_n is None else "coarse_start",
                "verified_counts": (), "tran_worst_s": ()}
    assert result.to_json()["fast_seed"] == expected
    # Coarse runs stay in fast_seed.coarse_probes, not in simulated.
    assert result.simulated == len(result.probe_keys) and result.cached == 0
    saved = json.loads((tech.cache_dir / "solves.jsonl").read_text().splitlines()[-1])
    assert saved["fast_seed"] == {**expected,
                                  "verified_counts": list(expected["verified_counts"]),
                                  "tran_worst_s": list(expected["tran_worst_s"])}
    assert solve_result_from_json(solve_result_to_json(result)).fast_seed == result.fast_seed


def test_coarse_measurements_reach_configured_decks_and_persist(
        tmp_tech, route, monkeypatch):
    from longhaul import coarse_search
    from longhaul.gui.state import solve_result_from_json, solve_result_to_json

    measured = {4: 4e-10, 5: 5e-10}

    class CoarseSearch:
        def __init__(self, *_args, **_kwargs):
            self.probes = [4, 5]
            self.fallback = None
            self.tran_worst_s = dict(measured)
            self.warnings = []

        def __call__(self, *_args):
            return 4

    monkeypatch.setattr(coarse_search, "FastStageSeed", CoarseSearch)
    seen = []
    inner = fake(CURVE_K)

    def configured(tech, route_, n, cancel=None, **extra):
        seen.append(extra.pop("coarse_tran_s", None))
        return inner(tech, route_, n, cancel, **extra)

    monkeypatch.setattr("longhaul.solve.simulate", configured)
    r = solve(tmp_tech, route, 0.045, simulate_fn=configured, batch=1)
    assert r.status == "met"
    assert seen and all(mapping == measured for mapping in seen)
    assert r.fast_seed is not None
    assert r.fast_seed.tran_worst_s == ((4, 4e-10), (5, 5e-10))
    loaded = solve_result_from_json(json.loads(json.dumps(solve_result_to_json(r))))
    assert loaded.fast_seed is not None
    assert loaded.fast_seed.tran_worst_s == r.fast_seed.tran_worst_s


@pytest.mark.parametrize("batch", [1, 2])
def test_coarse_then_configured_grid_matches_the_true_answer(
        tmp_tech, route, monkeypatch, batch):
    from longhaul import coarse_search
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    max_stages = 8
    thresholds = {"value": 1}

    class FakeCoarse:
        def __init__(self, tech, directory, **kwargs):
            self.tech = tech
            self.batch = kwargs.get("batch", 2)
            self.probes = []
            self.fallback = None

        def __call__(self, cell, wire, route_, limit_ns, max_stages_):
            done, failures = {}, {}
            threshold = thresholds["value"]

            def coarse_sim(tech, route__, n, cancel=None, **extra):
                self.probes.append(n)
                slew = limit_ns * 1e-9 * (0.5 if n >= threshold else 2.0)
                return SlewProbe(n, slew, None)

            width = min(self.batch, 2, self.tech.cfg.probe_window)
            status, chosen, error, _logs = _wary_search(
                self.tech, route_, limit_ns * 1e-9, limit_ns, max_stages_,
                width, None, coarse_sim, None, done, failures,
                lambda *_: None, None, None)
            if status == "met":
                return chosen.n_stages
            if status == "cannot_meet":
                self.fallback = "cannot_meet"
                return max_stages_
            self.fallback = error or status
            return None

    monkeypatch.setattr(coarse_search, "FastStageSeed", FakeCoarse)
    for true_n in (*range(1, max_stages + 1), max_stages + 1):
        thresholds["value"] = min(max_stages + 1, true_n + 1)
        curve = {n: (10.0 if n >= true_n else 100.0)
                 for n in range(1, max_stages + 1)}
        sim = fake(curve)
        monkeypatch.setattr("longhaul.solve.simulate", sim)
        result = solve(tmp_tech, route, 0.045, simulate_fn=sim, batch=batch)
        expected_start = min(thresholds["value"], max_stages)
        if true_n <= max_stages:
            assert (result.status, result.n_stages) == ("met", true_n)
        else:
            assert result.status == "cannot_meet"
        assert result.start_n == expected_start
        assert result.fast_seed is not None
        assert result.fast_seed.seed_n == expected_start


def test_a_solve_record_with_legacy_liberty_fields_still_loads(
        tmp_tech, route, monkeypatch):
    from longhaul import coarse_search
    from longhaul.gui.state import solve_result_from_json, solve_result_to_json

    class Coarse:
        probes = (7,)
        fallback = None

        def __init__(self, *_args, **_kwargs):
            pass

        def __call__(self, *_args):
            return 7

    monkeypatch.setattr(coarse_search, "FastStageSeed", Coarse)
    sim = fake(CURVE_K)
    monkeypatch.setattr("longhaul.solve.simulate", sim)
    r = solve(tmp_tech, route, 0.045, simulate_fn=sim, batch=1)
    doc = solve_result_to_json(r)
    # Older records may name Liberty-derived fields; unknown keys are ignored.
    doc["liberty_estimate"] = 4
    doc["liberty_start_n"] = 4
    doc["fast_seed"]["liberty_estimate"] = 4
    loaded = solve_result_from_json(doc)
    assert loaded.start_n == 7 and loaded.fast_seed == r.fast_seed
    # Rows from before decision/verified_counts existed still load.
    doc["fast_seed"].pop("decision")
    doc["fast_seed"].pop("verified_counts")
    old = solve_result_from_json(doc)
    assert old.fast_seed is not None
    assert old.fast_seed.decision is None and old.fast_seed.verified_counts == ()


def _fake_coarse_plan(monkeypatch, plan):
    from longhaul import coarse_search

    class FakeCoarse:
        def __init__(self, tech, directory, **_kwargs):
            self.probes = [1, 2, 3]
            self.fallback = "cannot_meet"

        def __call__(self, *_args):
            return plan

    monkeypatch.setattr(coarse_search, "FastStageSeed", FakeCoarse)


def test_all_infeasible_coarse_verifies_two_counts_then_cannot_meet(
        tmp_tech, route, monkeypatch):
    from longhaul.coarse_search import CoarsePlan

    _fake_coarse_plan(monkeypatch, CoarsePlan(verify=(2, 8), all_infeasible=True))
    calls = []

    def configured(tech, route_, n, cancel=None, **extra):
        calls.append(n)
        return _infeasible(a_probe(n, 10))

    monkeypatch.setattr("longhaul.solve.simulate", configured)
    r = solve(tmp_tech, route, 0.045, simulate_fn=configured, batch=2)
    assert r.status == "cannot_meet" and r.n_stages is None
    assert sorted(calls) == [2, 8]  # verification only, no full search
    assert sorted(k["n"] for k in r.probe_keys) == [2, 8]
    assert r.start_n == 2
    assert r.fast_seed.decision == "coarse_cannot_meet"
    assert r.fast_seed.verified_counts == (2, 8)
    from longhaul.gui.state import solve_result_from_json, solve_result_to_json

    loaded = solve_result_from_json(solve_result_to_json(r))
    assert loaded.fast_seed == r.fast_seed
    assert loaded.fast_seed is not None
    assert loaded.fast_seed.verified_counts == (2, 8)


def test_coarse_feasible_but_none_passing_verifies_best_and_cap(
        tmp_tech, route, monkeypatch):
    from longhaul.coarse_search import CoarsePlan

    _fake_coarse_plan(monkeypatch, CoarsePlan(verify=(3, 8), all_infeasible=False))
    base = fake({3: 50, 8: 60})
    calls = []

    def configured(tech, route_, n, cancel=None, **extra):
        calls.append(n)
        return base(tech, route_, n, cancel, **extra)

    monkeypatch.setattr("longhaul.solve.simulate", configured)
    r = solve(tmp_tech, route, 0.045, simulate_fn=configured, batch=2)
    assert r.status == "cannot_meet" and r.n_stages is None
    assert sorted(calls) == [3, 8]
    assert sorted(k["n"] for k in r.probe_keys) == [3, 8]
    assert r.start_n == 3
    assert r.fast_seed.decision == "coarse_cannot_meet"
    assert r.fast_seed.verified_counts == (3, 8)


def test_all_infeasible_coarse_disagreement_falls_back_to_full_search(
        tmp_tech, route, monkeypatch):
    from longhaul.coarse_search import CoarsePlan

    _fake_coarse_plan(monkeypatch, CoarsePlan(verify=(2, 8), all_infeasible=True))
    curve = {n: (10.0 if n >= 5 else 60.0) for n in range(1, 9)}
    base = fake(curve)
    calls = []

    def configured(tech, route_, n, cancel=None, **extra):
        calls.append(n)
        probe = base(tech, route_, n, cancel, **extra)
        return _infeasible(probe) if n == 8 else probe

    monkeypatch.setattr("longhaul.solve.simulate", configured)
    r = solve(tmp_tech, route, 0.045, simulate_fn=configured, batch=2)
    assert (r.status, r.n_stages) == ("met", 5)
    assert {2, 8} <= set(calls) and len(calls) > 2
    assert r.fast_seed.decision == "configured_search"
    assert r.fast_seed.verified_counts == (2, 8)
    assert r.fast_seed.configured_min_n == 5


def test_feasible_coarse_disagreement_by_passing_verify_finds_smallest(
        tmp_tech, route, monkeypatch):
    from longhaul.coarse_search import CoarsePlan

    _fake_coarse_plan(monkeypatch, CoarsePlan(verify=(5, 8), all_infeasible=False))
    curve = {n: (10.0 if n >= 5 else 60.0) for n in range(1, 9)}
    base = fake(curve)
    calls = []

    def configured(tech, route_, n, cancel=None, **extra):
        calls.append(n)
        return base(tech, route_, n, cancel, **extra)

    monkeypatch.setattr("longhaul.solve.simulate", configured)
    r = solve(tmp_tech, route, 0.045, simulate_fn=configured, batch=2)
    assert (r.status, r.n_stages) == ("met", 5)
    # Two slots verify 5 and 8 in parallel: both must run, but their start order
    # is a scheduling race.
    assert set(calls[:2]) == {5, 8} and len(calls) > 2
    assert r.fast_seed.decision == "configured_search"
    assert r.fast_seed.verified_counts == (5, 8)


def test_aimed_seed_at_the_answer(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 7), route, 0.045, simulate_fn=sim, batch=2)

    assert r.n_stages == 7
    assert set(seen) == {6, 7}


def test_aimed_seed_above_the_answer(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 8), route, 0.045, simulate_fn=sim, batch=2)

    assert r.n_stages == 7
    assert {2, 4, 6, 7, 8} <= set(seen) <= {2, 4, 5, 6, 7, 8}


def test_aimed_one_count_per_round_at_batch_one(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 4), route, 0.045, simulate_fn=sim, batch=1)

    assert seen == [4, 3, 6, 7] and r.n_stages == 7


def test_aimed_window_is_capped_by_the_batch(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    tech = replace_tech(_seeded(monkeypatch, tmp_tech, 4), probe_window=4)
    r = solve(tech, route, 0.045, simulate_fn=sim, batch=1)

    assert seen == [4, 5, 3, 6, 7] and r.n_stages == 7


def test_aimed_window_of_four_hedges_one_above(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    tech = replace_tech(_seeded(monkeypatch, tmp_tech, 7), probe_window=4)
    r = solve(tech, route, 0.045, simulate_fn=sim, batch=4)

    assert r.n_stages == 7
    assert {6, 7} <= set(seen) <= {5, 6, 7, 8}


def test_aimed_seed_at_one(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake({n: 40 for n in range(1, 9)}), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 1), route, 0.045, simulate_fn=sim, batch=2)

    assert 1 in seen and r.n_stages == 1 and set(seen) <= {1, 2}


def test_aimed_seed_at_max_stages(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake(CURVE_K), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 8), route, 0.045, simulate_fn=sim, batch=2)

    assert r.n_stages == 7
    assert all(1 <= n <= 8 for n in seen)


def test_aimed_gallops_past_infeasible_counts(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake_with_infeasible({6: 40, 7: 40, 8: 40},
                                          infeasible_at={1, 2, 3, 4, 5}), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.045, simulate_fn=sim, batch=2)

    assert r.n_stages == 6
    assert {5, 6} <= set(seen) <= set(range(1, 9))
    assert len(seen) <= 8


def test_aimed_stalled_secant_gallops_past_infeasible_counts(tmp_tech, route,
                                                             monkeypatch):
    # Feasible transitions decrease toward the limit but never reach it
    # before the counts turn infeasible (the delay outgrows the cycle
    # window). The secant then aims below the largest non-passing count;
    # the search must gallop to max_stages instead of walking up one
    # infeasible count at a time.
    seen = []
    base = fake({4: 650, 5: 600, 6: 560, 7: 540})

    def sim(tech, route_, n, cancel=None, end=None, netlists=None, ledger=None,
            max_tran_ns=None):
        probe = base(tech, route_, n, cancel, end=end, netlists=netlists,
                     ledger=ledger, max_tran_ns=max_tran_ns)
        return _infeasible(probe) if n >= 8 else probe

    tech = replace_tech(_seeded(monkeypatch, tmp_tech, 6), max_stages=32)
    r = solve(tech, route, 0.52, simulate_fn=_recording(sim, seen), batch=1)

    assert r.status == "cannot_meet"
    assert 32 not in seen  # the window closes at the first infeasible count
    assert len(seen) <= 7


def test_aimed_cannot_meet_gallops_to_max_stages(tmp_tech, route, monkeypatch):
    seen = []
    sim = _recording(fake({n: 100 for n in range(1, 9)}), seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.045, simulate_fn=sim, batch=2)

    assert r.status == "cannot_meet"
    assert 8 in seen and len(seen) <= 6


def test_aimed_rounding_miss_checks_the_adjacent_count(tmp_tech, route, monkeypatch):
    seen = []
    sim = fake({3: 60, 4: 45 + 1e-12, 5: 44})
    r = solve(_seeded(monkeypatch, tmp_tech, 4), route, 0.045,
              simulate_fn=_recording(sim, seen), batch=2)

    assert (r.status, r.n_stages) == ("met", 5)
    assert set(seen) == {3, 4, 5, 6, 7}


def test_aimed_infeasible_cap_does_not_skip_the_feasibility_gap(tmp_tech, route, monkeypatch):
    tech = replace_tech(_seeded(monkeypatch, tmp_tech, 3), max_stages=6)
    sim = fake_with_infeasible({1: 120, 2: 100, 3: 90, 4: 60, 5: 40},
                               infeasible_at={6})
    seen = []
    r = solve(tech, route, 0.045, simulate_fn=_recording(sim, seen), batch=1)

    assert (r.status, r.n_stages) == ("met", 5)


def test_aimed_hedge_failure_above_the_answer_is_ignored(tmp_tech, route, monkeypatch):
    sim = fake(CURVE_K, fail={8: "boom"})
    tech = replace_tech(_seeded(monkeypatch, tmp_tech, 7), probe_window=4)
    r = solve(tech, route, 0.045, simulate_fn=sim, batch=4)

    assert (r.status, r.n_stages) == ("met", 7)


def test_aimed_failure_above_lo_while_nothing_passes_fails(tmp_tech, route, monkeypatch):
    sim = fake(CURVE_K, fail={4: "boom"})
    r = solve(_seeded(monkeypatch, tmp_tech, 4), route, 0.045, simulate_fn=sim, batch=2)

    assert (r.status, r.error) == ("failed", "boom")


def test_aimed_failure_fails(tmp_tech, route, monkeypatch):
    sim = fake(CURVE_K, fail={6: "boom"})
    r = solve(_seeded(monkeypatch, tmp_tech, 7), route, 0.045, simulate_fn=sim, batch=2)

    assert (r.status, r.error) == ("failed", "boom")


def test_aimed_cancel(tmp_tech, route, monkeypatch):
    token = CancelToken()
    base = fake(CURVE_K)

    def sim(tech_, route_, n, cancel=None, **extra):
        if n == 6:
            token.cancel()
        return base(tech_, route_, n, cancel, **extra)

    r = solve(_seeded(monkeypatch, tmp_tech, 7), route, 0.045, cancel=token,
              simulate_fn=sim, batch=2)
    assert r.status == "cancelled"


def test_aimed_reports_failure_below_infeasible_cap(tmp_tech, route, monkeypatch):
    failure_log = Path("/tmp/stage-seven.log")
    base = fake({}, fail={7: "boom"}, logs={7: [failure_log]})

    def sim(*args, **kwargs):
        return _infeasible(base(*args, **kwargs))

    r = solve(_seeded(monkeypatch, tmp_tech, 8), route, 0.045,
              simulate_fn=sim, batch=2)

    assert (r.status, r.error, r.error_logs) == ("failed", "boom", (str(failure_log),))


def test_aimed_checks_smaller_counts_when_seed_starts_at_infeasible_cap(
        tmp_tech, route, monkeypatch):
    seen = []
    sim = fake_with_infeasible({1: 120, 2: 100, 3: 80, 4: 60, 5: 40, 6: 30},
                               infeasible_at={7, 8})
    r = solve(_seeded(monkeypatch, tmp_tech, 8), route, 0.045,
              simulate_fn=_recording(sim, seen), batch=1)

    assert (r.status, r.n_stages) == ("met", 5)
    assert seen[0] == 8


def test_aimed_search_keeps_the_polarity_fix(tmp_tech, inv_route, monkeypatch):
    curve = {1: 50, 2: 40, 3: 18, 4: 19}
    aimed = solve(_seeded(monkeypatch, tmp_tech, 3), inv_route, 0.020,
                  simulate_fn=fake_polarity(curve, restorer={3: 15}), batch=2)

    assert (aimed.n_stages, aimed.polarity_fix) == (3, "restorer")


def test_aimed_search_is_out_of_the_probe_key(tmp_tech):
    from longhaul.cache import run_fingerprint

    two = replace_tech(tmp_tech, probe_window=2)
    four = replace_tech(tmp_tech, probe_window=4)
    assert run_settings(two) == run_settings(four)
    assert run_fingerprint(two) == run_fingerprint(four)


def test_progress_reports_the_configured_start(tmp_tech, route, monkeypatch):
    lines: list[str] = []
    tech = _seeded(monkeypatch, tmp_tech, 4)
    solve(tech, route, 0.045, simulate_fn=fake(CURVE_K), progress=lines.append)

    prep = [i for i, line in enumerate(lines) if line.startswith("preparing:")]
    assert lines[max(prep) + 1].startswith("starting at N=4: coarse search")


def test_a_buffer_route_needs_no_fix(tmp_tech, route):
    curve = {1: 50, 2: 30, **{n: 18 for n in range(3, 9)}}
    r = solve(tmp_tech, route, 0.020, simulate_fn=fake(curve))
    assert (r.status, r.n_stages, r.polarity_fix, r.warnings) == ("met", 3, None, ())


def test_an_even_n_needs_no_fix(tmp_tech, inv_route):
    # N=2 passes, so the smallest passing N is even and no fix is needed.
    curve = {1: 50, 2: 18, 3: 15, **{n: 12 for n in range(4, 9)}}
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=fake(curve))
    assert (r.n_stages, r.polarity_fix, r.warnings) == (2, None, ())


def test_an_odd_n_keeps_the_restorer_when_it_is_faster(tmp_tech, inv_route):
    # Stage ends pass at N=3; the restorer candidate is the lower delay.
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15},
                        wave={(3, "restorer"): (3e-10, 3.2e-10),
                              (4, "base"): (4e-10, 4.1e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (3, "restorer")
    assert r.polarity_delay_restorer_s == exact(3.2e-10)
    assert r.polarity_delay_even_s == exact(4.1e-10)
    # N route cells plus the restorer.
    assert r.cell_count == 4


def test_an_odd_n_keeps_the_even_candidate_when_it_is_faster(tmp_tech, inv_route):
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15},
                        wave={(3, "restorer"): (5e-10, 5.1e-10),
                              (4, "base"): (2e-10, 2.1e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (4, "even")
    assert r.cell_count == 4


def test_the_even_candidate_reuses_a_probe_from_the_batch(scan_one_tech, inv_route):
    seen = []
    sim = fake_polarity({1: 50, 2: 40, 3: 18, 4: 19}, restorer={3: 25}, seen=seen)
    solve(scan_one_tech, inv_route, 0.020, simulate_fn=sim)
    base = [n for n, kind in seen if kind == "base"]
    # N=2 and N=3 close the odd bracket and N=4 is the required even candidate.
    # N=1 is the speculative width-4 window count: if 2 and 3 finish first it
    # can be cancelled before starting, so it may or may not appear. N=4 is
    # still probed once (never re-probed by the even scan).
    assert sorted(n for n in base if n != 1) == [2, 3, 4]
    assert base.count(1) <= 1 and base.count(4) == 1


def test_the_even_scan_continues_past_a_failing_n_plus_one(tmp_tech, inv_route, monkeypatch):
    # Seed pinned at 3: the search settles on N=3, then the even scan is the
    # one that probes N=4 (fails) and goes on to N=6.
    seen = []
    sim = fake_polarity({3: 18, 4: 30, 5: 25, 6: 17, 7: 30, 8: 30}, restorer={3: 25},
                        seen=seen)
    r = solve(_seeded(monkeypatch, tmp_tech, 3), inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (6, "even")
    # No count is probed twice across the search and the even scan.
    base = [n for n, kind in seen if kind == "base"]
    assert len(base) == len(set(base))


def test_a_restorer_over_the_limit_is_discarded_with_a_warning(tmp_tech, inv_route):
    # The restorer's own output transition fails, though the stage ends pass.
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 25})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (4, "even")
    assert any("[polarity]" in w for w in r.warnings)


def test_policy_even_never_evaluates_the_restorer(tmp_tech, inv_route):
    seen = []
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 25},
                        seen=seen)
    tech = replace_tech(tmp_tech, polarity_policy="even")
    r = solve(tech, inv_route, 0.020, simulate_fn=sim)
    assert r.polarity_fix == "even" and r.polarity_delay_restorer_s is None
    assert all(kind != "restorer" for _n, kind in seen)


def test_policy_restorer_never_scans_for_even(tmp_tech, inv_route):
    seen = []
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15},
                        seen=seen)
    tech = replace_tech(tmp_tech, polarity_policy="restorer")
    r = solve(tech, inv_route, 0.020, simulate_fn=sim)
    assert r.polarity_fix == "restorer" and r.polarity_delay_even_s is None
    assert all(kind != "restorer" or n == 3 for n, kind in seen)


def test_no_usable_fix_keeps_met_and_warns(tmp_tech, inv_route):
    # max_stages is 8 in tmp_tech; give every even count a failing transition.
    curve = {n: (18 if n % 2 else 30) for n in range(1, 9)}
    sim = fake_polarity(curve, restorer={3: 25})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.status, r.polarity_fix) == ("met", "none")
    assert any("[polarity]" in w for w in r.warnings)


def test_extra_probes_are_counted(tmp_tech, inv_route):
    r = solve(tmp_tech, inv_route, 0.020,
              simulate_fn=fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}},
                                        restorer={3: 15}))
    # The search probes, plus the extra restorer probe at N=3, which shares
    # its N but is a distinct cache entry: N=3 appears twice, others once.
    ns = [k["n"] for k in r.probe_keys]
    assert ns.count(3) == 2 and len(ns) == len(set(ns)) + 1
    assert r.polarity_fix == "restorer"
    keys_at_three = [k["key"] for k in r.probe_keys if k["n"] == 3]
    assert "k3-r" in keys_at_three and len(keys_at_three) == 2
    assert r.simulated + r.cached == len(r.probe_keys)


def test_solving_reports_route_facts(tmp_tech, inv_route):
    r = solve(tmp_tech, inv_route, 0.020,
              simulate_fn=fake({n: 10 for n in range(1, 9)}))
    assert r.facts is not None and r.facts.vdd == exact(1.08)


def test_restorer_facts_use_the_selected_receivers_pin_layer(tmp_tech, inv_route):
    from longhaul.catalog import Catalog
    from longhaul.model import via_stack_ohm, wire_geometry

    restorer = tmp_tech.catalog.get(inv_route.vth, tmp_tech.cfg.restore_family,
                                    tmp_tech.cfg.restore_drive)
    cells = dict(tmp_tech.catalog.cells)
    cells[(restorer.vth, restorer.family, restorer.drive)] = dataclasses.replace(
        restorer, pin_layer="Metal3")
    tmp_tech.catalog = Catalog(cells, decaps=tmp_tech.catalog.decaps)
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15},
                        wave={(3, "restorer"): (3e-10, 3.2e-10),
                              (4, "base"): (4e-10, 4.1e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert r.polarity_fix == "restorer" and r.facts is not None
    cuts = wire_geometry(tmp_tech.stack, inv_route)[2]
    chosen = via_stack_ohm(tmp_tech.via_cut_ohm, tmp_tech.stack, "Metal3",
                           inv_route.layer, cuts)
    load = tmp_tech.catalog.get(inv_route.vth, tmp_tech.cfg.end_load_family,
                                tmp_tech.cfg.end_load_drive)
    default = via_stack_ohm(tmp_tech.via_cut_ohm, tmp_tech.stack,
                            load.pin_layer, inv_route.layer, cuts)
    assert chosen != default
    assert r.facts.via_down_end_ohm == pytest.approx(chosen, rel=1e-9, abs=0.0)
    # The Elmore estimate consumes those facts, so it reflects the restorer too.
    f = r.facts
    expected = ((f.drive_ohms + f.via_up_ohm + f.via_down_end_ohm)
                * (f.c_total_f + f.end_input_cap_f)
                + 0.5 * f.r_total_ohm * f.c_total_f)
    assert outputs.values(r)["elmore_delay_s"] == pytest.approx(
        expected, rel=1e-9, abs=0.0)


@pytest.mark.parametrize("policy", ["even", "restorer"])
def test_a_cancel_during_the_polarity_phase_gives_cancelled(tmp_tech, inv_route, policy):
    # Cancelled is a SimulationFailed. The polarity phase must not swallow it as
    # an ordinary failed candidate and report "met" with false warnings.
    token = CancelToken()
    inner = fake_polarity({1: 50, 2: 40, 3: 18, 4: 19}, restorer={3: 15})

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        if n >= 4 or (end is not None and end.kind == "restorer"):
            token.cancel()
            raise Cancelled("cancelled")
        return inner(tech, route, n, cancel, end=end)

    tech = replace_tech(tmp_tech, polarity_policy=policy)
    tech.workers = 2  # batches of one, so N=4 is never in the base scan
    r = solve(tech, inv_route, 0.020, cancel=token, simulate_fn=sim)
    assert r.status == "cancelled"
    assert (r.n_stages, r.probe, r.warnings) == (None, None, ())


def test_polarity_fix_keeps_earlier_search_warnings(tmp_tech, inv_route):
    # N=6 is infeasible between settled N=3 and N=16, so the W-ary search emits
    # its monotone warning; the odd N=3 answer then takes a restorer.
    ready = threading.Event()
    base = fake_polarity(
        {1: 50, 2: 50, 3: 18, 4: 30, 6: 30, 16: 18}, restorer={3: 15})

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None,
            max_tran_ns=None):
        probe = base(tech, route, n, cancel, end=end, netlists=netlists,
                     ledger=ledger, max_tran_ns=max_tran_ns)
        if n == 6 and (end is None or end.kind != "restorer"):
            return _infeasible(probe)
        if n == 16 and (end is None or end.kind != "restorer"):
            ready.set()
        if n == 3 and (end is None or end.kind != "restorer"):
            assert ready.wait(5), "the high-count probe never completed"
        return probe

    tech = replace_tech(tmp_tech, max_stages=16)
    r = solve(tech, inv_route, 0.020, simulate_fn=sim, batch=4)
    assert (r.status, r.n_stages, r.polarity_fix) == ("met", 3, "restorer")
    warning = next(w for w in r.warnings
                   if "N=6 did not settle between settled counts" in w)
    assert warning in r.to_json()["warnings"]


def test_a_cancel_seen_only_after_a_cached_candidate_still_gives_cancelled(tmp_tech, inv_route):
    # A cache hit returns normally even after a cancel, so solve re-checks the token.
    token = CancelToken()
    inner = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15})

    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        if end is not None and end.kind == "restorer":
            token.cancel()
        return inner(tech, route, n, cancel, end=end)

    tech = replace_tech(tmp_tech, polarity_policy="restorer")
    r = solve(tech, inv_route, 0.020, cancel=token, simulate_fn=sim)
    assert (r.status, r.n_stages) == ("cancelled", None)


def test_the_restorer_is_billed_at_its_own_area(tmp_tech, inv_route):
    sim = fake_polarity({1: 50, 2: 40, **{n: 18 for n in range(3, 9)}}, restorer={3: 15},
                        wave={(3, "restorer"): (3e-10, 3.2e-10),
                              (4, "base"): (4e-10, 4.1e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert r.polarity_fix == "restorer"
    cat = tmp_tech.catalog
    route_cell = cat.get(inv_route.vth, inv_route.family, inv_route.drive)
    restorer = cat.get(inv_route.vth, tmp_tech.cfg.restore_family, tmp_tech.cfg.restore_drive)
    assert restorer.width_um != route_cell.width_um  # inv_2 against inv_4
    expected = (3 * route_cell.width_um * route_cell.height_um
                + restorer.width_um * restorer.height_um)
    assert r.cell_area_um2 == pytest.approx(expected, rel=1e-9, abs=0.0)


def test_a_sweep_solve_records_its_sweep_id(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    fake_sim = fake({n: 10 for n in range(1, 9)})
    result = solve(tech, make_route(pdk), 0.5, simulate_fn=fake_sim, sweep_id="s1")
    assert result.sweep_id == "s1"
    last = json.loads((tmp_path / "solves.jsonl").read_text().splitlines()[-1])
    assert last["sweep_id"] == "s1"
    solve(tech, make_route(pdk), 0.5, simulate_fn=fake_sim)
    assert json.loads((tmp_path / "solves.jsonl").read_text().splitlines()[-1])["sweep_id"] is None


def test_a_cancelled_preparation_never_reaches_the_first_probe(tmp_tech, route):
    token = CancelToken()
    seen = []
    inner = fake({n: 10 for n in range(1, 9)})
    real_wire = tmp_tech.wire

    def wire(r, end_cell=None, cancel=None):
        token.cancel()
        return real_wire(r, end_cell)

    def sim(tech, r, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        seen.append(n)
        return inner(tech, r, n, cancel)

    tmp_tech.wire = wire
    result = solve(tmp_tech, route, 0.5, cancel=token, simulate_fn=sim)
    assert result.status == "cancelled"
    assert seen == []


def test_preparation_and_probing_are_distinct_progress_phases(tmp_tech, route):
    messages = []
    solve(tmp_tech, route, 0.020, progress=messages.append,
          simulate_fn=fake({1: 10, 2: 10}))
    assert any(m.startswith("preparing:") for m in messages)
    assert any(m.startswith("simulating") for m in messages)
    assert messages.index(next(m for m in messages if m.startswith("preparing:"))) < (
        messages.index(next(m for m in messages if m.startswith("simulating"))))


# --- Task 8: the scan stops dispatching once a winner is certifiable ---------


def a_probe(n, ps):
    t = ps * 1e-12
    return ProbeResult(
        key=f"k{n}", n_stages=n, stage_length_um=1.0, delay_rise_s=1e-9,
        delay_fall_s=1e-9, tran_rise_s=(t,) * n, tran_fall_s=(t,) * n,
        run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False)


def test_a_fast_n1_cancels_and_drains_speculative_probes(tmp_tech, route):
    speculative = threading.Event()
    cancelled_counts = []
    seen, lock = [], threading.Lock()

    def sim(tech, r, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        with lock:
            seen.append(n)
        if n == 1:
            assert speculative.wait(5), "expected a speculative probe"
            return a_probe(n, 10)  # passes the 20 ps limit at once
        speculative.set()
        assert cancel is not None and cancel.wait(5), (
            "speculative probe was abandoned without cancellation")
        cancelled_counts.append(n)
        raise Cancelled("cancelled")

    token = CancelToken()
    result = solve(tmp_tech, route, 0.020, cancel=token, simulate_fn=sim, batch=4)
    assert (result.status, result.n_stages) == ("met", 1)
    assert cancelled_counts and set(cancelled_counts) == set(seen) - {1}
    assert not token.cancelled
    assert 5 not in seen  # nothing above the dispatched window


def test_a_certified_winner_stops_the_scan(scan_one_tech, route):
    seen = []
    r = solve(scan_one_tech, route, 0.020,
              simulate_fn=fake({1: 10, 2: 50, 3: 50, 4: 50}, seen), batch=2)
    assert (r.status, r.n_stages) == ("met", 1)
    assert 3 not in seen and 4 not in seen


def test_the_even_scan_reports_an_unresolved_lower_even_count(tmp_tech, inv_route, monkeypatch):
    seen = []
    sim = fake_polarity({1: 50, 2: 40, 3: 18, 5: 25, 6: 17},
                        fail={(4, "base"): "deck blew up"},
                        logs={(4, "base"): [Path("/tmp/even4.log")]}, seen=seen)
    # Seed pinned at 3 with two slots: the search settles on N=3 (probing 3 and
    # 2), then the even scan probes 4 (fails) and 6. N=1 is queued in the
    # window behind 3 and 2: whether it starts on the slot 3 frees before 2
    # decides is a race, so it may or may not be probed.
    tech = replace_tech(_seeded(monkeypatch, tmp_tech, 3), polarity_policy="even")
    tech.workers = 2
    r = solve(tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.status, r.n_stages, r.polarity_fix) == ("met", 6, "even")
    base = [n for n, kind in seen if kind == "base"]
    assert sorted(n for n in base if n != 1) == [2, 3, 4, 6]
    assert base.count(1) <= 1
    assert base.count(4) == 1
    unresolved = [f for f in r.failed if f["n"] == 4]
    assert unresolved and unresolved[0]["logs"] == ["/tmp/even4.log"]
    assert any("N=4" in w for w in r.warnings)


def _boom_runner(make_deck, workdir, cancel, retries=3):
    deck = make_deck(None)
    (workdir / f"{deck.edge}.log").write_text("boom")
    raise SimulationFailed("measurement missing", [workdir / f"{deck.edge}.log"])


def test_a_failing_probe_is_counted_by_the_solve(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, _boom_runner)
    ledger = probe_module.ProbeLedger()
    # Seed pinned at 1: the failing probe is the first count probed (N=1).
    r = solve(_seeded(monkeypatch, tech, 1), make_route(pdk), 0.5, ledger=ledger, batch=1)
    assert r.status == "failed" and r.error.startswith("cycle-input deck")
    # The probe that failed still launched, so it is counted and its logs are kept.
    assert (r.simulated, r.cached) == (ledger.launched, 0) == (1, 0)
    assert [f["n"] for f in r.failed] == [1]
    assert r.failed[0]["logs"] and r.failed[0]["phase"] == "scan"
    assert ledger.failed == 1


def test_the_even_scan_does_not_launch_speculative_even_counts(
        pdk, tmp_path, monkeypatch):
    tech = replace_tech(fake_tech(pdk, tmp_path), max_stages=26,
                        polarity_policy="even")
    tech = _seeded(monkeypatch, tech, 3)
    started, lock = [], threading.Lock()

    def runner(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        n = deck.n_stages
        with lock:
            started.append(n)
        if n in (1, 2, 4, 5):
            delay = 30e-12  # over the 20 ps limit
        else:
            delay = 10e-12
        return deck, RunOutput(cycle_values(deck, delay), "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, runner)
    ledger = probe_module.ProbeLedger()
    r = solve(tech, make_route(pdk, family="inv", drive=4), 0.020, ledger=ledger,
              batch=12)

    assert (r.status, r.n_stages, r.polarity_fix) == ("met", 6, "even")
    even = [n for n in started if n % 2 == 0]
    assert set(even) <= {2, 4, 6}
    assert even.count(4) == 1 and even.count(6) == 1
    assert r.simulated == ledger.launched
    assert r.simulated + r.cached >= len(r.probe_keys)


def test_a_backend_without_coarse_accuracy_runs_wary_configured_with_one_info_line(
        tmp_tech, route, monkeypatch, caplog):
    import logging

    from longhaul.errors import ConfigError

    reason = "ngspice does not support search accuracy 'very_low'"

    class NoCoarse:
        def require_search_accuracy(self, accuracy):
            raise ConfigError(reason)

    tech = replace_tech(tmp_tech)
    tech.transient_backend = NoCoarse()
    sim = fake(CURVE_K)
    calls = []

    def configured(tech_, route_, n, cancel=None, **extra):
        calls.append(n)
        return sim(tech_, route_, n, cancel, **extra)

    monkeypatch.setattr("longhaul.solve.simulate", configured)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="longhaul.solve"):
        r = solve(tech, route, 0.045, simulate_fn=configured, batch=1)
    assert (r.status, r.n_stages, r.start_n) == ("met", 7, 1)
    fallback_lines = [rec.getMessage() for rec in caplog.records
                      if "coarse search unavailable" in rec.getMessage()]
    assert len(fallback_lines) == 1
    assert fallback_lines[0].endswith(reason)
    assert r.to_json()["fast_seed"] == {
        "seed_n": None, "coarse_probes": 0, "fallback": reason,
        "configured_met": None, "configured_min_n": 7,
        "decision": "configured_search", "verified_counts": (),
        "tran_worst_s": ()}
    assert calls  # the configured W-ary search really ran


def test_every_probe_gets_the_max_transition_limit(tmp_tech, route):
    seen = []

    def sim(tech, route, n, cancel=None, max_tran_ns=None, **extra):
        seen.append(max_tran_ns)
        t = 10e-12
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=1.0, delay_rise_s=1e-9,
            delay_fall_s=1e-9, tran_rise_s=(t,) * n, tran_fall_s=(t,) * n,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False)

    solve(tmp_tech, route, 0.25, simulate_fn=sim, batch=1)
    assert seen and set(seen) == {0.25}


def test_solve_records_the_sigma_multiplier(tmp_tech, route):
    # This test is about the recorded sigma, not multi-slot concurrency: pin
    # batch=1 so the probe-key lists are deterministic (with several slots the
    # speculative window probes can race and differ between the two solves).
    base = solve(tmp_tech, route, 0.5, simulate_fn=fake({1: 10}), batch=1)
    assert base.sigma_multiplier == tmp_tech.cfg.variation_sigma
    one = solve(tmp_tech, route, 0.5, simulate_fn=fake({1: 10}), sigma=1.0,
                batch=1)
    assert one.sigma_multiplier == 1.0
    # Variation changes no probe and no decision.
    assert [k["key"] for k in base.probe_keys] == [k["key"] for k in one.probe_keys]
    assert base.status == one.status == "met"
    assert base.n_stages == one.n_stages == 1


def test_a_sigma_override_refuses_an_explicit_ocv_sigma_skip(tmp_tech, route):
    import types

    from longhaul.config import check_variation_sigma
    from longhaul.errors import ConfigError

    cfg = replace(tmp_tech.cfg, variation_sigma=0.0,
                  liberty_skip_kinds=tuple(sorted(
                      {*tmp_tech.cfg.liberty_skip_kinds, "ocv_sigma"})))
    tech = types.SimpleNamespace(**{**vars(tmp_tech), "cfg": cfg})
    with pytest.raises(ConfigError, match=r"liberty\.skip_kinds.*longhaul check"):
        solve(tech, route, 0.5, simulate_fn=fake({1: 10}), sigma=1.0)
    check_variation_sigma(tech.cfg, 0.0)  # zero sigma is still allowed
    ok = solve(tech, route, 0.5, simulate_fn=fake({1: 10}), sigma=0.0)
    assert ok.status == "met" and ok.sigma_multiplier == 0.0


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), True])
def test_invalid_sigma_raises_route_error(tmp_tech, route, bad):
    from longhaul.errors import RouteError

    with pytest.raises(RouteError, match="sigma"):
        solve(tmp_tech, route, 0.5, simulate_fn=fake({1: 10}), sigma=bad)


def test_auto_polarity_compares_late_delay(tmp_tech, inv_route):
    # Restorer has lower nominal delay (300 ps vs 320 ps), but higher late sigma
    # (15 ps vs 2 ps), so at 3 sigma even N has the lower late variation delay (326 vs 345 ps).
    def sim(tech, route, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
        kind = end.kind if end is not None else "base"
        t = 15e-12 if (n >= 3 or kind == "restorer") else 50e-12
        if kind == "restorer":
            return ProbeResult(
                key=f"k{n}-r", n_stages=n, stage_length_um=1.0,
                delay_rise_s=3.0e-10, delay_fall_s=3.0e-10,
                tran_rise_s=(t,) * (n + 1), tran_fall_s=(t,) * (n + 1),
                run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False,
                end_kind="restorer", end_cell="sg13cmos5l_inv_2", end_fanout=1,
                stage_sigma_rise_early_s=(10e-12,) + (0.0,) * n,
                stage_sigma_rise_late_s=(15e-12,) + (0.0,) * n,
                stage_sigma_fall_early_s=(10e-12,) + (0.0,) * n,
                stage_sigma_fall_late_s=(15e-12,) + (0.0,) * n)
        delay = 3.2e-10 if n == 4 else 1.0e-9
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=1.0,
            delay_rise_s=delay, delay_fall_s=delay,
            tran_rise_s=(t,) * n, tran_fall_s=(t,) * n,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False,
            stage_sigma_rise_early_s=(2e-12,) + (0.0,) * (n - 1),
            stage_sigma_rise_late_s=(2e-12,) + (0.0,) * (n - 1),
            stage_sigma_fall_early_s=(2e-12,) + (0.0,) * (n - 1),
            stage_sigma_fall_late_s=(2e-12,) + (0.0,) * (n - 1))

    at_three = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim, sigma=3.0)
    assert (at_three.n_stages, at_three.polarity_fix) == (4, "even")
    assert at_three.polarity_delay_even_s == exact(3.2e-10 + 3 * 2e-12)
    assert at_three.polarity_delay_restorer_s == exact(3.0e-10 + 3 * 15e-12)

    at_zero = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim, sigma=0.0)
    assert (at_zero.n_stages, at_zero.polarity_fix) == (3, "restorer")



def test_concurrent_solves_prepare_on_half_the_workers(tmp_tech, route):
    # A farm study runs far more solves at once than the machine has cores, and
    # each one extracts its wire and cells locally before any probe.
    from concurrent.futures import ThreadPoolExecutor

    from longhaul.compute import ComputeBudget

    budget = ComputeBudget(preparation=max(1, tmp_tech.workers // 2))
    study = budget.client("study", interactive=False)
    tmp_tech.compute = budget
    tmp_tech.compute_client = study
    tmp_tech.client = lambda: study
    lock = threading.Lock()
    active = peak = 0
    expected = tmp_tech.workers // 2
    overlapped = threading.Event()
    release = threading.Event()
    all_started = threading.Event()
    started_count = 0
    real_wire = tmp_tech.wire

    def wire(r, end_cell=None, cancel=None):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active >= expected:
                overlapped.set()
        assert overlapped.wait(5), "the preparation slots never overlapped"
        assert release.wait(5), "the test never released preparation"
        with lock:
            active -= 1
        return real_wire(r, end_cell)

    tmp_tech.wire = wire
    sim = fake({n: 10 for n in range(1, 9)})

    def run_one(_):
        nonlocal started_count
        with lock:
            started_count += 1
            if started_count == 8:
                all_started.set()
        return solve(tmp_tech, route, 0.05, simulate_fn=sim, batch=1)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(run_one, i) for i in range(8)]
        try:
            assert all_started.wait(5)
            assert overlapped.wait(5)
            with lock:
                assert peak == expected
        finally:
            release.set()
        results = [future.result(timeout=10) for future in futures]
    assert all(r.status == "met" for r in results)


def test_a_solve_waiting_for_a_preparation_slot_can_be_cancelled(tmp_tech, route):
    from longhaul.compute import PREPARATION, ComputeBudget

    budget = ComputeBudget(preparation=1)  # one slot, held below
    holder = budget.client("holder", interactive=False)
    study = budget.client("study", interactive=False)
    tmp_tech.compute = budget
    tmp_tech.compute_client = study
    tmp_tech.client = lambda: study
    prepared = []
    real_wire = tmp_tech.wire
    tmp_tech.wire = lambda r, end_cell=None, cancel=None: prepared.append(r) or real_wire(r)
    cancel = CancelToken()
    out = []
    with holder.slot(PREPARATION):
        worker = threading.Thread(target=lambda: out.append(solve(
            tmp_tech, route, 0.05, cancel=cancel,
            simulate_fn=fake({n: 10 for n in range(1, 9)}))), daemon=True)
        worker.start()
        deadline = time.monotonic() + 2
        while not budget._waiters[PREPARATION] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert budget._waiters[PREPARATION]  # queued for the slot
        assert worker.is_alive() and not prepared  # waiting for the slot
        cancel.cancel()
        worker.join(timeout=2)
    assert not worker.is_alive()
    assert out[0].status == "cancelled" and not prepared


def test_a_solve_skips_the_preparation_queue(tmp_tech, route):
    from longhaul.compute import PREPARATION, ComputeBudget

    budget = ComputeBudget(preparation=1)
    holder = budget.client("holder", interactive=False)
    interactive = budget.client("solve", interactive=True)
    tmp_tech.compute = budget
    tmp_tech.compute_client = interactive
    tmp_tech.client = lambda: interactive
    held_during_wire = []
    real_wire = tmp_tech.wire

    def wire(r, end_cell=None, cancel=None):
        held_during_wire.append(budget.in_use(PREPARATION))
        return real_wire(r, end_cell)

    tmp_tech.wire = wire
    out, errors = [], []

    def run():
        try:
            out.append(solve(tmp_tech, route, 0.05,
                             simulate_fn=fake({n: 10 for n in range(1, 9)})))
        except BaseException as exc:  # noqa: BLE001 - reported to the asserting thread
            errors.append(exc)

    with holder.slot(PREPARATION):  # the pool is full with a study hold
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()  # the interactive solve never queued
    assert errors == []
    assert out[0].status == "met"
    assert held_during_wire == [2]  # its preparation ran over the full pool


def test_stop_on_failure_ends_the_solve_at_the_first_failed_probe(
        tmp_tech, route, monkeypatch):
    # Seed pinned at 2: the first window probes N=1 and N=2. N=1 fails although
    # N=4 would meet the limit.
    seen = []
    curve = {1: 50, 2: 50, 3: 30, 4: 10}
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
              simulate_fn=fake(curve, seen=seen, fail={1: "boom"}),
              stop_on_failure=True)
    assert (r.status, r.n_stages, r.error) == ("failed", None, "boom")
    assert 1 in seen and max(seen) <= 4  # nothing above the in-flight window
    assert r.failed and r.failed[0]["n"] == 1 and r.failed[0]["error"] == "boom"


def test_a_failure_the_search_routes_around_still_fails_with_stop_on_failure(
        tmp_tech, route, monkeypatch):
    curve = {1: 50, 2: 50, 3: 30, 4: 10}
    off = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
                simulate_fn=fake(curve, fail={1: "boom"}))
    assert (off.status, off.n_stages) == ("met", 4)
    on = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
               simulate_fn=fake(curve, fail={1: "boom"}), stop_on_failure=True)
    assert (on.status, on.error) == ("failed", "boom")


def test_stop_on_failure_cancels_probes_in_flight(tmp_tech, route, monkeypatch):
    started = threading.Event()
    released = threading.Event()

    def sim(tech, route_, n, cancel=None, end=None, netlists=None, ledger=None,
            max_tran_ns=None):
        if n == 1:
            assert started.wait(5)
            raise SimulationFailed("boom")
        started.set()
        if cancel is not None and cancel.wait(5):
            released.set()
        raise Cancelled("cancelled")

    t0 = time.monotonic()
    r = solve(_seeded(monkeypatch, tmp_tech, 2), route, 0.020,
              simulate_fn=sim, stop_on_failure=True)
    assert (r.status, r.error) == ("failed", "boom")
    assert released.is_set()
    assert time.monotonic() - t0 < 5


def test_stop_on_failure_with_wary_and_an_inverting_cell(tmp_tech, inv_route):
    # A failed probe ends the search at once while its round-mate is still
    # running; the even-N reuse must not ask for a verdict.
    quick = fake({n: 30 for n in range(1, 9)}, fail={8: "boom"})

    def sim(tech, route_, n, cancel=None, **kwargs):
        if n == 1:
            if cancel is not None:
                cancel.wait(5)
            raise Cancelled("cancelled")
        return quick(tech, route_, n, cancel, **kwargs)

    t0 = time.monotonic()
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim, batch=4,
              stop_on_failure=True)
    assert (r.status, r.error) == ("failed", "boom")
    assert time.monotonic() - t0 < 5


def test_solve_decap_accounting_and_validation(tmp_tech, pdk, monkeypatch):
    from longhaul.model import validate_route

    base = make_route(pdk, decap_count=0, decap_cell="sg13cmos5l_decap_4")
    r0 = solve(_seeded(monkeypatch, tmp_tech, 2), base, 0.020,
               simulate_fn=fake({1: 50, 2: 10}))
    assert r0.facts is not None
    assert r0.facts.decap_cell == ""
    assert r0.facts.decap_area_um2 == 0.0

    with_decap = make_route(pdk, decap_count=3, decap_cell="auto", end_load=True)
    r1 = solve(_seeded(monkeypatch, tmp_tech, 2), with_decap, 0.020,
               simulate_fn=fake({1: 50, 2: 10}))
    decap = pdk.catalog.resolve_decap("auto")
    assert decap is not None
    expected_decap_area = 2 * 3 * decap.width_um * decap.height_um
    assert r1.facts is not None
    assert r1.facts.decap_cell == decap.name
    assert r1.facts.decap_count == 3
    assert math.isclose(r1.facts.decap_area_um2, expected_decap_area)
    assert r1.cell_count == r0.cell_count + 2 * 3
    assert math.isclose(r1.cell_area_um2, r0.cell_area_um2 + expected_decap_area)

    bad_decap = make_route(pdk, decap_cell="no_such_decap")
    with pytest.raises(RouteError, match=r"^decap_cell:"):
        validate_route(tmp_tech.cfg, tmp_tech.catalog, tmp_tech.stack, bad_decap)


# --- slot-aware search windows, early finish, and budget caps ----------------

def test_default_solve_uses_all_local_slots(tmp_tech, route):
    def concurrency(tech, expected):
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}
        overlapped = threading.Event()

        def sim(tech_, route_, n, cancel=None, **extra):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                if state["active"] >= expected:
                    overlapped.set()
            assert overlapped.wait(5), "the local slots never filled"
            with lock:
                state["active"] -= 1
            return ProbeResult(
                key=f"k{n}", n_stages=n, stage_length_um=1.0,
                delay_rise_s=1e-9, delay_fall_s=1e-9,
                tran_rise_s=(50e-12,) * n, tran_fall_s=(50e-12,) * n,
                run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2,
                cached=False)

        result = _solve(tech, route, 0.020, simulate_fn=sim)
        assert result.status == "cannot_meet"
        return state["peak"]

    # tmp_tech has 4 workers and no explicit local cap: all four are used.
    assert concurrency(tmp_tech, 4) == 4
    # An explicit hard local cap is the slot budget instead.
    capped = replace_tech(tmp_tech, local_max_jobs=3)
    assert concurrency(capped, 3) == 3


def test_configured_window_placement_and_priority(tmp_tech, route):
    seen = []
    tech = replace_tech(pin_start(tmp_tech, 8), max_stages=12, probe_window=5)
    # Sequential slots still use the probe_window minimum width; every initial
    # window count is probed in outward priority order around the estimate.
    sim = fake({n: 50 for n in range(1, 13)}, seen)
    result = _solve(tech, route, 0.020, simulate_fn=sim,
                    seed_fn=lambda *_: 8, batch=1)
    assert result.status == "cannot_meet"
    assert seen[:5] == [8, 9, 7, 10, 6]


def test_single_solve_batch_50_resolves_16_to_28_in_two_rounds(
        tmp_tech, route, monkeypatch):
    import longhaul.solve as solve_module

    tech = replace_tech(tmp_tech, max_stages=64)
    curve = {n: (40 if n >= 28 else 100) for n in range(1, 65)}
    rounds = []
    real = solve_module._dispatch_round

    def counting(*args, **kwargs):
        rounds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(solve_module, "_dispatch_round", counting)
    result = solve_module.solve(
        tech, route, 0.045, simulate_fn=fake(curve), batch=50,
        seed_fn=lambda *_: 16)
    assert (result.status, result.n_stages) == ("met", 28)
    assert len(rounds) <= 2


def test_early_finish_cancels_slower_window_probes_and_reports_met(tmp_tech, route):
    lock = threading.Lock()
    cancelled = []
    below = {1}
    above = {4, 5}
    slow = below | above
    started_slow = set()
    in_flight = threading.Event()
    above_cancelled = threading.Event()

    def sim(tech_, route_, n, cancel=None, **extra):
        if n in (2, 3):
            # Hold the deciding probes until every slower window probe is in
            # flight, so cancellation is not a thread-startup race.
            assert in_flight.wait(5), "slower window probes never started"
            delay = 50e-12 if n == 2 else 10e-12
            return ProbeResult(
                key=f"k{n}", n_stages=n, stage_length_um=1.0,
                delay_rise_s=1e-9, delay_fall_s=1e-9,
                tran_rise_s=(delay,) * n, tran_fall_s=(delay,) * n,
                run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2,
                cached=False)
        with lock:
            started_slow.add(n)
            if started_slow == slow:
                in_flight.set()
        if n in above:
            assert cancel is not None and cancel.wait(5)
            with lock:
                cancelled.append(n)
            above_cancelled.set()
            raise Cancelled("cancelled")
        # N=1 is below the passing N=3: it must finish even though the probes
        # above the passing count are cancelled once the bracket closes.
        assert above_cancelled.wait(5)
        assert cancel is not None and not cancel.cancelled
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=1.0,
            delay_rise_s=1e-9, delay_fall_s=1e-9,
            tran_rise_s=(50e-12,) * n, tran_fall_s=(50e-12,) * n,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2,
            cached=False)

    result = _solve(tmp_tech, route, 0.020, simulate_fn=sim,
                    seed_fn=lambda *_: 3, batch=5)
    assert (result.status, result.n_stages) == ("met", 3)
    assert result.failed == ()
    assert set(cancelled) == above
    assert 1 not in cancelled
    assert [k["n"] for k in result.probe_keys] == [1, 2, 3]


def test_cannot_meet_in_one_round_when_batch_covers_all_counts(
        tmp_tech, route, monkeypatch):
    import longhaul.solve as solve_module

    rounds = []
    real = solve_module._dispatch_round

    def counting(*args, **kwargs):
        rounds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(solve_module, "_dispatch_round", counting)
    curve = {n: 50 for n in range(1, 9)}
    result = _solve(tmp_tech, route, 0.020, simulate_fn=fake(curve),
                    seed_fn=lambda *_: 4, batch=8)
    assert result.status == "cannot_meet"
    assert len(rounds) == 1


def test_aimed_search_answers_match_width_two_across_grid_with_fewer_rounds(
        tmp_tech, route, monkeypatch):
    import longhaul.solve as solve_module

    real = solve_module._dispatch_round
    rounds = []

    def counting(*args, **kwargs):
        rounds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(solve_module, "_dispatch_round", counting)

    def run(seed, true_n, batch):
        rounds.clear()
        curve = {n: (40 if n >= true_n else 100) for n in range(1, 9)}
        result = solve_module.solve(
            tmp_tech, route, 0.045, simulate_fn=fake(curve), batch=batch,
            seed_fn=lambda *_: seed)
        assert (result.status, result.n_stages) == ("met", true_n), (seed, true_n)
        return len(rounds)

    narrow = wide = 0
    for seed in range(1, 9):
        for true_n in range(1, 9):
            narrow += run(seed, true_n, 2)
            wide += run(seed, true_n, 30)
    assert wide < narrow


def test_coarse_wary_early_finish_cancels_slower_decks(monkeypatch):
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    lock = threading.Lock()
    cancelled = []
    below = {1, 2}
    above = {5, 6, 7, 8}
    slow = below | above
    started_slow = set()
    in_flight = threading.Event()
    above_cancelled = threading.Event()

    def sim(tech, route, n, cancel=None, **extra):
        if n in (3, 4):
            # Wait until every slower deck is in flight before deciding, so
            # cancellation is not a probe-thread startup race.
            assert in_flight.wait(5), "slower decks never started"
            slew = 60e-12 if n == 3 else 40e-12
            return SlewProbe(n, slew, None)
        with lock:
            started_slow.add(n)
            if started_slow == slow:
                in_flight.set()
        if n in above:
            assert cancel is not None and cancel.wait(5)
            with lock:
                cancelled.append(n)
            above_cancelled.set()
            raise Cancelled("cancelled")
        # Counts below the passing N=4 must finish; above it are cancelled.
        assert above_cancelled.wait(5)
        assert cancel is not None and not cancel.cancelled
        return SlewProbe(n, 60e-12, None)

    done, failures = {}, {}
    seen_done = {}
    tech: Any = None
    route: Any = None
    status, chosen, error, logs = _wary_search(
        tech, route, 45e-12, 0.045, 8, 8, None, sim, None, done, failures,
        lambda *_: None, lambda n, p: seen_done.__setitem__(n, p), None,
        slots=8)
    assert (status, chosen.n_stages) == ("met", 4)
    assert error is None and logs == () and failures == {}
    assert set(cancelled) == above
    assert 1 not in cancelled and 2 not in cancelled
    assert sorted(done) == [1, 2, 3, 4]


@pytest.mark.parametrize("true_n", [1, 2, 5, 16, 28, 50, 64, 65])
def test_coarse_wary_width_16_closes_in_at_most_two_rounds(true_n, monkeypatch):
    import longhaul.solve as solve_module
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    rounds = []
    real = solve_module._dispatch
    monkeypatch.setattr(
        solve_module, "_dispatch",
        lambda tech, route, counts, *args, **kwargs: (
            rounds.append(list(counts)), real(tech, route, counts, *args, **kwargs))[1])

    def sim(tech, route, n, cancel=None, **extra):
        slew = 20e-12 if n >= true_n else 80e-12
        return SlewProbe(n, slew, None)

    tech: Any = None
    route: Any = None
    done, failures = {}, {}
    status, chosen, _error, _logs = _wary_search(
        tech, route, 45e-12, 0.045, 64, 16, None, sim, None, done, failures,
        lambda *_: None, None, None, slots=16)
    if true_n <= 64:
        assert (status, chosen.n_stages) == ("met", true_n)
    else:
        assert status == "cannot_meet"
    assert len(rounds) <= 2


def test_coarse_width_16_overlaps_round_two_and_cancels_slow_64(monkeypatch):
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    lock = threading.Lock()
    started, cancelled = [], []
    n64_started, n64_cancelled = threading.Event(), threading.Event()

    def sim(tech, route, n, cancel=None, **extra):
        with lock:
            started.append(n)
        if n == 64:
            n64_started.set()
            assert cancel is not None and cancel.wait(5)
            with lock:
                cancelled.append(n)
            n64_cancelled.set()
            raise Cancelled("cancelled")
        # Hold every faster probe until the slow N=64 deck is in flight, so a
        # bracket decision cannot cancel it before it starts.
        assert n64_started.wait(5), "the slow N=64 deck never started"
        slew = 20e-12 if n >= 16 else 80e-12
        return SlewProbe(n, slew, None)

    tech: Any = None
    route: Any = None
    done, failures = {}, {}
    status, chosen, error, _logs = _wary_search(
        tech, route, 45e-12, 0.045, 64, 16, None, sim, None, done, failures,
        lambda *_: None, None, None, slots=16)
    assert (status, chosen.n_stages) == ("met", 16)
    assert error is None and failures == {}
    assert n64_started.is_set() and n64_cancelled.is_set()
    assert 15 in started
    assert 64 in cancelled

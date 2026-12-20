import contextlib
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import (
    canned_result,
    fake_cap,
    fake_tech,
    patch_runner,
    synthetic_route,
    synthetic_tech,
)
from helpers import route as make_route

from longhaul import probe
from longhaul.compute import LOCAL, ComputeBudget
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.optimize import Schedule, run_wave
from longhaul.solve import solve
from longhaul.wire_rc import AnalyticalWireRCBackend


def a_fake_solve(state):
    lock = threading.Lock()

    def fake(tech, route, limit, cancel=None, batch=None, ledger=None, max_tran_ns=None):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["now"] -= 1
        return canned_result(route, limit)

    return fake


def a_gated_fake_solve(state, expected):
    """Hold probes until `expected` overlap, then release and record the peak."""
    lock = threading.Lock()
    overlapped = threading.Event()

    def fake(tech, route, limit, cancel=None, batch=None, ledger=None, max_tran_ns=None):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            if state["now"] >= expected:
                overlapped.set()
        assert overlapped.wait(5), "the probes never overlapped"
        with lock:
            state["now"] -= 1
        return canned_result(route, limit)

    return fake


def test_schedule_defaults_to_half_the_workers_when_local():
    tech = SimpleNamespace(workers=24, cfg=SimpleNamespace(execution_lsf=None))
    with Schedule(tech) as schedule:
        assert schedule.jobs == 12


def test_schedule_defaults_to_the_farm_cap_when_lsf_is_enabled():
    tech = SimpleNamespace(
        workers=24,
        cfg=SimpleNamespace(execution_lsf=SimpleNamespace(enabled=True, max_jobs=200)))
    with Schedule(tech) as schedule:
        assert schedule.jobs == 200


def test_wave_rows_carry_the_solve_result_for_the_solve_tab():
    # Solve best must be able to present the candidate's own SolveResult (probe,
    # waveform location, verdict) without resolving the route.
    tech = synthetic_tech()
    routes = [synthetic_route()]
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(routes[0], 0.5)],
                        solve_fn=a_fake_solve({"now": 0, "max": 0}))
    row = wave.rows[0]
    assert row.result is not None
    assert row.result.route == row.route
    assert row.result.probe is not None
    assert row.result.status == row.status


def test_a_wave_runs_every_candidate_and_bounds_concurrency():
    tech = synthetic_tech()
    state = {"now": 0, "max": 0}
    routes = [replace(synthetic_route(), length_um=100.0 * (i + 1)) for i in range(6)]
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, [(r, 0.5) for r in routes],
                        solve_fn=a_gated_fake_solve(state, 2))
    assert [r.status for r in wave.rows] == ["met"] * 6
    assert state["max"] == 2
    assert (wave.simulated, wave.cached) == (6, 0)


@pytest.mark.parametrize(("farm_enabled", "expected"), [(True, 4), (False, 2)])
def test_narrow_generator_wave_uses_idle_farm_slots(monkeypatch, farm_enabled, expected):
    import longhaul.optimize as optimize

    tech = synthetic_tech()
    tech.cfg.execution_lsf = SimpleNamespace(enabled=farm_enabled, max_jobs=4)
    calls = []

    def solve(tech, route, limit, *, batch, **kwargs):
        calls.append(batch)
        return canned_result(route, limit)

    monkeypatch.setattr(optimize, "solve", solve)
    with Schedule(tech, jobs=4) as schedule:
        result = run_wave(schedule, ((r, 0.5) for r in [synthetic_route()]),
                          solve_fn=solve, executor=object() if farm_enabled else None)
    assert len(result.rows) == 1 and calls == [expected]


def test_a_cached_candidate_records_no_launches():
    tech = synthetic_tech()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, max_tran_ns=None):
        return replace(canned_result(route, limit), simulated=0, cached=3)

    routes = [replace(synthetic_route(), length_um=100.0 * (i + 1)) for i in range(4)]
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, [(r, 0.5) for r in routes], solve_fn=fake)
    assert (wave.simulated, wave.cached) == (0, 12)


def test_a_failed_candidate_is_a_row_not_an_error():
    tech = synthetic_tech()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, max_tran_ns=None):
        return canned_result(route, limit, status="failed")

    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(synthetic_route(), 0.5)], solve_fn=fake)
    assert wave.rows[0].status == "failed" and wave.rows[0].reason == "boom"


def test_width_candidates_cross_a_track_boundary(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)

    def fake_sim(tech_, route, n, cancel=None, end=None, netlists=None, ledger=None,
                 max_tran_ns=None, **kw):
        return probe.ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=route.length_um / n,
            delay_rise_s=1e-10, delay_fall_s=1e-10,
            tran_rise_s=(1e-11,) * n, tran_fall_s=(1e-11,) * n,
            run_dir=Path("/nonexistent"), seconds=0.0, ngspice_runs=2, cached=False)

    def real_solve(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        return solve(tech_, route, limit, cancel=cancel, batch=1, ledger=ledger,
                     simulate_fn=fake_sim)

    routes = [replace(make_route(pdk), layer="Metal1", below_layer="FOX",
                      above_layer="Metal2", width_factor=w)
              for w in (1.5, 2.0)]
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, [(r, 0.5) for r in routes], solve_fn=real_solve)
    assert [r.status for r in wave.rows] == ["met", "met"]
    assert [r.space_um for r in wave.rows] == pytest.approx([0.18, 0.52])
    assert [r.track_pitch_um for r in wave.rows] == pytest.approx([0.42, 0.42])


def test_a_route_rejected_before_the_solve_is_skipped():
    tech = synthetic_tech()
    bad = replace(synthetic_route(), layer="Metal2", below_layer="Metal4")
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(bad, 0.5)],
                        solve_fn=lambda *a, **k: pytest.fail("should not solve"))
    assert wave.rows[0].status == "skipped"
    assert "below_layer" in wave.rows[0].reason


def test_optimizer_refuses_width_that_needs_more_locked_via_cuts(pdk, tmp_path):
    from longhaul.model import wire_model

    tech = fake_tech(pdk, tmp_path)
    calls = []
    wide = replace(make_route(pdk), width_factor=10.0, via_cuts=1)
    two_cuts = replace(wide, via_cuts=2)

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, max_tran_ns=None):
        calls.append(route.via_cuts)
        return canned_result(route, limit)

    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(wide, 0.5), (two_cuts, 0.5)], solve_fn=fake)
    # The too-narrow cut count is a field-specific skip before any probe starts.
    assert wave.rows[0].status == "skipped"
    assert wave.rows[0].reason.startswith("via_cuts")
    assert calls == [2]
    # The two-cut counterpart is the route that solves, and its geometry agrees.
    assert wave.rows[1].status == "met" and wave.rows[1].route.via_cuts == 2
    assert wire_model(*pdk.model_args, two_cuts, cap_fn=fake_cap).cuts == 2


def test_a_route_the_wire_backend_refuses_is_skipped():
    tech = synthetic_tech()
    tech.wire_rc_backend = AnalyticalWireRCBackend()
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(synthetic_route(), 0.5)],
                        solve_fn=lambda *a, **k: pytest.fail("should not solve"))
    assert wave.rows[0].status == "skipped"
    assert "below_layer" in wave.rows[0].reason


def test_cancel_before_the_wave_runs_nothing():
    tech = synthetic_tech()
    token = CancelToken()
    token.cancel()
    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, [(synthetic_route(), 0.5)], cancel=token,
                        solve_fn=lambda *a, **k: pytest.fail("should not solve"))
    assert wave.rows == []


@pytest.mark.slow
def test_solve_batch_sets_the_n_scan_width(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    # Raise probe_window so the batch (not the window) caps the scan width.
    tech.cfg = replace(tech.cfg, max_stages=4, probe_window=4)
    # A width-4 round covers all four counts 1..4 at once.

    def measured(batch):
        state = {"now": 0, "max": 0}
        lock = threading.Lock()
        overlapped = threading.Event()

        def fake(tech_, route, n, cancel=None, end=None, netlists=None, ledger=None, max_tran_ns=None):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
                if state["now"] >= batch:
                    overlapped.set()
            assert overlapped.wait(5), "the batch probes never overlapped"
            with lock:
                state["now"] -= 1
            return probe.ProbeResult(
                key=f"k{n}", n_stages=n, stage_length_um=1.0,
                delay_rise_s=1e-10, delay_fall_s=1e-10,
                tran_rise_s=(1e-6,) * n, tran_fall_s=(1e-6,) * n,
                run_dir=Path("/nonexistent"), seconds=0.0, ngspice_runs=2, cached=False)

        result = solve(tech, make_route(pdk), 0.5, simulate_fn=fake, batch=batch)
        assert result.status == "cannot_meet"
        return state["max"]

    assert measured(1) == 1
    assert measured(4) == 4


# --- Task 8: a probe is counted when it is admitted, not when it finishes ----


def _values(deck):
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None
                                 and deck.end.kind == "restorer" else 0)
    values = {"q_rise": 2e-13, "q_fall": 1.8e-13, "i_init": 1e-6}
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.07
            values[f"irg_{k}_{edge}"] = 0.005
    from helpers import orient_cycle_values

    return orient_cycle_values(deck, values)


def counting_runner(calls, lock, fail=False):
    """A real-deck runner that records every deck it starts."""
    def run(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        with lock:
            calls.append(deck.edge)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("boom" if fail else "ok")
        if fail:
            raise SimulationFailed("measurement missing", [workdir / f"{deck.edge}.log"])
        return deck, RunOutput(_values(deck), "ok", 0.1, runs=1)
    return run


def four_routes(pdk):
    return [replace(make_route(pdk), length_um=1000.0 * (i + 1)) for i in range(4)]


@pytest.mark.parametrize("jobs", [1, 3])
@pytest.mark.slow
def test_a_wave_reports_the_launches_it_observed(pdk, tmp_path, monkeypatch, jobs):
    tech = fake_tech(pdk, tmp_path)
    # The scripted decks pass at their first probed count (N=1).
    calls, lock = [], threading.Lock()
    patch_runner(monkeypatch, tech, counting_runner(calls, lock))
    ledger = probe.ProbeLedger()
    with Schedule(tech, jobs=jobs) as schedule:
        wave = run_wave(schedule, [(r, 2.0) for r in four_routes(pdk)], ledger=ledger)
    # jobs=1 gives the one candidate in flight both local slots (batch=2), so
    # its round queues N=1 and N=64; whether the speculative N=64 starts before
    # N=1 passes and cancels it is a scheduling race, so launched/simulated may
    # be anywhere from the 4 required N=1 probes up to 8. jobs=3 splits the two
    # slots over two candidates (batch=1) and stops once N=1 passes, leaving
    # N=64 queued, so each candidate launches just N=1 (4 launches).
    assert [r.status for r in wave.rows] == ["met"] * 4
    assert all(r.result is not None and r.n_stages == 1 for r in wave.rows)
    for row in wave.rows:
        assert row.result is not None
        counts = {entry["n"] for entry in row.result.probe_keys}
        assert 1 in counts  # every candidate probed its required N=1 answer
        assert counts <= {1, 64}  # N=64 is the only speculative count
    assert wave.cached == 0
    assert wave.simulated == ledger.launched == len(calls)
    assert 4 <= wave.simulated <= (8 if jobs == 1 else 4)


@pytest.mark.slow
def test_a_wave_serves_a_cached_candidate_without_launching(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    # The scripted decks pass at their first probed count (N=1).
    calls, lock = [], threading.Lock()
    patch_runner(monkeypatch, tech, counting_runner(calls, lock))
    routes = four_routes(pdk)
    warm = routes[-1]
    # Warm the cache by solving the warm route first, so the run's probes for
    # it are cache hits whatever count the search probes first.
    solve(tech, warm, 2.0)
    with lock:
        calls.clear()
    ledger = probe.ProbeLedger()
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(r, 2.0) for r in routes], ledger=ledger)
    # The warm solve itself has two slots: it may cache both N=1 and N=64, or
    # only N=1 if N=64 is cancelled before starting. The wave always serves the
    # warm route's required N=1 from cache; whether N=64 starts for each route
    # (and whether the warm route hits it) is a scheduling race. Launched and
    # cached counts therefore range from the 4 required probes (3 launches + 1
    # cache hit) up to all 8 probes (at most 7 launches + 2 cache hits).
    assert [r.status for r in wave.rows] == ["met"] * 4
    assert all(r.result is not None and r.n_stages == 1 for r in wave.rows)
    for row in wave.rows:
        assert row.result is not None
        counts = {entry["n"] for entry in row.result.probe_keys}
        assert 1 in counts  # every route probed its required N=1 answer
        assert counts <= {1, 64}
    cold = wave.rows[:-1]
    warm_row = wave.rows[-1]
    assert all(r.cached == 0 and 1 <= r.simulated <= 2 for r in cold)
    assert warm_row.cached >= 1 and warm_row.simulated <= 1
    assert warm_row.cached + warm_row.simulated <= 2
    assert wave.simulated == ledger.launched == len(calls)
    assert wave.cached == ledger.hits
    assert 3 <= wave.simulated <= 7
    assert 1 <= wave.cached <= 2
    assert 4 <= wave.simulated + wave.cached <= 8


def test_a_wave_stops_reporting_progress_once_cancelled():
    tech = synthetic_tech()
    token = CancelToken()
    messages = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, max_tran_ns=None):
        token.cancel()  # the user cancels while this candidate is running
        return canned_result(route, limit)

    routes = [replace(synthetic_route(), length_um=100.0 * (i + 1)) for i in range(3)]
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(r, 0.5) for r in routes], cancel=token,
                        solve_fn=fake, on_progress=messages.append)
    # The completed candidate is kept, but no progress tick is reported for
    # it (or anything after it) once the token is cancelled.
    assert messages == []
    assert len(wave.rows) == 1


def test_a_wave_stops_forwarding_executor_progress_once_cancelled():
    tech = synthetic_tech()
    token = CancelToken()
    messages = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None,
             max_tran_ns=None, executor=None, progress=None):
        token.cancel()
        if progress is not None:
            progress("LSF job running")  # an executor status tick, forwarded
        return canned_result(route, limit)

    routes = [replace(synthetic_route(), length_um=100.0 * (i + 1)) for i in range(3)]
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(r, 0.5) for r in routes], cancel=token,
                        solve_fn=fake, executor=object(),
                        on_progress=messages.append)
    assert messages == []
    assert len(wave.rows) == 1


# -- Phase 3: skyline front equivalence and scored_view scale -------------------


def test_the_skyline_front_matches_the_naive_reference():
    import random

    from longhaul.optimize import _front

    def naive(entries):
        flags = []
        for i, v in enumerate(entries):
            if v is None:
                flags.append(False)
                continue
            dominated = any(
                j != i and e is not None
                and all(a <= b for a, b in zip(e, v))
                and any(a < b for a, b in zip(e, v))
                for j, e in enumerate(entries))
            flags.append(not dominated)
        return flags

    rng = random.Random(1234)
    for dims in (2, 3, 4):
        for _trial in range(60):
            entries = []
            for _index in range(rng.randrange(0, 40)):
                if rng.random() < 0.15:
                    entries.append(None)
                else:
                    # A tiny value range forces exact duplicates and partial ties.
                    entries.append(tuple(rng.randrange(4) for _ in range(dims)))
            assert _front(entries) == naive(entries), entries
    # Mixed dimensions and NaN values, in the same list at once.
    for _trial in range(60):
        entries = []
        for _index in range(rng.randrange(0, 40)):
            if rng.random() < 0.15:
                entries.append(None)
            else:
                entries.append(tuple(
                    rng.choice((0, 1, 2, 3, float("nan")))
                    for _ in range(rng.randrange(1, 5))))
        assert _front(entries) == naive(entries), entries


def test_scored_view_at_n1000_stays_fast():
    import random

    from longhaul.optimize import CandidateRow, references, scored_view
    from longhaul.optimize_spec import KnobRange, Problem

    problem = Problem(
        name="bench", locked={},
        free={"width_factor": KnobRange(1.0, 10.0, 0.01),
              "drive": (1, 2, 4, 8, 16),
              "layer": ("Metal1", "Metal2", "Metal3", "Metal4"),
              "max_tran_ns": KnobRange(0.1, 1.0, 0.01)},
        weights={"delay": 1.0, "energy": 0.0, "area": 0.0},
        max_tran_ns=0.5)
    rng = random.Random(42)
    rows = []
    for i in range(1000):
        route = replace(
            synthetic_route(),
            length_um=500.0 + rng.random() * 9000.0,
            width_factor=1.0 + (i % 900) * 0.01,
            drive=(1, 2, 4, 8, 16)[i % 5],
            layer=("Metal1", "Metal2", "Metal3", "Metal4")[i % 4])
        delay = (0.8 + rng.random() * 2.0) * 1e-9
        rows.append(CandidateRow(
            route=route, status="met", n_stages=1 + i % 7,
            delay_worst_s=delay, delay_base_s=delay * 0.9, delay_late_s=delay,
            window_s=delay * 0.1, worst_tran_s=1e-10,
            energy_cycle_j=(0.5 + rng.random() * 3.0) * 1e-12,
            area_um2=50.0 + rng.random() * 400.0, wave=1 + i // 100,
            max_tran_ns=0.1 + (i % 90) * 0.01))
    refs = references(problem, rows[0])
    timings = []
    for _rep in range(3):
        started = time.monotonic()
        views = scored_view(problem, rows, refs)
        timings.append(time.monotonic() - started)
    assert len(views) == 1000
    assert min(timings) < 0.75, f"scored_view at N=1000 took {min(timings):.2f} s"


# --- slot sharing across a wave -------------------------------------------------

def test_local_wave_splits_its_slots_across_candidates_in_flight():
    tech = synthetic_tech(workers=6)
    routes = [replace(synthetic_route(), length_um=1000.0 * (i + 1)) for i in range(3)]
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}
    overlapped = threading.Event()
    batches = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **extra):
        with lock:
            batches.append(batch)
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["active"] >= 2:
                overlapped.set()
        assert overlapped.wait(5), "the candidates never overlapped"
        with lock:
            state["active"] -= 1
        return canned_result(route, limit)

    with Schedule(tech, jobs=2) as schedule:
        wave = run_wave(schedule, [(r, 0.5) for r in routes], solve_fn=fake)
    assert wave.rows and all(row.status == "met" for row in wave.rows)
    # 6 local slots, 2 candidates in flight -> 3 probes each, never > 6.
    assert batches == [3, 3, 3]
    assert state["peak"] == 2
    assert state["peak"] * max(batches) <= 6


def test_local_wave_never_oversubscribes_when_jobs_exceed_slots():
    tech = synthetic_tech(workers=3)
    routes = [replace(synthetic_route(), length_um=1000.0 * (i + 1)) for i in range(6)]
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}
    overlapped = threading.Event()
    batches = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **extra):
        with lock:
            batches.append(batch)
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["active"] >= 3:
                overlapped.set()
        assert overlapped.wait(5), "the three slots never filled"
        with lock:
            state["active"] -= 1
        return canned_result(route, limit)

    with Schedule(tech, jobs=5) as schedule:
        run_wave(schedule, [(r, 0.5) for r in routes], solve_fn=fake)
    # 5 desired candidates but only 3 local slots: at most 3 candidates, one
    # probe each, so total concurrent simulations never exceed 3.
    assert state["peak"] <= 3
    assert state["peak"] == 3
    assert batches and all(batch == 1 for batch in batches)


class _StepClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


def test_a_wave_reports_in_flight_points_as_they_change():
    tech = synthetic_tech(workers=4)
    routes = [replace(synthetic_route(), length_um=100.0 * (i + 1)) for i in range(3)]
    started = [threading.Event() for _ in routes]
    release = [threading.Event() for _ in routes]

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        index = round(route.length_um / 100.0) - 1
        started[index].set()
        assert release[index].wait(5)
        return canned_result(route, limit)

    flights = []
    holder = {}

    def run():
        with Schedule(tech, jobs=2) as schedule:
            holder["wave"] = run_wave(
                schedule, [(r, 0.5) for r in routes], solve_fn=fake,
                on_flight=flights.append)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert started[0].wait(5) and started[1].wait(5)
        deadline = time.monotonic() + 5
        while flights != [2] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert flights == [2]
        release[0].set()
        assert started[2].wait(5)
        deadline = time.monotonic() + 5
        while flights != [2, 1, 2] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert flights == [2, 1, 2]
        release[1].set()
        deadline = time.monotonic() + 5
        while flights != [2, 1, 2, 1] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert flights == [2, 1, 2, 1]
        release[2].set()
    finally:
        for event in release:
            event.set()
        thread.join(10)
    assert not thread.is_alive()
    assert [row.status for row in holder["wave"].rows] == ["met"] * 3
    assert flights == [2, 1, 2, 1, 0]


def test_a_cancelled_wave_does_not_report_flight_changes_after_cancel():
    tech = synthetic_tech(workers=2)
    routes = [synthetic_route()]
    token = CancelToken()
    flights = []
    started, proceed = threading.Event(), threading.Event()
    holder = {}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        started.set()
        assert proceed.wait(5)
        if cancel is not None:
            cancel.cancel()
        return canned_result(route, limit)

    def run():
        with Schedule(tech, jobs=1) as schedule:
            holder["wave"] = run_wave(
                schedule, [(r, 0.5) for r in routes], solve_fn=fake,
                cancel=token, on_flight=flights.append)

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(5)
    deadline = time.monotonic() + 5
    while flights != [1] and time.monotonic() < deadline:
        time.sleep(0.005)
    assert flights == [1]
    proceed.set()
    thread.join(10)
    assert not thread.is_alive()
    assert len(holder["wave"].rows) == 1
    assert flights == [1]


def test_a_wave_slot_use_integrates_running_simulations_against_slots():
    tech = synthetic_tech(workers=4)
    budget = ComputeBudget(local=4)
    client = budget.client("study", interactive=False)
    tech.client = lambda: client
    routes = [replace(synthetic_route(), length_um=100.0 * (i + 1)) for i in range(2)]
    clock = _StepClock()
    started = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    one_left = threading.Event()
    active_counts = []
    callback = active_counts.append
    client.add_listener(callback)
    waves = {}

    def on_flight(count):
        if count == 1:
            one_left.set()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        index = round(route.length_um / 100.0) - 1
        stack = contextlib.ExitStack()
        try:
            for _ in range(batch or 1):
                stack.enter_context(tech_.client().slot(LOCAL, cancel))
            assert tech_.client().active_simulations() <= 4
            started[index].set()
            assert release[index].wait(5)
            return canned_result(route, limit)
        finally:
            stack.close()

    def run():
        with Schedule(tech, jobs=2) as schedule:
            waves["wave"] = run_wave(
                schedule, [(r, 0.5) for r in routes], solve_fn=fake,
                clock=clock, on_flight=on_flight)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert started[0].wait(5) and started[1].wait(5)
        # Two candidates in flight, batch=2 simulations each, against 4 slots.
        assert max(active_counts) <= 4
        assert client.active_simulations() == 4
        clock.now = 10.0
        release[0].set()
        assert one_left.wait(5)
        assert client.active_simulations() == 2
        clock.now = 15.0
        release[1].set()
    finally:
        for event in release:
            event.set()
        thread.join(10)
        client.remove_listener(callback)
    assert not thread.is_alive()
    wave = waves["wave"]
    assert wave.capacity == 4
    assert wave.seconds == pytest.approx(15.0)
    # 4 simulations for 10 s, then 2 for 5 s -> 50 simulation-seconds of 60.
    assert wave.slot_seconds == pytest.approx(50.0)
    assert wave.capacity_seconds == pytest.approx(4 * 15.0)
    assert wave.slot_use_pct == pytest.approx(100.0 * 50.0 / 60.0)
    assert client.active_simulations() == 0


def test_a_cancelled_simulation_stays_counted_until_it_stops():
    tech = synthetic_tech(workers=2)
    budget = ComputeBudget(local=2)
    client = budget.client("study", interactive=False)
    tech.client = lambda: client
    token = CancelToken()
    started, stop = threading.Event(), threading.Event()
    active_counts = []
    callback = active_counts.append
    client.add_listener(callback)
    holder = {}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        with tech_.client().slot(LOCAL, cancel):
            started.set()
            assert stop.wait(5)
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
        return canned_result(route, limit)

    def run():
        with Schedule(tech, jobs=1) as schedule:
            holder["wave"] = run_wave(
                schedule, [(synthetic_route(), 0.5)], solve_fn=fake,
                cancel=token)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert started.wait(5)
        assert client.active_simulations() == 1
        token.cancel()
        # Cancellation does not remove the simulation until it actually stops.
        assert client.active_simulations() == 1
        stop.set()
    finally:
        stop.set()
        thread.join(10)
        client.remove_listener(callback)
    assert not thread.is_alive()
    assert holder["wave"].rows[0].status == "cancelled"
    assert client.active_simulations() == 0
    assert active_counts == [1, 0]

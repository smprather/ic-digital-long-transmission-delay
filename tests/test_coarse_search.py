"""The coarse transient seed: what it measures, where it runs, what it keeps (#69)."""

import dataclasses
import math
import re
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from longhaul.coarse_search import FastStageSeed, seed_key, slew_deck
from longhaul.config import LsfSettings
from longhaul.drive import measure_drive_ohms
from longhaul.execution import LocalExecutor
from longhaul.lsf import LsfExecutor, Scheduler
from longhaul.model import default_route, end_spec
from longhaul.ngspice import RunOutput
from longhaul.probe import ProbeLedger
from longhaul.solve import solve

_ANY: Any = None


def _route(tech, **changes):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    return dataclasses.replace(route, length_um=2000.0, decap_count=0,
                               decap_neighbors=False, **changes)


@pytest.mark.slow
def test_slew_deck_keeps_only_the_crossings_the_seed_reads(tech):
    route = _route(tech, supply_pin_ohms=5.0)
    end = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, end), ideal_cell=True)
    deck = slew_deck(tech, route, tech.wire(route), end, netlists, 3, 0.5, mesh_pieces=2)
    names = set(deck.names)
    assert not [n for n in names if n.startswith(("irs_", "ire_"))]
    expected = {"a_rise", "a_fall", "pre1", "pre2", "pre3"} | {
        f"{band}{k}_{edge}" for band in ("lo", "hi", "at")
        for k in (1, 2, 3) for edge in ("rise", "fall")}
    assert names == expected


class _Recording:
    def __init__(self, inner):
        self.inner, self.jobs = inner, []

    def run_probe(self, job, work_dir, **kwargs):
        self.jobs.append(job)
        return self.inner.run_probe(job, work_dir, **kwargs)

    def close(self):
        pass


@pytest.mark.slow
def test_the_seed_runs_through_the_executor_caches_and_cleans_up(tech, tmp_path):
    route = _route(tech)
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    wire = tech.wire(route)
    limit, max_stages = 0.5, 12
    base = LocalExecutor(tech.transient_backend, client=tech.client())

    def run(directory):
        executor, ledger = _Recording(base), ProbeLedger()
        seed = FastStageSeed(tech, directory, ledger=ledger.scope(), executor=executor)
        return seed, executor, ledger, seed(cell, wire, route, limit, max_stages)

    # The slew decks need the cell's measured drive, memoized per tech: whether
    # an earlier test already measured it depends on test order, so measure it
    # here and the recorded runs hold only seed probes.
    measure_drive_ohms(tech, cell)
    first_dir = tmp_path / "seed-1"
    seed, executor, ledger, found = run(first_dir)
    assert found is not None, seed.fallback
    assert seed.probes and len(executor.jobs) == len(seed.probes) == ledger.launched
    backend = tech.transient_backend
    for job in executor.jobs:
        assert job.retries == 0 and job.backend_identity == backend.identity
        deck = job.make_deck(job.decks[0], None)
        assert job.simulator_args == backend.args_for_deck(deck)
        # A farm worker gets the detuned deck text and these options, not the
        # deck's accuracy tag (ngspice's options travel in the deck itself).
        farm = LsfExecutor(LsfSettings(enabled=True, queue="q", project=None, max_jobs=1,
                                       memory_mb=512, timeout_s=1.0),
                           backend_identity="unused", work_dir=tmp_path / "farm")
        _dir, _name, request = farm._prepare(job)
        assert request["backend"] == backend.identity
        assert request.get("simulator_args", []) == list(job.simulator_args)
        attempts = request["edges"][0]["attempts"]
        assert len(attempts) == 1 and attempts[0]["names"] == list(deck.names)
        assert ".options reltol=0.01 vntol=1e-5 abstol=1e-11 trtol=14" in attempts[0]["text"]
    assert not first_dir.exists()  # the coarse scratch is removed
    assert list((tech.cache_dir / "seed-probes").glob("*.json"))

    again, executor, ledger, found_again = run(tmp_path / "seed-2")
    assert found_again == found
    assert executor.jobs == [] and again.probes == []
    assert ledger.launched == 0 and ledger.hits == again.cached > 0


@pytest.mark.slow
def test_a_failed_coarse_probe_keeps_its_logs_and_falls_back(tech, tmp_path):
    from longhaul.errors import SimulationFailed

    class Failing:
        def run_probe(self, job, work_dir, **_kwargs):
            (work_dir / "n.log").write_text("boom")
            raise SimulationFailed("coarse deck failed")

        def close(self):
            pass

    # A length no other test seeds: the session tech's seed cache is shared.
    route = dataclasses.replace(_route(tech), length_um=2345.0)
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    measure_drive_ohms(tech, cell)  # only the coarse probes fail, not the drive
    directory = tmp_path / "seed"
    seed = FastStageSeed(tech, directory, executor=Failing())
    assert seed(cell, tech.wire(route), route, 0.5, 12) is None
    assert "coarse deck failed" in (seed.fallback or "")
    assert list(directory.rglob("n.log"))  # kept for the report


@pytest.mark.slow
def test_the_seed_reports_each_coarse_simulation(tech, tmp_path):
    """The coarse pass is the long part of a tight solve; it must not be silent."""
    route = dataclasses.replace(_route(tech), length_um=2468.0)
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    said = []
    seed = FastStageSeed(tech, tmp_path / "seed", progress=said.append)
    assert seed(cell, tech.wire(route), route, 0.5, 12) is not None, seed.fallback
    assert any(m.startswith("coarse search: simulating N=") for m in said), said
    assert any(re.match(r"coarse search: N=\d+: worst \d", m) for m in said), said


@pytest.mark.slow
def test_a_limit_far_below_one_stage_is_answered_by_one_simulation(tech, tmp_path):
    route = dataclasses.replace(_route(tech), length_um=2469.0)
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    measure_drive_ohms(tech, cell)
    executor = _Recording(LocalExecutor(tech.transient_backend, client=tech.client()))
    seed = FastStageSeed(tech, tmp_path / "seed", executor=executor)
    plan = seed(cell, tech.wire(route), route, 0.001, 12)
    assert plan is not None, seed.fallback
    assert len(executor.jobs) == 1
    assert seed.probes == [1]
    # One stage with a twelfth of the route: the fastest stage the solve allows.
    assert plan.fastest_stage_s is not None and plan.fastest_stage_s > 2 * 0.001e-9
    assert plan.stage_um == pytest.approx(2469.0 / 12)


@pytest.mark.slow
def test_solve_says_why_an_impossible_limit_was_not_searched(tech):
    route = dataclasses.replace(_route(tech), length_um=2470.0)
    said = []
    result = solve(tech, route, 0.001, progress=said.append)
    assert result.status == "cannot_meet" and result.best_n is None
    assert result.fast_seed is not None
    assert result.fast_seed.decision == "below_one_stage"
    assert result.probe_keys == ()  # nothing was simulated at full accuracy
    # The check is what this solve did: a sweep must not count it as a cache hit.
    assert (result.simulated, result.cached) == (1, 0)
    again = solve(tech, route, 0.001)
    assert (again.simulated, again.cached) == (0, 1)
    warning, = [w for w in result.warnings if "no stage count can meet" in w]
    assert re.search(r"can meet 0\.001 ns: one stage with [\d.]+ um of wire "
                     r"already takes [\d.]+ ns", warning), warning


def test_a_coarse_spectre_job_round_trips_through_the_farm_as_its_coarse_backend(
        pdk, tmp_path):
    import json

    from helpers import fake_tech
    from helpers import route as make_route

    from longhaul.config import LsfSettings
    from longhaul.farm_worker import run_request
    from longhaul.model import end_spec
    from longhaul.spectre import SpectreTransientBackend

    configured = ("+aps=moderate", "-mt")
    coarse = ("-mt", "+aps=liberal")
    tech = fake_tech(pdk, tmp_path / "cache")
    tech.cfg = dataclasses.replace(pdk.cfg, simulator="spectre", osdi=(),
                                   simulator_args=configured)
    backend = SpectreTransientBackend("sp-1", simulator_args=configured)
    tech.transient_backend = backend
    route = make_route(pdk, length_um=2000.0)
    reduced = dataclasses.replace(route, decap_count=0, decap_neighbors=False)
    end = end_spec(tech.cfg, tech.catalog, reduced)
    netlists = {cell.name: pdk.cfg.netlists[0]
                for cell in tech.cells_for(reduced, end)}
    deck = slew_deck(tech, reduced, tech.wire(reduced), end, netlists, 3, 0.5,
                     mesh_pieces=2)
    args = backend.args_for_deck(deck)
    assert args == coarse
    expected = SpectreTransientBackend("sp-1", simulator_args=coarse).identity
    assert expected != backend.identity

    def spectre_run(deck, workdir, cancel, simulator_args=(), deck_timeout_min=None):
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        return RunOutput({name: 1.0 for name in deck.names}, "ok", 0.01, 1)

    class SpectreScheduler:
        """Submit by running the real farm worker; report done at once."""

        def __init__(self):
            self.next_id = 1
            self.names = {}
            self.requests = []

        def submit(self, spec):
            job_id = str(self.next_id)
            self.next_id += 1
            self.names[job_id] = spec.name
            job_dir = Path(spec.cwd)
            request = json.loads((job_dir / "request.json").read_text())
            self.requests.append(request)
            assert run_request(
                job_dir / "request.json", job_dir / "response.json",
                backends={"spectre": (spectre_run, lambda: "sp-1")}) == 0
            return job_id

        def status(self, job_id):
            return "done", self.names[job_id]

        def cancel(self, job_id):
            pass

        def find(self, name):
            return None

    settings = LsfSettings(enabled=True, queue="q", project=None, max_jobs=1,
                           memory_mb=512, timeout_s=1.0, poll_interval_s=0.01)
    scheduler = SpectreScheduler()
    farm = LsfExecutor(settings, simulator_id="sp-1",
                       backend_identity=backend.identity,
                       simulator_args=configured, scheduler=cast(Scheduler, scheduler),
                       study_id="seed", work_dir=tmp_path / "farm")
    try:
        seed = FastStageSeed(tech, tmp_path / "seed", executor=farm)
        values = seed._run(deck, "seedkey", args, 3, None, None)
    finally:
        farm.close()
    assert set(values) == set(deck.names)
    assert len(scheduler.requests) == 1
    request = scheduler.requests[0]
    assert request["backend"] == expected
    assert request["simulator_args"] == list(coarse)
    assert request["simulator"] == "sp-1"


def test_seed_key_tracks_crossings_measured_from_saved_waveforms(pdk, tmp_path):
    from helpers import fake_tech

    from longhaul.deck import Deck
    from longhaul.measure import Crossing, Measure, Signal

    tech = fake_tech(pdk, tmp_path)
    crossing = Crossing(Signal("v", "in"), 0.5, "rise")
    measure = Measure("a_rise", "when", targ=crossing)
    deck = Deck(text="* search\n.probe tran v(in)\n.end\n", edge="n1",
                n_stages=1, tstop_s=1e-9, names=("a_rise",), derate=1.0,
                measures=(measure,))
    later = dataclasses.replace(measure, targ=dataclasses.replace(crossing, after_s=1e-10))
    changed = dataclasses.replace(deck, measures=(later,))
    assert seed_key(tech, deck, ()) != seed_key(tech, changed, ())


def test_seed_key_tracks_extra_includes_and_their_dependencies(pdk, tmp_path):
    from helpers import fake_tech

    from longhaul.deck import Deck

    tech = fake_tech(pdk, tmp_path / "cache")
    extra = tmp_path / "extra.spice"
    nested = tmp_path / "options.spice"
    extra.write_text('.include "options.spice"\n')
    nested.write_text(".option TEMP=25\n")
    deck = Deck(text=f'* search\n.include "{extra}"\n.end\n', edge="n1",
                n_stages=1, tstop_s=1e-9, names=(), derate=1.0)
    key = seed_key(tech, deck, ())
    nested.write_text(".option TEMP=85\n")
    changed = seed_key(tech, deck, ())
    assert changed != key
    extra.write_text(".option TEMP=105\n")
    assert seed_key(tech, deck, ()) not in (key, changed)


def test_attached_caches_are_read_for_coarse_seeds_without_writing(
        pdk, tmp_path, monkeypatch):
    import json

    # The one-stage check for a tight limit is another cached coarse deck; this
    # test fills the cache with the search's decks only.
    monkeypatch.setattr("longhaul.coarse_search._ASK_ONE_STAGE", 0.0)

    from helpers import cycle_values, fake_tech

    from longhaul.compute import ComputeBudget
    from longhaul.transient import NgspiceTransientBackend

    tech = fake_tech(pdk, tmp_path / "cache")
    tech.transient_backend = NgspiceTransientBackend("ngspice-test")
    tech.compute = ComputeBudget(local=2)
    tech.client = lambda: tech.compute.default_client
    tech.revision = "rev-test"
    route = dataclasses.replace(_route(tech), length_um=3456.789)
    limit_ns, max_stages = 0.020, 12
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    wire = tech.wire(route)
    end = end_spec(tech.cfg, tech.catalog, route)
    attached_cache = tmp_path / "attached" / "cache"
    # Each run produces the same netlist in its own cache directory.
    for directory in (tech.cache_dir, attached_cache):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "reduced.spice").write_text("* identical cell\n")
    tech.cell_netlists = lambda cells, cancel=None, ideal_cell=False: {
        cell.name: tech.cache_dir / "reduced.spice" for cell in cells}
    own_cache = tech.cache_dir
    tech.cache_dir = attached_cache
    netlists = tech.cell_netlists(tech.cells_for(route, end), ideal_cell=True)
    seed_dir = attached_cache / "seed-probes"
    seed_dir.mkdir(parents=True)
    # The monotone coarse curve passes from N=3 on; any W-ary probe is cached.
    for n in range(1, max_stages + 1):
        deck = slew_deck(tech, route, wire, end, netlists, n, limit_ns,
                         mesh_pieces=2)
        key = seed_key(tech, deck, tech.transient_backend.args_for_deck(deck))
        transition_s = 10e-12 if n >= 3 else 30e-12
        (seed_dir / f"{key}.json").write_text(
            json.dumps({"values": cycle_values(deck, transition_s)}))
    before = {path.name: path.read_bytes() for path in seed_dir.iterdir()}
    tech.cache_dir = own_cache
    tech.cache_from = (attached_cache,)

    class Failing:
        calls = 0

        def run_probe(self, job, work_dir, **_kwargs):
            self.calls += 1
            raise AssertionError("the attached seed cache should have answered")

        def close(self):
            pass

    executor = Failing()
    seed = FastStageSeed(tech, tmp_path / "seed", executor=executor)
    found = seed(cell, wire, route, limit_ns, max_stages)
    assert found.start_n == 3
    assert executor.calls == 0 and seed.probes == []
    assert seed.cached > 0
    # The cached coarse probes still supply their per-N measured transitions.
    assert seed.tran_worst_s and set(seed.tran_worst_s) <= set(range(1, max_stages + 1))
    assert all(value > 0 for value in seed.tran_worst_s.values())
    assert {path.name: path.read_bytes() for path in seed_dir.iterdir()} == before
    assert not (tech.cache_dir / "seed-probes").exists()


def _fake_wary_sim(true_n, max_tran_s):
    from longhaul.coarse_search import SlewProbe

    def sim(tech, route, n, cancel=None, **extra):
        slew = max_tran_s * 0.5 if n >= true_n else max_tran_s * 2.0
        return SlewProbe(n, slew, None)

    return sim


@pytest.mark.parametrize("width", [1, 2, 3, 5])
@pytest.mark.parametrize("max_stages", [1, 2, 7, 16, 64])
def test_wary_search_finds_every_true_n_and_bounds_the_rounds(
        width, max_stages, monkeypatch):
    import math

    import longhaul.solve as solve_module
    from longhaul.solve import _wary_search

    max_tran_s, max_tran_ns = 0.045e-9, 0.045
    rounds: list[list[int]] = []
    real_dispatch = solve_module._dispatch
    tech: Any = None
    route: Any = None

    def counting_dispatch(tech, route, counts, *args, **kwargs):
        rounds.append(list(counts))
        return real_dispatch(tech, route, counts, *args, **kwargs)

    monkeypatch.setattr(solve_module, "_dispatch", counting_dispatch)
    for true_n in (*range(1, max_stages + 1), max_stages + 1):
        rounds.clear()
        done, failures = {}, {}
        status, chosen, error, logs = _wary_search(
            tech, route, max_tran_s, max_tran_ns, max_stages, width, None,
            _fake_wary_sim(true_n, max_tran_s), None, done, failures,
            lambda *_: None, None, None)
        if true_n <= max_stages:
            assert (status, chosen.n_stages) == ("met", true_n)
        else:
            assert status == "cannot_meet"
        assert error is None and logs == ()
        if width >= 2:
            assert len(rounds) <= math.ceil(math.log(max_stages, width)) + 1, (
                width, max_stages, true_n, rounds)


@pytest.mark.parametrize("width", [1, 2, 3, 5])
def test_wary_search_searches_below_infeasible_high_counts(width):
    import math

    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    tech: Any = None
    route: Any = None
    max_stages, true_n, feasible_max = 16, 3, 11
    max_tran_s, max_tran_ns = 0.045e-9, 0.045
    high_seen = threading.Event()

    def sim(tech, route, n, cancel=None, **extra):
        # With width >= 2 the geometric first round includes max_stages. Hold
        # the other probes until that high-count probe has been recorded, so
        # the closing bracket cannot cancel it before it completes.
        if width >= 2 and n <= feasible_max:
            assert high_seen.wait(5), "the high-count probe never completed"
        if n > feasible_max:
            return SlewProbe(n, math.inf, "delay exceeds the period")
        slew = max_tran_s * (0.5 if n >= true_n else 2.0)
        return SlewProbe(n, slew, None)

    def on_probe(n, _probe):
        if n > feasible_max:
            high_seen.set()

    done, failures = {}, {}
    status, chosen, _error, _logs = _wary_search(
        tech, route, max_tran_s, max_tran_ns, max_stages, width, None,
        sim, None, done, failures, lambda *_: None, on_probe, None)
    assert (status, chosen.n_stages) == ("met", true_n)
    if width >= 2:
        assert max(done) > feasible_max  # the high cap was seen as infeasible

    def impossible():
        def sim2(tech, route, n, cancel=None, **extra):
            if n > feasible_max:
                return SlewProbe(n, math.inf, "delay exceeds the period")
            return SlewProbe(n, max_tran_s * 2.0, None)
        return sim2

    status, chosen, _error, _logs = _wary_search(
        tech, route, max_tran_s, max_tran_ns, max_stages, width, None,
        impossible(), None, {}, {}, lambda *_: None, None, None)
    assert status == "cannot_meet"


def test_cannot_meet_verify_picks_the_best_counts_to_verify():
    from longhaul.coarse_search import SlewProbe, cannot_meet_verify

    # Feasible counts but none passing: verify the best and max_stages.
    feasible = {1: SlewProbe(1, 9e-10, None),
                8: SlewProbe(8, 6e-10, None),
                11: SlewProbe(11, 5.5e-10, None),
                16: SlewProbe(16, 7e-10, None)}
    assert cannot_meet_verify(feasible, 16) == ((11, 16), False)
    # All infeasible: verify max_stages and the smallest partial transition.
    all_infeasible = {
        1: SlewProbe(1, math.inf, "slow", partial_slew_s=9e-10),
        8: SlewProbe(8, math.inf, "delay", partial_slew_s=4e-10),
        16: SlewProbe(16, math.inf, "delay", partial_slew_s=6e-10),
    }
    assert cannot_meet_verify(all_infeasible, 16) == ((8, 16), True)
    # No partial transition at all: max_stages alone.
    no_partial = {4: SlewProbe(4, math.inf, "slow")}
    assert cannot_meet_verify(no_partial, 16) == ((16,), True)


@pytest.mark.parametrize("width", [1, 2, 3, 5])
def test_wary_search_finds_a_passing_middle_between_infeasible_ends(width):
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    max_stages, true_n, feas_low, feas_high = 24, 10, 4, 18
    max_tran_s, max_tran_ns = 0.045e-9, 0.045

    def sim(tech, route, n, cancel=None, **extra):
        if n < feas_low or n > feas_high:
            return SlewProbe(n, math.inf, "does not settle in the period")
        slew = max_tran_s * (0.5 if n >= true_n else 2.0)
        return SlewProbe(n, slew, None)

    status, chosen, _error, _logs = _wary_search(
        _ANY, _ANY, max_tran_s, max_tran_ns, max_stages, width, None,
        sim, None, {}, {}, lambda *_: None, None, None)
    assert (status, chosen.n_stages) == ("met", true_n)


@pytest.mark.parametrize("width", [1, 2, 3, 5])
def test_wary_search_finds_a_high_pass_above_infeasible_low_counts(width):
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    max_stages, true_n, infeasible_max = 24, 10, 5
    max_tran_s, max_tran_ns = 0.045e-9, 0.045

    def sim(tech, route, n, cancel=None, **extra):
        if n <= infeasible_max:
            return SlewProbe(n, math.inf, "slow edge")
        slew = max_tran_s * (0.5 if n >= true_n else 2.0)
        return SlewProbe(n, slew, None)

    status, chosen, _error, _logs = _wary_search(
        _ANY, _ANY, max_tran_s, max_tran_ns, max_stages, width, None,
        sim, None, {}, {}, lambda *_: None, None, None)
    assert (status, chosen.n_stages) == ("met", true_n)


@pytest.mark.parametrize("width", [1, 2, 3, 5])
@pytest.mark.parametrize("max_stages", [16, 64])
def test_wary_search_all_infeasible_is_bounded(width, max_stages):
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    done: dict[int, object] = {}

    def sim(tech, route, n, cancel=None, **extra):
        return SlewProbe(n, math.inf, "does not settle")

    status, chosen, _error, _logs = _wary_search(
        _ANY, _ANY, 0.045e-9, 0.045, max_stages, width, None,
        sim, None, done, {}, lambda *_: None, None, None)
    assert status == "cannot_meet" and chosen is None
    assert len(done) <= max(6, max_stages // 3)


def test_wary_bracket_classifies_infeasible_counts_around_feasible_ones():
    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_bracket

    limit = 0.045e-9
    # 1 infeasible below feasible 2..10 acts failing; 5 infeasible between
    # feasible counts is a monotone violation and also acts failing.
    done = {
        1: SlewProbe(1, math.inf, "slow"),
        2: SlewProbe(2, limit * 2.0, None),
        5: SlewProbe(5, math.inf, "hole"),
        10: SlewProbe(10, limit * 0.5, None),
        15: SlewProbe(15, math.inf, "too many"),
    }
    state = _wary_bracket(done, limit, 16)
    assert state.hi == 10
    assert state.lo == 5
    assert state.cap == 14
    assert state.violations == (5,)
    assert state.feasible == (2, 10)


def test_wary_search_warns_about_an_infeasible_count_between_settled_ones(
        caplog):
    import logging

    from longhaul.coarse_search import SlewProbe
    from longhaul.solve import _wary_search

    limit = 0.045e-9
    done = {
        2: SlewProbe(2, limit * 2.0, None),
        5: SlewProbe(5, math.inf, "hole"),
        10: SlewProbe(10, limit * 0.5, None),
    }

    def sim(tech, route, n, cancel=None, **extra):
        return SlewProbe(n, limit * 0.5 if n >= 10 else limit * 2.0, None)

    warns = []
    with caplog.at_level(logging.WARNING, logger="longhaul.solve"):
        _wary_search(_ANY, _ANY, limit, 0.045, 12, 1, None, sim, None,
                     done, {}, lambda *_: None, None, None,
                     on_warning=warns.append)
    assert any("N=5 did not settle between settled counts" in rec.getMessage()
               for rec in caplog.records)
    assert warns and "monotone assumption violated" in warns[0]

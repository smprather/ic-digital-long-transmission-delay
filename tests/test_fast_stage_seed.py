"""The coarse transient seed: what it measures, where it runs, what it keeps (#69)."""

import dataclasses

import pytest

from longhaul.config import LsfSettings
from longhaul.execution import LocalExecutor
from longhaul.fast_stage_seed import FastStageSeed, seed_key, slew_deck
from longhaul.lsf import LsfExecutor
from longhaul.model import default_route, end_spec
from longhaul.probe import ProbeLedger


def _route(tech, **changes):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    return dataclasses.replace(route, length_um=2000.0, decap_count=0,
                               decap_neighbors=False, **changes)


def test_slew_deck_keeps_only_the_crossings_the_seed_reads(tech):
    route = _route(tech, supply_pin_ohms=5.0)
    end = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, end), ideal_cell=True)
    deck = slew_deck(tech, route, tech.wire(route), end, netlists, 3, 0.5, pi_per_span=2)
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
    directory = tmp_path / "seed"
    seed = FastStageSeed(tech, directory, executor=Failing())
    assert seed(cell, tech.wire(route), route, 0.5, 12) is None
    assert "coarse deck failed" in (seed.fallback or "")
    assert list(directory.rglob("n.log"))  # kept for the report


def test_attached_caches_are_read_for_coarse_seeds_without_writing(
        pdk, tmp_path, monkeypatch):
    import json

    from helpers import cycle_values, fake_tech

    from longhaul.compute import ComputeBudget
    from longhaul.stage_seed import StageSeed
    from longhaul.transient import NgspiceTransientBackend

    tech = fake_tech(pdk, tmp_path / "cache")
    tech.transient_backend = NgspiceTransientBackend("ngspice-test")
    tech.compute = ComputeBudget(local=2)
    tech.client = lambda: tech.compute.default_client
    tech.revision = "rev-test"
    tech.cell_netlists = lambda cells, cancel=None, ideal_cell=False: {
        cell.name: pdk.cfg.netlists[0] for cell in cells}

    route = dataclasses.replace(_route(tech), length_um=3456.789)
    limit_ns, max_stages = 0.020, 12
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    wire = tech.wire(route)
    end = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, end), ideal_cell=True)
    attached_cache = tmp_path / "attached" / "cache"
    seed_dir = attached_cache / "seed-probes"
    seed_dir.mkdir(parents=True)
    pi_per_span = min(2, tech.cfg.pi_per_span)
    keys = []
    for n, transition_s in ((2, 30e-12), (3, 10e-12)):
        deck = slew_deck(tech, route, wire, end, netlists, n, limit_ns,
                         pi_per_span=pi_per_span)
        key = seed_key(tech, deck, tech.transient_backend.args_for_deck(deck))
        keys.append(key)
        (seed_dir / f"{key}.json").write_text(
            json.dumps({"values": cycle_values(deck, transition_s)}))
    before = {path.name: path.read_bytes() for path in seed_dir.iterdir()}
    tech.cache_from = (attached_cache,)
    monkeypatch.setattr("longhaul.fast_stage_seed.stage_seed",
                        lambda *a: StageSeed(3, None, None, "pinned"))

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
    assert found is not None and found.n == 3
    assert executor.calls == 0 and seed.probes == []
    assert seed.cached == 2
    assert {path.name: path.read_bytes() for path in seed_dir.iterdir()} == before
    own_seed_dir = tech.cache_dir / "seed-probes"
    assert all(not (own_seed_dir / f"{key}.json").exists() for key in keys)

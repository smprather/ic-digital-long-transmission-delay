"""The probe executor seam and the local executor."""

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from longhaul.compute import LOCAL, ComputeBudget
from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import Cancelled, MeasurementMissing, SimulationFailed
from longhaul.execution import (
    EdgeFailure,
    LocalExecutor,
    ProbeJob,
    study_executor,
)
from longhaul.ngspice import CancelToken
from longhaul.transient import SimulationOutput


def _settings(enabled=True) -> LsfSettings:
    return LsfSettings(enabled=enabled, queue="q", project=None,
                       max_jobs=1, memory_mb=1, timeout_s=1.0)


def _tech_with(settings):
    return SimpleNamespace(cfg=SimpleNamespace(execution_lsf=settings))


def _deck(edge: str, tstop_s: float = 1e-9) -> Deck:
    return Deck(text=f"{edge} {tstop_s}", edge=edge, n_stages=1, tstop_s=tstop_s,
                names=("delay",), derate=1.0)


def _job(make_deck=None, retries: int = 6) -> ProbeJob:
    return ProbeJob(key="k", make_deck=make_deck or (lambda edge, tstop: _deck(edge, tstop or 1e-9)),
                    retries=retries, backend_identity="backend", simulator_identity="ngspice")


def _backend(run_with_retry):
    return SimpleNamespace(run_with_retry=run_with_retry)


def test_local_executor_runs_the_cycle_deck():
    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 1)

    outcome = LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))

    assert set(outcome.edges) == {"cycle"}
    assert outcome.edges["cycle"].deck.edge == "cycle"
    assert outcome.edges["cycle"].output.values == {"delay": 1.0}
    assert outcome.farm is None


def test_local_executor_keeps_the_retried_deck():
    attempts: dict[str, list[float]] = {}

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        attempts.setdefault(deck.edge, []).append(deck.tstop_s)
        deck = make_deck(deck.tstop_s * 2)
        attempts[deck.edge].append(deck.tstop_s)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 2)

    outcome = LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))

    # Each edge runs at its own pace; only the order within one edge is fixed.
    assert attempts == {"cycle": [1e-9, 2e-9]}
    assert outcome.edges["cycle"].deck.tstop_s == 2e-9
    assert outcome.edges["cycle"].output.runs == 2


def test_local_executor_runs_only_the_named_decks():
    seen: list[str] = []
    retries_seen: list[int] = []

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        seen.append(deck.edge)
        retries_seen.append(retries)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 1)

    job = ProbeJob(key="k", make_deck=lambda edge, tstop: _deck(edge, tstop or 1e-9),
                   retries=0, decks=("cycle",))
    outcome = LocalExecutor(_backend(run_with_retry)).run_probe(job, Path("/tmp"))

    assert seen == ["cycle"]
    assert retries_seen == [0]
    assert set(outcome.edges) == {"cycle"}


def test_local_executor_names_the_failing_deck():
    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        raise SimulationFailed("cycle broke")

    with pytest.raises(EdgeFailure) as caught:
        LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))
    assert caught.value.edge == "cycle"
    assert "cycle broke" in str(caught.value)


def test_study_executor_is_off_without_settings(monkeypatch):
    monkeypatch.setattr("longhaul.execution._lsf_executor",
                        lambda *args: pytest.fail("built an executor"))
    assert study_executor(_tech_with(None)) is None


def test_study_executor_is_off_when_disabled(monkeypatch):
    monkeypatch.setattr("longhaul.execution._lsf_executor",
                        lambda *args: pytest.fail("built an executor"))
    assert study_executor(_tech_with(_settings(enabled=False))) is None


def test_study_executor_selects_lsf_when_enabled(monkeypatch):
    settings = _settings()
    fake = SimpleNamespace(close=lambda: None)
    made = []
    monkeypatch.setattr("longhaul.execution._lsf_executor",
                        lambda selected, tech: made.append(selected) or fake)
    tech = _tech_with(settings)
    assert study_executor(tech) is fake
    assert made == [settings]


def test_standalone_solve_never_selects_a_study_executor(pdk, tmp_path, monkeypatch):
    from helpers import fake_tech, route

    from longhaul.probe import ProbeResult
    from longhaul.solve import solve

    # Neither an imported selector nor a directly built LSF executor may appear.
    monkeypatch.setattr("longhaul.execution.study_executor",
                        lambda tech: pytest.fail("Solve selected a study executor"))
    monkeypatch.setattr("longhaul.lsf.LsfExecutor",
                        lambda *a, **k: pytest.fail("Solve built an LSF executor"))
    tech = fake_tech(pdk, tmp_path)

    def fake_simulate(tech_, route_, n, cancel=None, **extra):
        assert "executor" not in extra
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=route_.length_um / n,
            delay_rise_s=1e-10, delay_fall_s=1e-10, tran_rise_s=(1e-11,) * n,
            tran_fall_s=(1e-11,) * n, run_dir=tmp_path, seconds=0.1,
            ngspice_runs=1, cached=False)

    result = solve(tech, route(pdk), 1.0, simulate_fn=fake_simulate, batch=1)
    assert result.status == "met"


def test_local_executor_takes_one_slot_per_edge_deck():
    budget = ComputeBudget(local=4)
    client = budget.client("study", interactive=False)
    entered: list[str] = []
    held_seen: list[int] = []
    both_in = threading.Event()

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        entered.append(deck.edge)
        held_seen.append(client.held(LOCAL))
        if len(entered) == 2:
            both_in.set()
        both_in.wait(timeout=5)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 1)

    job = ProbeJob(key="k", make_deck=lambda edge, tstop: _deck(edge, tstop or 1e-9),
                   decks=("rise", "fall"))
    outcome = LocalExecutor(_backend(run_with_retry), client=client).run_probe(
        job, Path("/tmp"))

    assert set(outcome.edges) == {"rise", "fall"}
    assert sorted(held_seen) == [1, 2]
    assert client.held(LOCAL) == 0 and budget.in_use(LOCAL) == 0


def test_local_executor_passes_the_job_deck_timeout():
    seen = []

    def run_with_retry(make_deck, work_dir, cancel, retries=6, deck_timeout_min=None):
        seen.append(deck_timeout_min)
        deck = make_deck(None)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 1)

    job = ProbeJob(key="k", make_deck=lambda edge, tstop: _deck(edge, tstop or 1e-9),
                   decks=("rise",), deck_timeout_min=0.0)
    LocalExecutor(_backend(run_with_retry)).run_probe(job, Path("/tmp"))
    assert seen == [0.0]


def test_local_executor_retries_inside_one_slot():
    budget = ComputeBudget(local=4)
    client = budget.client("study", interactive=False)
    attempts: list[int] = []

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        for attempt in range(2):
            attempts.append(client.held(LOCAL))
            if attempt == 0:
                try:
                    raise MeasurementMissing("short")
                except MeasurementMissing:
                    continue
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 2)

    job = ProbeJob(key="k", make_deck=lambda edge, tstop: _deck(edge, tstop or 1e-9),
                   decks=("rise",))
    outcome = LocalExecutor(_backend(run_with_retry), client=client).run_probe(
        job, Path("/tmp"))

    assert attempts == [1, 1]
    assert outcome.edges["rise"].output.runs == 2
    assert client.held(LOCAL) == 0


def test_local_executor_releases_its_slot_when_the_deck_fails():
    budget = ComputeBudget(local=4)
    client = budget.client("study", interactive=False)

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        raise SimulationFailed("boom")

    with pytest.raises(EdgeFailure):
        LocalExecutor(_backend(run_with_retry), client=client).run_probe(
            _job(), Path("/tmp"))
    assert client.held(LOCAL) == 0 and budget.in_use(LOCAL) == 0


def test_local_executor_turns_a_cancel_into_cancelled():
    token = CancelToken()
    started = threading.Event()

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        started.set()
        cancel.cancel()
        raise Cancelled("cancelled")

    with pytest.raises(Cancelled):
        LocalExecutor(_backend(run_with_retry)).run_probe(
            _job(), Path("/tmp"), cancel=token)
    assert started.is_set()


def test_study_executor_passes_the_run_client(monkeypatch):
    from typing import cast

    from longhaul.tech import Tech

    captured = {}

    class FakeLsfExecutor:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("longhaul.lsf.LsfExecutor", FakeLsfExecutor)
    backend = SimpleNamespace(simulator_identity="sim", identity="id")
    client = object()
    tech = SimpleNamespace(
        cfg=SimpleNamespace(execution_lsf=_settings()),
        transient_backend=backend, client=lambda: client)
    study_executor(cast(Tech, tech))
    assert captured["client"] is client

    captured.clear()
    bare = SimpleNamespace(cfg=SimpleNamespace(execution_lsf=_settings()),
                           transient_backend=backend)
    study_executor(cast(Tech, bare))
    assert captured["client"] is None


def test_lsf_executor_uses_the_tech_farm_dir(monkeypatch, tmp_path):
    captured = {}

    class FakeLsfExecutor:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("longhaul.lsf.LsfExecutor", FakeLsfExecutor)
    backend = SimpleNamespace(simulator_identity="sim", identity="id")
    settings = _settings()
    # Farm jobs always stage under the tech's farm dir (the explicit run's),
    # never the ambient current run's farm dir.
    tech = SimpleNamespace(cfg=SimpleNamespace(execution_lsf=settings),
                           transient_backend=backend,
                           farm_dir=tmp_path / "tech-farm")
    study_executor(tech)
    assert captured["work_dir"] == tmp_path / "tech-farm"
    # A stand-in tech with no farm_dir at all keeps the ambient fallback.
    bare = SimpleNamespace(cfg=SimpleNamespace(execution_lsf=settings),
                           transient_backend=backend)
    study_executor(bare)
    assert captured["work_dir"] is None


def test_solve_stays_local_with_lsf_enabled(pdk, tmp_path, monkeypatch):
    from dataclasses import replace

    from helpers import fake_tech, route

    from longhaul.compute import FARM
    from longhaul.probe import ProbeResult
    from longhaul.solve import solve

    monkeypatch.setattr("longhaul.execution.study_executor",
                        lambda tech: pytest.fail("Solve selected a study executor"))
    monkeypatch.setattr("longhaul.lsf.LsfExecutor",
                        lambda *a, **k: pytest.fail("Solve built an LSF executor"))
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, execution_lsf=_settings(enabled=True))
    budget = ComputeBudget(farm=4, preparation=1)
    client = budget.client("solve", interactive=True)
    tech.compute = budget
    tech.compute_client = client
    tech.client = lambda: client

    def fake_simulate(tech_, route_, n, cancel=None, **extra):
        assert "executor" not in extra
        assert client.held(FARM) == 0
        return ProbeResult(
            key=f"k{n}", n_stages=n, stage_length_um=route_.length_um / n,
            delay_rise_s=1e-10, delay_fall_s=1e-10, tran_rise_s=(1e-11,) * n,
            tran_fall_s=(1e-11,) * n, run_dir=tmp_path, seconds=0.1,
            ngspice_runs=1, cached=False)

    result = solve(tech, route(pdk), 1.0, simulate_fn=fake_simulate, batch=1)
    assert result.status == "met"
    assert client.held(FARM) == 0

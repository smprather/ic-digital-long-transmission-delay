"""The probe executor seam and the local executor."""

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import (
    EdgeFailure,
    LocalExecutor,
    ProbeJob,
    study_executor,
)
from longhaul.ngspice import CancelToken
from longhaul.transient import SimulationOutput


def _settings(enabled=True) -> LsfSettings:
    return LsfSettings(enabled=enabled, queue="q", project=None, work_dir=Path("/tmp"),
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


def test_local_executor_runs_both_edges():
    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 1)

    outcome = LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))

    assert set(outcome.edges) == {"rise", "fall"}
    assert outcome.edges["rise"].deck.edge == "rise"
    assert outcome.edges["fall"].output.values == {"delay": 1.0}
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
    assert attempts == {"rise": [1e-9, 2e-9], "fall": [1e-9, 2e-9]}
    assert outcome.edges["rise"].deck.tstop_s == 2e-9
    assert outcome.edges["fall"].output.runs == 2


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


def test_local_executor_names_the_first_failing_edge():
    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        if deck.edge == "rise":
            raise SimulationFailed("rise broke")
        raise SimulationFailed("fall broke")

    with pytest.raises(EdgeFailure) as caught:
        LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))
    assert caught.value.edge == "rise"
    assert "rise broke" in str(caught.value)


def test_local_executor_reports_one_failing_edge():
    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        if deck.edge == "fall":
            raise SimulationFailed("fall broke")
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 1)

    with pytest.raises(EdgeFailure) as caught:
        LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))
    assert caught.value.edge == "fall"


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

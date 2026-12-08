"""The probe executor seam and the local executor."""

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import EdgeFailure, LocalExecutor, ProbeJob
from longhaul.ngspice import CancelToken
from longhaul.transient import SimulationOutput


def _deck(edge: str, tstop_s: float = 1e-9) -> Deck:
    return Deck(text=f"{edge} {tstop_s}", edge=edge, n_stages=1, tstop_s=tstop_s,
                names=("delay",), derate=1.0)


def _job(make_deck=None, retries: int = 6) -> ProbeJob:
    return ProbeJob(key="k", make_deck=make_deck or (lambda edge, tstop: _deck(edge, tstop or 1e-9)),
                    retries=retries, backend_identity="backend", ngspice_identity="ngspice")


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
    attempts = []

    def run_with_retry(make_deck, work_dir, cancel, retries=6):
        deck = make_deck(None)
        attempts.append(deck.tstop_s)
        deck = make_deck(deck.tstop_s * 2)
        attempts.append(deck.tstop_s)
        return deck, SimulationOutput({name: 1.0 for name in deck.names}, "log", 0.1, 2)

    outcome = LocalExecutor(_backend(run_with_retry)).run_probe(_job(), Path("/tmp"))

    assert attempts == [1e-9, 2e-9, 1e-9, 2e-9]
    assert outcome.edges["rise"].deck.tstop_s == 2e-9
    assert outcome.edges["fall"].output.runs == 2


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

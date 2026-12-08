"""The LSF farm worker: one request, run and answered on a worker host."""

import hashlib
import json
from pathlib import Path

from longhaul.deck import Deck
from longhaul.errors import MeasurementMissing, SimulationFailed
from longhaul.farm_worker import run_request
from longhaul.ngspice import RunOutput


def _attempt(edge: str, tstop_s: float) -> dict:
    deck = Deck(text=f"{edge} deck {tstop_s}", edge=edge, n_stages=1, tstop_s=tstop_s,
                names=("delay", "tr_1"), derate=1.0)
    return {"text": deck.text, "n_stages": deck.n_stages, "tstop_s": deck.tstop_s,
            "names": list(deck.names), "derate": deck.derate, "tran_step_ps": None,
            "sha256": hashlib.sha256(deck.text.encode()).hexdigest()}


def _request(path: Path) -> Path:
    doc = {"version": 1, "key": "k", "backend": "ngspice:test", "ngspice": "ngspice-test",
           "edges": [
               {"edge": "rise", "attempts": [_attempt("rise", 1e-9),
                                             _attempt("rise", 2e-9)]},
               {"edge": "fall", "attempts": [_attempt("fall", 1e-9)]}]}
    path.write_text(json.dumps(doc))
    return path


def retrying_run(deck, workdir, cancel):
    """The rise edge needs a longer stop time; the fall edge passes at once."""
    (workdir / f"{deck.edge}.sp").write_text(deck.text)
    (workdir / f"{deck.edge}.log").write_text(f"tstop {deck.tstop_s}")
    (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
    if deck.edge == "rise" and deck.tstop_s < 2e-9:
        raise MeasurementMissing("measurement missing")
    return RunOutput({name: 1.5 for name in deck.names}, "ok", 0.1, runs=1)


def test_a_missing_measurement_retries_with_a_longer_stop_time(tmp_path):
    request = _request(tmp_path / "request.json")
    response = tmp_path / "response.json"

    assert run_request(request, response, run_deck_fn=retrying_run,
                       identity_fn=lambda: "ngspice-test") == 0

    doc = json.loads(response.read_text())
    assert doc["key"] == "k" and doc["backend"] == "ngspice:test"
    assert doc["ngspice"] == "ngspice-test"
    assert doc["edges"]["rise"]["attempt"] == 1
    assert doc["edges"]["rise"]["tstop_s"] == 2e-9
    assert doc["edges"]["rise"]["values"] == {"delay": 1.5, "tr_1": 1.5}
    # The failed attempt ran a deck too.
    assert doc["edges"]["rise"]["runs"] == 2
    assert doc["edges"]["fall"]["attempt"] == 0
    assert doc["edges"]["fall"]["runs"] == 1
    # The response's digest is of the deck that actually ran.
    assert doc["edges"]["rise"]["deck_sha256"] == hashlib.sha256(
        b"rise deck 2e-09").hexdigest()
    # The successful decks and their artifacts came back with the response.
    result = tmp_path / "result"
    assert (result / "rise.sp").read_text() == "rise deck 2e-09"
    assert (result / "rise_wave_full.dat").exists()
    # The failed attempt's log is kept for debugging.
    assert (result / "rise.attempt0.log").read_text() == "tstop 1e-09"


def failing_run(deck, workdir, cancel):
    (workdir / f"{deck.edge}.log").write_text("boom")
    raise SimulationFailed("ngspice exploded")


def test_a_failed_edge_writes_no_response(tmp_path):
    request = _request(tmp_path / "request.json")
    response = tmp_path / "response.json"

    assert run_request(request, response, run_deck_fn=failing_run) == 1

    assert not response.exists()
    assert not list(tmp_path.glob(".*response*"))


def test_an_unreadable_request_fails_without_a_response(tmp_path):
    request = tmp_path / "request.json"
    request.write_text("{not json")
    response = tmp_path / "response.json"

    assert run_request(request, response, run_deck_fn=retrying_run) == 2
    assert not response.exists()


def test_an_unsupported_backend_is_refused(tmp_path):
    request = _request(tmp_path / "request.json")
    doc = json.loads(request.read_text())
    doc["backend"] = "spectre:1"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    assert run_request(request, response, run_deck_fn=retrying_run) == 2
    assert not response.exists()


def test_a_deck_that_does_not_match_its_digest_is_refused(tmp_path):
    request = _request(tmp_path / "request.json")
    doc = json.loads(request.read_text())
    doc["edges"][1]["attempts"][0]["text"] += "* tampered\n"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    assert run_request(request, response, run_deck_fn=retrying_run) == 1
    assert not response.exists()

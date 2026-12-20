"""The LSF farm worker: one request, run and answered on a worker host."""

import hashlib
import json
from pathlib import Path

from longhaul.deck import Deck
from longhaul.errors import MeasurementMissing, SimulationFailed
from longhaul.farm_worker import run_request
from longhaul.measure import (
    Crossing,
    Measure,
    Signal,
    measure_to_json,
    signal_to_json,
)
from longhaul.ngspice import RunOutput


def _attempt(edge: str, tstop_s: float, measures=(), waveform=(), optional=()) -> dict:
    deck = Deck(text=f"{edge} deck {tstop_s}", edge=edge, n_stages=1, tstop_s=tstop_s,
                names=("delay", "tr_1"), derate=1.0, optional=tuple(optional))
    return {"text": deck.text, "n_stages": deck.n_stages, "tstop_s": deck.tstop_s,
            "names": list(deck.names), "optional": list(deck.optional),
            "derate": deck.derate, "tran_step_ps": None,
            "measures": [measure_to_json(m) for m in measures],
            "waveform": [signal_to_json(s) for s in waveform],
            "sha256": hashlib.sha256(deck.text.encode()).hexdigest()}


def _request(path: Path) -> Path:
    doc = {"version": 3, "key": "k", "backend": "ngspice:test", "simulator": "ngspice-test",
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

    assert run_request(request, response,
                       backends={"ngspice": (retrying_run, lambda: "ngspice-test")}) == 0

    doc = json.loads(response.read_text())
    assert doc["key"] == "k" and doc["backend"] == "ngspice:test"
    assert doc["simulator"] == "ngspice-test"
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

    assert run_request(request, response,
                       backends={"ngspice": (failing_run, lambda: "ngspice-test")}) == 1

    assert not response.exists()
    assert not list(tmp_path.glob(".*response*"))


def test_a_failed_edge_keeps_its_deck_and_logs(tmp_path, capsys):
    scratches = set()

    def spectre_failure(deck, workdir, cancel):
        scratches.add(workdir)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text(f"{deck.edge} log")
        if deck.edge == "rise":
            (workdir / "rise.spectre.log").write_text("ERROR (SFE-23)")
        raise SimulationFailed(
            f"spectre exited with status 2; log {workdir / f'{deck.edge}.log'}")

    request = _request(tmp_path / "request.json")
    response = tmp_path / "response.json"

    assert run_request(request, response,
                       backends={"ngspice": (spectre_failure, lambda: "spectre-test")}) == 1

    assert not response.exists()
    result = tmp_path / "result"
    assert (result / "rise.failed.sp").read_text() == "rise deck 1e-09"
    assert (result / "rise.failed.log").read_text() == "rise log"
    assert (result / "rise.failed.spectre.log").read_text() == "ERROR (SFE-23)"
    assert (result / "fall.failed.sp").read_text() == "fall deck 1e-09"
    assert (result / "fall.failed.log").read_text() == "fall log"
    # A simulator that writes no log of its own leaves none to keep.
    assert not (result / "fall.failed.spectre.log").exists()
    # The scratch copies the error names are gone; stderr says where to look.
    assert scratches and not any(path.exists() for path in scratches)
    assert f"kept in {result}" in capsys.readouterr().err


def test_every_attempt_and_the_spectre_log_are_packratted(tmp_path):
    scratches = []

    def run(deck, workdir, cancel):
        scratches.append(workdir)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text(f"{deck.edge} log {deck.tstop_s}")
        (workdir / f"{deck.edge}.spectre.log").write_text(
            f"{deck.edge} spectre {deck.tstop_s}")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        if deck.edge == "rise" and deck.tstop_s < 2e-9:
            raise MeasurementMissing("short")
        return RunOutput({name: 1.5 for name in deck.names}, "ok", 0.1, runs=1)

    request = _request(tmp_path / "request.json")
    response = tmp_path / "response.json"
    assert run_request(request, response,
                       backends={"ngspice": (run, lambda: "ngspice-test")}) == 0

    result = tmp_path / "result"
    assert (result / "rise.attempt0.sp").read_text() == "rise deck 1e-09"
    assert (result / "rise.attempt0.log").read_text() == "rise log 1e-09"
    assert (result / "rise.attempt0.spectre.log").read_text() == "rise spectre 1e-09"
    assert (result / "rise.spectre.log").read_text() == "rise spectre 2e-09"
    # Scratch lives in the shared job directory, never in the system temp dir.
    assert scratches and all(s == tmp_path / "scratch" for s in scratches)
    assert not (tmp_path / "scratch").exists()


def test_exhausted_attempts_keep_the_last_attempt_as_failed(tmp_path):
    def run(deck, workdir, cancel):
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text(f"{deck.edge} log {deck.tstop_s}")
        (workdir / f"{deck.edge}.spectre.log").write_text(
            f"{deck.edge} spectre {deck.tstop_s}")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        if deck.edge == "rise":
            raise MeasurementMissing("always short")
        return RunOutput({name: 1.5 for name in deck.names}, "ok", 0.1, runs=1)

    request = _request(tmp_path / "request.json")
    response = tmp_path / "response.json"
    assert run_request(request, response,
                       backends={"ngspice": (run, lambda: "ngspice-test")}) == 1

    result = tmp_path / "result"
    assert not response.exists()
    assert (result / "rise.failed.sp").read_text() == "rise deck 2e-09"
    assert (result / "rise.failed.log").read_text() == "rise log 2e-09"
    assert (result / "rise.failed.spectre.log").read_text() == "rise spectre 2e-09"
    assert (result / "rise.attempt1.log").read_text() == "rise log 2e-09"


def test_a_failure_with_nothing_to_keep_adds_no_hint(tmp_path, capsys):
    def bare_failure(deck, workdir, cancel):
        raise SimulationFailed("ngspice is not installed")

    request = _request(tmp_path / "request.json")
    assert run_request(request, tmp_path / "response.json",
                       backends={"ngspice": (bare_failure, lambda: "ngspice-test")}) == 1

    assert not list((tmp_path / "result").iterdir())
    assert "kept in" not in capsys.readouterr().err


def test_an_unreadable_request_fails_without_a_response(tmp_path):
    request = tmp_path / "request.json"
    request.write_text("{not json")
    response = tmp_path / "response.json"

    assert run_request(request, response,
                       backends={"ngspice": (retrying_run, lambda: "ngspice-test")}) == 2
    assert not response.exists()


def test_an_unsupported_backend_is_refused(tmp_path):
    request = _request(tmp_path / "request.json")
    doc = json.loads(request.read_text())
    doc["backend"] = "spectre:1"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    assert run_request(request, response,
                       backends={"ngspice": (retrying_run, lambda: "ngspice-test")}) == 2
    assert not response.exists()


def test_a_spectre_request_runs_on_the_spectre_backend(tmp_path):
    measures = [Measure("delay", "trig_targ",
                        trig=Crossing(Signal("v", "in"), 0.5, "rise"),
                        targ=Crossing(Signal("v", "x"), 0.5, "rise"))]
    waveform = [Signal("v", "in"), Signal("v", "x")]
    seen = {}

    def fake_run(deck, workdir, cancel):
        seen[deck.edge] = deck
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput({name: 1.5 for name in deck.names}, "ok", 0.1, runs=1)

    request = tmp_path / "request.json"
    doc = {"version": 3, "key": "k", "backend": "spectre:fake", "simulator": "fake",
           "edges": [{"edge": "rise", "attempts": [_attempt("rise", 1e-9, measures, waveform)]},
                     {"edge": "fall", "attempts": [_attempt("fall", 1e-9, measures, waveform)]}]}
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    assert run_request(request, response,
                       backends={"spectre": (fake_run, lambda: "fake")}) == 0

    assert seen["rise"].measures == tuple(measures)
    assert seen["rise"].waveform == tuple(waveform)
    out = json.loads(response.read_text())
    assert out["backend"] == "spectre:fake" and out["simulator"] == "fake"


def test_an_unknown_backend_is_still_refused(tmp_path, capsys):
    request = _request(tmp_path / "request.json")
    doc = json.loads(request.read_text())
    doc["backend"] = "hspice:x"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    assert run_request(request, response) == 2

    err = capsys.readouterr().err
    assert "ngspice" in err and "spectre" in err
    assert not response.exists()


def test_a_deck_that_does_not_match_its_digest_is_refused(tmp_path):
    request = _request(tmp_path / "request.json")
    doc = json.loads(request.read_text())
    doc["edges"][1]["attempts"][0]["text"] += "* tampered\n"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    assert run_request(request, response,
                       backends={"ngspice": (retrying_run, lambda: "ngspice-test")}) == 1
    assert not response.exists()


def test_a_missing_optional_crossing_keeps_the_run(tmp_path):
    doc = {"version": 3, "key": "k", "backend": "ngspice:test",
           "simulator": "ngspice-test",
           "edges": [{"edge": "cycle",
                      "attempts": [_attempt("cycle", 1e-9, optional=("integ_shield",))]}]}
    request = tmp_path / "request.json"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"

    def run(deck, workdir, cancel):
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        if "integ_shield" not in deck.optional:
            raise MeasurementMissing("integ_shield missing")
        # The optional crossing never happened; simulate drops it.
        return RunOutput({"delay": 1.5}, "ok", 0.1, runs=1)

    assert run_request(request, response,
                       backends={"ngspice": (run, lambda: "ngspice-test")}) == 0

    out = json.loads(response.read_text())
    assert out["version"] == 3
    assert out["edges"]["cycle"]["attempt"] == 0
    assert out["edges"]["cycle"]["values"] == {"delay": 1.5}


def test_farm_worker_forwards_deck_timeout_and_refuses_bad_ones(tmp_path):
    doc = {"version": 3, "key": "k", "backend": "ngspice:test",
           "simulator": "ngspice-test", "deck_timeout_min": 0.0,
           "edges": [{"edge": "cycle", "attempts": [_attempt("cycle", 1e-9)]}]}
    request = tmp_path / "request.json"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"
    seen = []

    def run(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        seen.append(deck_timeout_min)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput({"delay": 1.5}, "ok", 0.1, runs=1)

    assert run_request(request, response,
                       backends={"ngspice": (run, lambda: "ngspice-test")}) == 0
    assert seen == [0.0]

    for bad_value in (-1, "10", True):
        bad = tmp_path / "bad_timeout.json"
        bad.write_text(json.dumps({**doc, "deck_timeout_min": bad_value}))
        assert run_request(bad, tmp_path / "bad_timeout_response.json",
                           backends={"ngspice": (run, lambda: "ngspice-test")}) == 2


def test_farm_worker_forwards_simulator_args_and_refuses_bad_ones(tmp_path):
    doc = {"version": 3, "key": "k", "backend": "spectre:test:args=[\"+aps\"]",
           "simulator": "spectre-test",
           "simulator_args": ["+aps", "+mt=2"],
           "edges": [{"edge": "cycle", "attempts": [_attempt("cycle", 1e-9)]}]}
    request = tmp_path / "request.json"
    request.write_text(json.dumps(doc))
    response = tmp_path / "response.json"
    seen = []

    def run(deck, workdir, cancel, simulator_args=()):
        seen.append(simulator_args)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput({"delay": 1.5}, "ok", 0.1, runs=1)

    assert run_request(request, response,
                       backends={"spectre": (run, lambda: "spectre-test")}) == 0
    assert seen == [("+aps", "+mt=2")]

    bad = tmp_path / "bad_request.json"
    bad.write_text(json.dumps({**doc, "simulator_args": "+aps"}))
    assert run_request(bad, tmp_path / "bad_response.json",
                       backends={"spectre": (run, lambda: "spectre-test")}) == 2

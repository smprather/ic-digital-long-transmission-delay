import math
import time
from dataclasses import replace

import pytest

from helpers import fake_cap, route
from longhaul import ngspice
from longhaul.deck import Deck, build_deck
from longhaul.errors import Cancelled, MeasurementMissing, SimulationFailed
from longhaul.model import wire_model
from longhaul.ngspice import (CancelToken, RunOutput, ngspice_identity, parse_measurements,
                              run_deck, run_with_retry)

OK = ("delay               =  3.37198e-10 targ=  4.4e-10 trig=  1.0e-10\n"
      "tr_1 = 2.1e-10 targ= 1 trig= 1\n")


def test_parse_ok():
    assert parse_measurements(OK, ["delay", "tr_1"]) == {"delay": 3.37198e-10, "tr_1": 2.1e-10}


def test_parse_is_case_insensitive_and_returns_only_requested():
    got = parse_measurements("DELAY = 1e-10\nTR_1 = 2e-10\nother = 5\n", ["delay", "tr_1"])
    assert got == {"delay": 1e-10, "tr_1": 2e-10}


def test_missing_meas_raises_even_on_clean_exit():
    text = OK + "Error: measure  tr_2  (TRIG) : out of interval\n"
    with pytest.raises(MeasurementMissing, match="tr_2"):
        parse_measurements(text, ["delay", "tr_1", "tr_2"])


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "garbage"])
def test_nonfinite_rejected(bad):
    with pytest.raises(MeasurementMissing, match="delay"):
        parse_measurements(f"delay = {bad}\n", ["delay"])


@pytest.mark.parametrize("bad", ["0", "-2e-11"])
def test_nonpositive_transition_rejected(bad):
    with pytest.raises(SimulationFailed, match="tr_1") as e:
        parse_measurements(f"delay = 1e-10\ntr_1 = {bad}\n", ["delay", "tr_1"])
    assert not isinstance(e.value, MeasurementMissing)


def _deck(tstop: float) -> Deck:
    return Deck("* x\n", "rise", 1, tstop, ("delay", "tr_1"), 1.0)


def _short_until(limit_s, calls):
    def fake_run(deck, workdir, cancel):
        calls.append(deck.tstop_s)
        if deck.tstop_s < limit_s - 1e-15:
            raise MeasurementMissing("short")
        return RunOutput({"delay": 1e-10}, "", 0.0)
    return fake_run


def test_retry_doubles_tstop(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ngspice, "run_deck", _short_until(4e-9, calls))
    deck, out = run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None)
    assert deck.tstop_s == pytest.approx(4e-9)
    assert out.runs == 3 and len(calls) == 3


def test_retry_budget_is_six_doublings(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ngspice, "run_deck", _short_until(64e-9, calls))
    deck, out = run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None)
    assert deck.tstop_s == pytest.approx(64e-9) and out.runs == 7
    calls.clear()
    monkeypatch.setattr(ngspice, "run_deck", _short_until(128e-9, calls))
    with pytest.raises(MeasurementMissing, match="short.*7 runs"):
        run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None)
    assert calls[-1] == pytest.approx(64e-9) and len(calls) == 7


def test_retry_gives_up_and_reraises(tmp_path, monkeypatch):
    def fake_run(deck, workdir, cancel):
        raise MeasurementMissing("always", [workdir / "rise.log"])

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    with pytest.raises(MeasurementMissing, match="always") as e:
        run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None, retries=2)
    assert e.value.log_paths == [tmp_path / "rise.log"]


def test_retry_does_not_retry_a_real_error(tmp_path, monkeypatch):
    calls = []

    def fake_run(deck, workdir, cancel):
        calls.append(1)
        raise SimulationFailed("ngspice exited with status 1")

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    with pytest.raises(SimulationFailed, match="status 1"):
        run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None)
    assert len(calls) == 1


def test_retry_does_not_retry_cancel(tmp_path, monkeypatch):
    calls = []

    def fake_run(deck, workdir, cancel):
        calls.append(1)
        raise Cancelled("cancelled")

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    with pytest.raises(Cancelled):
        run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, CancelToken())
    assert len(calls) == 1


def _fake_ngspice(tmp_path, monkeypatch, body: str) -> None:
    """Put an `ngspice` shell script first on the PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ngspice"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


def test_nonzero_exit_is_failure_even_when_values_parse(tmp_path, monkeypatch):
    _fake_ngspice(tmp_path, monkeypatch, "echo 'delay = 1e-10'\nexit 1\n")
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(SimulationFailed) as e:
        run_deck(_deck(1e-9), work, None)
    assert not isinstance(e.value, MeasurementMissing)
    assert work / "rise.log" in e.value.log_paths
    assert (work / "rise.sp").read_text() == "* x\n"


def test_missing_meas_on_clean_exit_is_retryable(tmp_path, monkeypatch):
    _fake_ngspice(tmp_path, monkeypatch, "echo 'delay = 1e-10'\n")
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(MeasurementMissing, match="tr_1") as e:
        run_deck(_deck(1e-9), work, None)
    assert e.value.log_paths == [work / "rise.log"]


def test_run_deck_parses_stdout_and_stderr(tmp_path, monkeypatch):
    _fake_ngspice(tmp_path, monkeypatch, "echo 'delay = 1e-10'\necho 'tr_1 = 2e-10' >&2\n")
    work = tmp_path / "w"
    work.mkdir()
    out = run_deck(_deck(1e-9), work, None)
    assert out.values == {"delay": 1e-10, "tr_1": 2e-10} and out.runs == 1
    assert "tr_1" in (work / "rise.log").read_text()


def test_cancel_kills_running_process(tmp_path, monkeypatch):
    _fake_ngspice(tmp_path, monkeypatch, "exec sleep 30\n")
    work = tmp_path / "w"
    work.mkdir()
    token = CancelToken()
    import threading
    threading.Timer(0.3, token.cancel).start()
    start = time.monotonic()
    with pytest.raises(Cancelled):
        run_deck(_deck(1e-9), work, token)
    assert token.cancelled
    assert time.monotonic() - start < 5


def test_cancelled_before_start(tmp_path):
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        run_deck(_deck(1e-9), tmp_path, token)


@pytest.mark.slow
def test_identity_has_version_and_hash():
    text = ngspice_identity()
    assert "ngspice-" in text and "sha256=" in text


@pytest.mark.slow
def test_retry_with_real_ngspice_and_tiny_first_tstop(pdk, tmp_path):
    r = replace(route(pdk), length_um=1000)
    wire = wire_model(*pdk.model_args, r, fake_cap)

    def make(tstop):
        return build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 1, "rise",
                          0.3e-9 if tstop is None else tstop)

    deck, out = run_with_retry(make, tmp_path, None)
    assert out.runs >= 2
    assert deck.tstop_s > 0.3e-9
    assert set(out.values) == {"delay", "tr_1"}
    assert all(math.isfinite(v) and v > 0 for v in out.values.values())

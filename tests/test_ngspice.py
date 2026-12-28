import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from longhaul import ngspice
from longhaul.deck import Deck
from longhaul.errors import Cancelled, MeasurementMissing, SimulationFailed
from longhaul.ngspice import (CancelToken, RunOutput, ngspice_identity, parse_measurements,
                              run_deck, run_with_retry)

OK = ("delay               =  3.37198e-10 targ=  4.4e-10 trig=  1.0e-10\n"
      "tr_1 = 2.1e-10 targ= 1 trig= 1\n")


def test_parse_ok():
    assert parse_measurements(OK, ["delay", "tr_1"]) == {"delay": 3.37198e-10, "tr_1": 2.1e-10}


def test_parse_is_case_insensitive_and_returns_only_requested():
    got = parse_measurements("DELAY = 1e-10\nTR_1 = 2e-10\nother = 5\n", ["delay", "tr_1"])
    assert got == {"delay": 1e-10, "tr_1": 2e-10}


def test_parse_measurements_skips_missing_optional():
    assert parse_measurements("a = 1.0\n", ["a", "b"], optional=("b",)) == {"a": 1.0}
    with pytest.raises(MeasurementMissing, match="b"):
        parse_measurements("a = 1.0\n", ["a", "b"])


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


def test_a_cancelled_tool_is_logged_as_cancelled(tmp_path, caplog):
    """The kill status is not a failure: the run log says why the tool stopped."""
    import threading

    token = CancelToken()
    threading.Timer(0.3, token.cancel).start()
    log = tmp_path / "tool.log"
    with caplog.at_level(1, logger="longhaul"), pytest.raises(Cancelled):
        ngspice.run_tool(["sleep", "30"], cancel=token, tool="ngspice", phase="tran",
                         log=log)
    said = [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("ngspice tran: ")]
    assert said and said[-1].startswith("ngspice tran: cancelled after ")
    assert "exit_code: -9 (cancelled)\n" in log.read_text()


def test_cancel_skips_already_reaped_processes(monkeypatch):
    # A reused PID must not take an unrelated process group with it.
    killed = []
    monkeypatch.setattr(ngspice.os, "killpg", lambda pid, sig: killed.append(pid))
    token = CancelToken()
    proc = subprocess.Popen(["true"])
    proc.wait()
    token.track(proc)
    token.cancel()
    assert token.cancelled and killed == []


def test_cancel_still_kills_a_live_process(monkeypatch):
    killed = []
    monkeypatch.setattr(ngspice.os, "killpg", lambda pid, sig: killed.append(pid))
    token = CancelToken()
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        token.track(proc)
        token.cancel()
        assert killed == [proc.pid]
    finally:
        # killpg is stubbed, so the sleep is still running: end it here rather
        # than wait out its 30 s.
        proc.kill()
        proc.wait()


def test_deadline_kills_child_after_the_wrapper_exits(tmp_path):
    start = time.monotonic()
    with pytest.raises(SimulationFailed, match="timed out"):
        ngspice.run_tool(["/bin/sh", "-c", "sleep 2 & exit 0"], cwd=tmp_path,
                         timeout_s=0.1, tool="test wrapper", phase="test")
    assert time.monotonic() - start < 1.0


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    except ProcessLookupError:
        # The process vanished between the existence check and the read; on this
        # kernel that surfaces as ProcessLookupError rather than FileNotFoundError.
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def test_cancel_kills_the_whole_process_group(tmp_path, monkeypatch):
    # A wrapper that does not exec: its child must die with it.
    _fake_ngspice(tmp_path, monkeypatch, "sleep 30 &\necho $! > child.pid\nwait\n")
    work = tmp_path / "w"
    work.mkdir()
    token = CancelToken()
    import threading
    threading.Timer(0.3, token.cancel).start()
    with pytest.raises(Cancelled):
        run_deck(_deck(1e-9), work, token)
    child = int((work / "child.pid").read_text())
    try:
        deadline = time.monotonic() + 3
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(child)
    finally:
        try:
            os.kill(child, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _install(prefix: Path, spinit: str | None) -> Path:
    """A relocatable ngspice install under `prefix`; returns its bin directory."""
    bin_dir = prefix / "bin"
    bin_dir.mkdir(parents=True)
    script = bin_dir / "ngspice"
    script.write_text("#!/bin/sh\necho ngspice-46\n")
    script.chmod(0o755)
    if spinit is not None:
        path = prefix / "share/ngspice/scripts/spinit"
        path.parent.mkdir(parents=True)
        path.write_text(spinit)
    return bin_dir


def test_identity_tracks_spinit_and_spiceinit(tmp_path, monkeypatch):
    bin_dir = _install(tmp_path / "inst", "set num_threads=8\n")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SPICE_LIB_DIR", raising=False)
    spinit = tmp_path / "inst/share/ngspice/scripts/spinit"
    a = ngspice_identity()
    assert f"spinit {spinit} sha256=" in a and ".spiceinit" not in a
    spinit.write_text("set num_threads=4\n")
    b = ngspice_identity()
    assert b != a
    (home / ".spiceinit").write_text("set ngbehavior=hs\n")
    c = ngspice_identity()
    assert c != b and f".spiceinit {home / '.spiceinit'} sha256=" in c
    (home / ".spiceinit").write_text("set ngbehavior=ps\n")
    assert ngspice_identity() != c


def test_identity_uses_spice_lib_dir_when_set(tmp_path, monkeypatch):
    bin_dir = _install(tmp_path / "inst", "* packaged\n")
    lib = tmp_path / "lib"
    (lib / "scripts").mkdir(parents=True)
    (lib / "scripts/spinit").write_text("* override\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SPICE_LIB_DIR", str(lib))
    assert f"spinit {lib / 'scripts/spinit'} sha256=" in ngspice_identity()


def test_cancelled_before_start(tmp_path):
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        run_deck(_deck(1e-9), tmp_path, token)


def test_a_deck_timeout_kills_and_reaps_the_group(tmp_path, monkeypatch):
    # A wrapper that does not exec: the deadline must take its child with it, and
    # both must be reaped rather than left behind.
    _fake_ngspice(tmp_path, monkeypatch, "sleep 30 &\necho $! > child.pid\nwait\n")
    work = tmp_path / "w"
    work.mkdir()
    start = time.monotonic()
    with pytest.raises(SimulationFailed, match=r"timed out after 0\.01 min \(spice\.deck_timeout_min; 0 = no limit\)") as e:
        run_deck(_deck(1e-9), work, None, deck_timeout_min=0.01)
    assert time.monotonic() - start < 5
    assert not isinstance(e.value, Cancelled)
    # The message names the tool, the phase and the log.
    assert "ngspice" in str(e.value) and "rise deck" in str(e.value)
    assert work / "rise.log" in e.value.log_paths
    child = int((work / "child.pid").read_text())
    try:
        deadline = time.monotonic() + 3
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(child), "the timed-out deck left a live child behind"
    finally:
        try:
            os.kill(child, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_a_cancel_kills_a_deck_before_its_timeout(tmp_path, monkeypatch):
    _fake_ngspice(tmp_path, monkeypatch, "exec sleep 30\n")
    work = tmp_path / "w"
    work.mkdir()
    token = CancelToken()
    import threading
    threading.Timer(0.3, token.cancel).start()
    with pytest.raises(Cancelled):
        run_deck(_deck(1e-9), work, token, deck_timeout_min=0.5)


@pytest.mark.slow
def test_a_cancel_kills_a_real_ngspice_process_within_two_seconds(tmp_path, monkeypatch):
    import threading

    procs = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(ngspice.subprocess, "Popen", recording_popen)
    # A real transient far too long to finish: 1 ns step over 5 s.
    text = ("* slow\nV1 in 0 SIN(0 1 1Meg)\nR1 in out 1k\nC1 out 0 1u\n"
            ".tran 1n 5\n.control\nrun\n.endc\n.end\n")
    deck = Deck(text, "rise", 1, 5.0, ("delay",), 1.0)
    work = tmp_path / "w"
    work.mkdir()
    token = CancelToken()
    result = {}

    def run():
        try:
            run_deck(deck, work, token, deck_timeout_min=0)
        except BaseException as exc:  # noqa: BLE001 - read back in the test thread
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not procs and time.monotonic() < deadline:
            time.sleep(0.01)
        assert procs, "ngspice never started"
        proc = procs[0]
        deadline = time.monotonic() + 2
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert proc.poll() is None, "the slow deck exited before cancel"
        start = time.monotonic()
        token.cancel()
        thread.join(2.0)
        elapsed = time.monotonic() - start
        assert not thread.is_alive(), "run_deck did not return after cancel"
        assert elapsed < 2.0
        assert isinstance(result.get("error"), Cancelled)
        deadline = time.monotonic() + 2
        while _alive(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _alive(proc.pid), "the ngspice process survived cancel"
    finally:
        token.cancel()
        if procs and procs[0].poll() is None:
            try:
                os.killpg(procs[0].pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            procs[0].wait()


def test_deck_timeout_zero_disables_the_limit(tmp_path, monkeypatch):
    # A run that would time out with a tiny limit succeeds with 0 (no timeout).
    _fake_ngspice(tmp_path, monkeypatch,
                  "sleep 0.25\necho 'delay = 1e-10'\necho 'tr_1 = 2e-10'\n")
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(SimulationFailed, match=r"spice\.deck_timeout_min"):
        run_deck(_deck(1e-9), work, None, deck_timeout_min=0.001)
    work2 = tmp_path / "w2"
    work2.mkdir()
    out = run_deck(_deck(1e-9), work2, None, deck_timeout_min=0)
    assert out.values["delay"] == pytest.approx(1e-10)


def test_run_with_retry_passes_the_deck_timeout(tmp_path, monkeypatch):
    seen = []

    def fake_run(deck, workdir, cancel, *, deck_timeout_min=10.0):
        seen.append(deck_timeout_min)
        return RunOutput({"delay": 1e-10}, "", 0.0)

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None,
                   deck_timeout_min=0.0)
    assert seen == [0.0]


def test_ngspice_backend_passes_the_configured_deck_timeout(tmp_path, monkeypatch):
    from longhaul.transient import NgspiceTransientBackend

    seen = []

    def fake_run(deck, workdir, cancel, *, simulator_args=(), deck_timeout_min=10.0):
        seen.append(deck_timeout_min)
        return RunOutput({"delay": 1e-10, "tr_1": 2e-10}, "", 0.0)

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    backend = NgspiceTransientBackend("ng-1", deck_timeout_min=0.0)
    backend.run_deck(_deck(1e-9), tmp_path, None)
    assert seen == [0.0]


@pytest.mark.slow
def test_identity_has_version_and_hash():
    text = ngspice_identity()
    assert "ngspice-" in text and "sha256=" in text


@pytest.mark.slow
def test_cancel_token_wait_times_out_when_not_cancelled():
    token = CancelToken()
    started = time.monotonic()
    assert token.wait(timeout=0.05) is False
    assert time.monotonic() - started >= 0.04
    assert token.wait(timeout=0) is False


def test_cancel_token_wait_wakes_on_direct_cancel():
    import threading

    token = CancelToken()
    threading.Timer(0.05, token.cancel).start()
    started = time.monotonic()
    assert token.wait(timeout=5) is True
    assert time.monotonic() - started < 2
    assert token.wait(timeout=0) is True


def test_cancel_token_wait_wakes_on_parent_cancel():
    import threading

    parent = CancelToken()
    child = CancelToken(parent)
    grandchild = CancelToken(child)
    threading.Timer(0.05, parent.cancel).start()
    assert child.wait(timeout=5) is True
    assert grandchild.wait(timeout=5) is True
    assert child.cancelled and grandchild.cancelled


def test_cancel_token_wait_sees_a_parent_cancelled_before_it_existed():
    parent = CancelToken()
    parent.cancel()
    child = CancelToken(parent)
    assert child.wait(timeout=5) is True


def test_run_tool_lowers_child_priority_and_tolerates_failures(monkeypatch):
    from longhaul.ngspice import run_tool

    class FakeProc:
        pid = 424242
        returncode = 0

        def communicate(self, timeout=None):
            return ("out\n", "")

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: FakeProc())
    calls = []
    monkeypatch.setattr(ngspice.os, "setpriority",
                        lambda which, pid, prio: calls.append((which, pid, prio)))
    out = run_tool(["tool"], timeout_s=5)
    assert out.stdout == "out\n"
    assert calls == [(os.PRIO_PGRP, 424242, 10)]

    calls.clear()

    def denying(which, pid, prio):
        calls.append((which, pid, prio))
        raise PermissionError("not permitted")

    monkeypatch.setattr(ngspice.os, "setpriority", denying)
    out = run_tool(["tool"], timeout_s=5)
    assert out.stdout == "out\n"
    assert calls == [(os.PRIO_PGRP, 424242, 10), (os.PRIO_PROCESS, 424242, 10)]


def test_run_tool_tolerates_a_proc_without_a_usable_pid(monkeypatch):
    from longhaul.ngspice import run_tool

    class PidlessProc:
        returncode = 0

        def communicate(self, timeout=None):
            return ("out\n", "")

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: PidlessProc())
    assert run_tool(["tool"], timeout_s=5).stdout == "out\n"

    class HugePidProc(PidlessProc):
        pid = 2**70

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: HugePidProc())
    assert run_tool(["tool"], timeout_s=5).stdout == "out\n"


# --- packratted tool logs ------------------------------------------------------


def test_run_tool_log_carries_a_header_and_a_verbose_line(tmp_path, caplog):
    from longhaul.ngspice import run_tool

    log = tmp_path / "tool.log"
    with caplog.at_level(5, logger="longhaul.tool"):
        out = run_tool(["/bin/sh", "-c", "echo hello; echo oops >&2"],
                       cwd=tmp_path, tool="fake", phase="diddling", log=log)

    assert out.code == 0
    text = log.read_text()
    assert "argv:" in text and "/bin/sh" in text
    assert f"cwd: {tmp_path}" in text
    assert "exit_code: 0" in text
    assert "elapsed_s:" in text
    assert "--- stdout ---\nhello\n" in text
    assert "oops" in text
    messages = [r.getMessage() for r in caplog.records if r.levelno == 5]
    assert any("fake" in m and "diddling" in m and "exit 0" in m for m in messages)


def test_run_tool_timeout_still_packrats_its_output(tmp_path):
    from longhaul.errors import SimulationFailed
    from longhaul.ngspice import run_tool

    log = tmp_path / "tool.log"
    with pytest.raises(SimulationFailed, match="timed out"):
        run_tool(["/bin/sh", "-c", "echo starting; sleep 30"], cwd=tmp_path,
                 timeout_s=0.3, tool="fake", phase="hanging", log=log)

    text = log.read_text()
    assert "argv:" in text and "--- stdout ---" in text and "starting" in text


def test_run_tool_cancelled_run_still_packrats_its_output(tmp_path):
    import threading

    from longhaul.errors import Cancelled
    from longhaul.ngspice import run_tool

    log = tmp_path / "tool.log"
    token = CancelToken()
    threading.Timer(0.3, token.cancel).start()
    with pytest.raises(Cancelled):
        run_tool(["/bin/sh", "-c", "echo starting; sleep 30"], cwd=tmp_path,
                 timeout_s=30, cancel=token, tool="fake", phase="hanging", log=log)

    text = log.read_text()
    assert "starting" in text and "elapsed_s:" in text


def test_retry_snapshots_each_attempt_before_overwriting(tmp_path, monkeypatch):
    def fake_run(deck, workdir, cancel):
        (workdir / f"{deck.edge}.sp").write_text(f"deck {deck.tstop_s}")
        (workdir / f"{deck.edge}.log").write_text(f"log {deck.tstop_s}")
        (workdir / f"{deck.edge}.spectre.log").write_text(f"spectre {deck.tstop_s}")
        if deck.tstop_s < 2e-9:
            raise MeasurementMissing("short")
        return RunOutput({"delay": 1e-10}, "", 0.0)

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    deck, _out = run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None)

    assert deck.tstop_s == pytest.approx(2e-9)
    assert (tmp_path / "rise.attempt0.sp").read_text() == "deck 1e-09"
    assert (tmp_path / "rise.attempt0.log").read_text() == "log 1e-09"
    assert (tmp_path / "rise.attempt0.spectre.log").read_text() == "spectre 1e-09"
    assert (tmp_path / "rise.log").read_text() == "log 2e-09"


def test_no_snapshot_when_no_retry_follows(tmp_path, monkeypatch):
    def fake_run(deck, workdir, cancel):
        (workdir / f"{deck.edge}.log").write_text("boom")
        raise MeasurementMissing("always", [workdir / f"{deck.edge}.log"])

    monkeypatch.setattr(ngspice, "run_deck", fake_run)
    with pytest.raises(MeasurementMissing):
        run_with_retry(lambda t: _deck(t or 1e-9), tmp_path, None, retries=0)
    assert not (tmp_path / "rise.attempt0.log").exists()


def test_ngspice_identity_for_args_folds_in_replacement_options():
    from longhaul.transient import NgspiceTransientBackend

    configured = NgspiceTransientBackend("ng-1", simulator_args=("-n",))
    coarse = NgspiceTransientBackend("ng-1", simulator_args=("-n", "-D", "x=1"))
    assert configured.identity_for_args(configured.simulator_args) == configured.identity
    assert configured.identity_for_args(coarse.simulator_args) == coarse.identity
    assert configured.identity_for_args(()) == NgspiceTransientBackend("ng-1").identity


def test_ngspice_backend_passes_simulator_args_and_keys_identity(tmp_path, monkeypatch):
    from longhaul.ngspice import ToolOutput
    from longhaul.transient import NgspiceTransientBackend

    plain = NgspiceTransientBackend("ng-1")
    tuned = NgspiceTransientBackend("ng-1", simulator_args=("-n", "-D", "foo=1"))
    assert plain.identity == "ngspice:ng-1"
    assert tuned.identity != plain.identity
    assert tuned.identity.startswith("ngspice:ng-1:")
    assert tuned.simulator_identity == "ng-1"

    seen = []

    def fake_run_tool(argv, **kwargs):
        seen.append(list(argv))
        return ToolOutput(0, "delay = 1.2e-10\ntr_1 = 2.0e-11\n", "", 0.01)

    monkeypatch.setattr(ngspice, "run_tool", fake_run_tool)
    tuned.run_deck(_deck(1e-9), tmp_path, None)
    assert seen == [["ngspice", "-b", "-n", "-D", "foo=1", "rise.sp"]]

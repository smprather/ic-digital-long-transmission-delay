"""LSF pilots: TCP protocol server, executor, fallback, status and emulator."""

from __future__ import annotations

import json
import logging
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import ProbeJob
from longhaul.farm_pilot import (
    PILOT_SECRET_ENV,
    CounterWatch,
    run_pilot,
)
from longhaul.farm_worker import PILOT_LIFETIME_CAP_S
from longhaul.lsf import LsfScheduler, job_spec, submit_argv
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.pilot import (
    MAX_REASON_LOOKUPS,
    PilotExecutor,
    PilotPool,
    _Connection,
    pilot_ended_reasons,
)


def _settings(*, max_jobs: int = 2, memory_mb: int = 128,
              timeout_s: float = 30.0, slots: int = 1,
              poll_interval_s: float = 0.02, grace_s: float = 1.0,
              pilot_idle_min: float = 10.0, env: tuple[str, ...] = (),
              pilot_host: str = "127.0.0.1", pilot_port: int = 0,
              pilot_pending_limit_min: float = 0.0) -> LsfSettings:
    return LsfSettings(enabled=True, queue="normal", project=None,
                       max_jobs=max_jobs, memory_mb=memory_mb,
                       timeout_s=timeout_s, slots=slots,
                       poll_interval_s=poll_interval_s, grace_s=grace_s,
                       pilot_idle_min=pilot_idle_min, env=env,
                       pilot_host=pilot_host, pilot_port=pilot_port,
                       pilot_pending_limit_min=pilot_pending_limit_min)


def _wait_until(predicate, timeout=10.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("timed out waiting for condition")


def _job(key="k1", *, text="* quick deck\n", names=("delay",),
         backend="ngspice:test", simulator="ngspice-test",
         decks=("cycle",), retries=0) -> ProbeJob:
    def make_deck(edge, tstop_s):
        return Deck(text=text, edge=edge, n_stages=1, tstop_s=tstop_s or 1e-9,
                    names=tuple(names), derate=1.0)
    return ProbeJob(key=key, make_deck=make_deck, backend_identity=backend,
                    simulator_identity=simulator, decks=decks, retries=retries)


def _fake_run(values: dict[str, float] | None = None, delay: float = 0.0,
              started=None, started_at=None, on_run=None):
    mapping: dict[str, float] = {"delay": 1.5} if values is None else values

    def run(deck, workdir, cancel):
        if started_at is not None:
            started_at.append(time.monotonic())
        if started is not None:
            started.set()
        if on_run is not None:
            on_run(deck, workdir, cancel)
        if delay:
            time.sleep(delay)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok\n")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput({name: mapping.get(name, 1.0) for name in deck.names},
                         "ok", 0.1, runs=1)
    return run


class RecordingScheduler:
    """A fake LsfScheduler: jobs stay pending until a pilot hello attaches."""

    def __init__(self, *, supports_ptl: bool = False):
        self.lock = threading.Lock()
        self.next_id = 1
        self.submitted = []
        self.cancelled = []
        self.cancelled_many = []
        self.status_calls = []
        self.statuses_calls = []
        self.supports_ptl = supports_ptl

    def submit(self, spec):
        with self.lock:
            job_id = str(self.next_id)
            self.next_id += 1
            self.submitted.append((job_id, spec))
            return job_id

    def status(self, job_id):
        with self.lock:
            self.status_calls.append(job_id)
            return "running", ""

    def statuses(self, job_ids):
        with self.lock:
            self.statuses_calls.append(list(job_ids))
            return {job_id: ("running", "") for job_id in job_ids}

    def cancel(self, job_id):
        with self.lock:
            self.cancelled.append(job_id)

    def cancel_many(self, job_ids):
        with self.lock:
            ids = list(job_ids)
            self.cancelled_many.append(ids)
            self.cancelled.extend(ids)

    def supports_pending_limit(self):
        return self.supports_ptl


class NoBatchScheduler(RecordingScheduler):
    """A scheduler that only provides the single-job cancel call."""

    cancel_many = None


class _EarlyScheduler(RecordingScheduler):
    """A scheduler that lets a pilot connect (and optionally end) inside submit()."""

    def __init__(self, *, job_ids=(), close_early=False, finish_request=False):
        super().__init__()
        self.job_ids = list(job_ids)
        self.close_early = close_early
        self.finish_request = finish_request
        self.connections = []
        self.pool: PilotPool

    def submit(self, spec):
        job_id = self.job_ids.pop(0) if self.job_ids else str(self.next_id)
        with self.lock:
            self.next_id += 1
            self.submitted.append((job_id, spec))
        conn = _Connection(self.pool, Mock(), ("127.0.0.1", 1))
        conn.job_id = job_id
        conn.pilot_id = f"early-{job_id}"
        conn.host = "exec01"
        conn.cpus = 1
        self.connections.append(conn)
        self.pool._register_connection(conn)
        if self.finish_request:
            self.pool._dispatch_pending()
            req = conn.active_request
            assert req is not None
            self.pool._on_result(conn, {"request_id": req.request_id}, {})
        if self.close_early:
            self.pool._connection_closed(conn, "ended before submit returned")
        return job_id


class DeadPort:
    """A bound-but-not-listening localhost port: connects fail at once."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

    def close(self):
        self.sock.close()


def _start_pilot(pool, pilot_id, *, backends=None, **kwargs):
    if backends is None:
        backends = {"ngspice": (_fake_run(), lambda: "ngspice-test")}
    thread = threading.Thread(
        target=run_pilot, args=(pool.directory,),
        kwargs={"backends": backends, "pilot_id": pilot_id, **kwargs},
        daemon=True)
    thread.start()
    return thread


def _executor(pool, settings, **kwargs):
    return PilotExecutor(settings, pool, simulator_id="ngspice-test",
                         backend_identity="ngspice:test", poll_s=0.005,
                         **kwargs)


def _stop_pilot_thread(pool, thread):
    try:
        pool.close()
    finally:
        thread.join(timeout=3.0)


def _register_requests(pool, count, prefix="req"):
    requests = []
    for index in range(count):
        request_id = f"{prefix}-{index}"
        directory = pool.requests_dir / request_id
        directory.mkdir(parents=True, exist_ok=True)
        request = {"version": 1, "key": request_id}
        request_path = directory / "request.json"
        request_path.write_text(json.dumps(request))
        requests.append(pool.register_request(
            request_id=request_id, key=request_id, directory=directory,
            request_path=request_path, response_path=directory / "response.json",
            request=request, files={}, collateral=(), queued_at=0.0))
    return requests


def test_tcp_pilot_runs_request_with_low_dispatch_latency_and_small_log(tmp_path):
    settings = _settings(max_jobs=1)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pilot_thread = None
    try:
        pool.start()
        _wait_until(lambda: len(sched.submitted) == 1)
        endpoint = json.loads((pool.directory / "endpoint.json").read_text())
        assert endpoint["host"] == "127.0.0.1"
        assert endpoint["port"] > 0 and endpoint["nonce"]
        secret = (pool.directory / "secret").read_bytes()
        assert len(secret) == 32
        assert (pool.directory / "secret").stat().st_mode & 0o777 == 0o600
        _id, spec = sched.submitted[0]
        assert spec.name.startswith("longhaul-pilot-")
        assert spec.queue == settings.queue
        assert spec.memory_mb == settings.memory_mb
        assert len(spec.command) == 1
        script = spec.command[0]
        assert "-m longhaul.farm_pilot" in script
        assert "--tcp" in script and "--nonce" in script
        assert f"--idle-min {settings.pilot_idle_min:g}" in script
        assert f"--pool-dir {pool.directory}" in script
        assert script.startswith("exec env -i ")
        subprocess.run(["/bin/sh", "-n", "-c", script], check=True)
        argv_text = " ".join(submit_argv(spec))
        assert "pilot.sh" not in argv_text
        assert "pilot-env.sh" not in argv_text
        assert pool._secret.hex() not in argv_text
        assert dict(spec.env)[PILOT_SECRET_ENV] == pool._secret.hex()
        assert spec.wall_minutes == max(1, int(PILOT_LIFETIME_CAP_S / 60))
        assert spec.env_names == settings.env
        assert spec.log_path.parent.parent == pool.jobs_dir

        started_at: list[float] = []
        pilot_thread = _start_pilot(
            pool, "pilot-a",
            backends={"ngspice": (
                _fake_run(started_at=started_at), lambda: "ngspice-test")})
        _wait_until(lambda: pool.stats().running == 1)
        assert pool.status_text() == "LSF pilots 1/1 running · 0 pending"
        latency = pool.ping(timeout_s=2.0)
        assert latency is not None and latency < 0.05

        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        submitted_at = time.monotonic()
        outcome = ex.run_probe(_job("land"), work)
        assert outcome.edges["cycle"].output.values == {"delay": 1.5}
        assert outcome.farm is not None
        assert outcome.farm.queue_wait_s < 0.5
        assert outcome.farm.runtime_s >= 0.0
        assert started_at and started_at[0] - submitted_at < 0.05
        assert (work / "cycle.log").read_text() == "ok\n"
        assert (work / "farm_request.json").is_file()
        assert (work / "farm_response.json").is_file()
        assert not (work / "cycle.sp").exists()
        assert not list(pool.queue_dir.glob("*.json"))
        assert not list(pool.requests_dir.iterdir())
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        else:
            pool.close()
    assert (pool.directory / "stop").is_file()
    assert not (pool.directory / "endpoint.json").exists()
    assert {job_id for job_id, _spec in sched.submitted} <= set(sched.cancelled)


def test_close_sends_stop_and_bkills_every_live_pilot(tmp_path):
    settings = _settings(max_jobs=2)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pool.start()
    try:
        _wait_until(lambda: len(sched.submitted) == 2)
        assert pool.status_text() == "LSF pilots 0/2 running · 2 pending"
        first_id, second_id = sched.submitted[0][0], sched.submitted[1][0]
        # One pilot connects; the other stays pending without any bjobs yet.
        pilot = _start_pilot(pool, "one-pilot")
        _wait_until(lambda: pool.stats().running == 1)
        assert pool.status_text() == "LSF pilots 1/2 running · 1 pending"
        assert sched.status_calls == [] and sched.statuses_calls == []
        pool.close()
        pilot.join(timeout=3.0)
        assert not pilot.is_alive()
        assert (pool.directory / "stop").is_file()
        assert set(sched.cancelled) == {first_id, second_id}
    finally:
        pool.close()


def test_tcp_cancel_queued_request_removes_queue_entry(tmp_path):
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        pool.start()
        ex = _executor(pool, settings)
        token = CancelToken()
        box = {}
        work = tmp_path / "work"
        work.mkdir()

        def run():
            try:
                ex.run_probe(_job("queued-cancel"), work, cancel=token)
            except BaseException as error:  # noqa: BLE001 - asserted below
                box["error"] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        _wait_until(lambda: len(list(pool.queue_dir.glob("*.json"))) == 1)
        token.cancel()
        thread.join(timeout=3.0)
        assert isinstance(box.get("error"), Cancelled)
        assert not list(pool.queue_dir.glob("*.json"))
        assert not list(pool.cancel_dir.iterdir())
        assert pool._requests == {}
    finally:
        pool.close()


def test_tcp_cancel_of_running_request_cancels_pilot_and_writes_provenance(tmp_path):
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    pilot_thread = None
    started = threading.Event()

    def blocking_run(deck, workdir, cancel):
        started.set()
        while not cancel.cancelled:
            time.sleep(0.01)
        raise Cancelled("cancelled")

    try:
        pool.start()
        pilot_thread = _start_pilot(
            pool, "cancel-pilot",
            backends={"ngspice": (blocking_run, lambda: "ngspice-test")})
        _wait_until(lambda: pool.stats().running == 1)
        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        token = CancelToken()
        box = {}

        def run():
            try:
                ex.run_probe(_job("cancel-running"), work, cancel=token)
            except BaseException as error:  # noqa: BLE001 - asserted below
                box["error"] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        assert started.wait(5.0)
        token.cancel()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert isinstance(box.get("error"), Cancelled)
        responses = list(pool.requests_dir.glob("*/response.json"))
        assert responses
        assert json.loads(responses[0].read_text()).get("cancelled") is True
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()


def test_tcp_pilot_death_requeues_once_then_fails(tmp_path, caplog):
    settings = _settings(max_jobs=1, timeout_s=30.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    pilot_threads = []
    try:
        pool.start()
        for index in range(2):
            started = threading.Event()
            pt = _start_pilot(
                pool, f"pilot-{index}",
                backends={"ngspice": (
                    _fake_run(delay=5.0, started=started), lambda: "ngspice-test")})
            pilot_threads.append(pt)
            _wait_until(lambda: pool.stats().running == 1)
            if index == 0:
                ex = _executor(pool, settings)
                work = tmp_path / "work"
                work.mkdir()
                box = {}

                def run(ex=ex, work=work, box=box):
                    try:
                        ex.run_probe(_job("pilot-death"), work)
                    except BaseException as error:  # noqa: BLE001
                        box["error"] = error

                ex_thread = threading.Thread(target=run, daemon=True)
                ex_thread.start()
            assert started.wait(5.0)
            # Kill the connected pilot's connection abruptly.
            with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
                conn = next(iter(pool._connections))
                conn.channel.close()
                if index == 0:
                    _wait_until(lambda: len(list(pool.queue_dir.glob("*.json"))) == 1,
                                timeout=5.0)
                else:
                    ex_thread.join(timeout=5.0)
                    assert not ex_thread.is_alive()
                pt.join(timeout=3.0)
    finally:
        pool.close()
    assert isinstance(box.get("error"), SimulationFailed)
    assert "stopped responding" in str(box["error"])
    messages = [record.getMessage() for record in caplog.records]
    assert any("requeued request" in message for message in messages)
    assert any("failed after one requeue" in message for message in messages)


def test_pilot_exits_after_pilot_idle_min_with_no_work(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=0.002)  # 0.12 s
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    pilot_thread = None
    try:
        pool.start()
        _wait_until(lambda: pool.stats().pending == 1)
        started = time.monotonic()
        pilot_thread = _start_pilot(pool, "idle-pilot")
        pilot_thread.join(timeout=2.0)
        elapsed = time.monotonic() - started
    finally:
        pool.close()
    assert not pilot_thread.is_alive()
    assert 0.08 <= elapsed < 2.0
    # The disconnected pilot is ended (not pending) and no longer running.
    assert pool.stats().pending == 0 or pool.stats().running == 0


def test_pilot_exits_when_the_session_heartbeat_counter_is_stale(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=10.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        (pool.directory / "session.heartbeat").write_text("5\n")
        now = [0.0]

        def fake_sleep(seconds):
            now[0] += 61.0

        elapsed_started = time.monotonic()
        assert run_pilot(
            pool.directory, pilot_id="dead-session",
            backends={"ngspice": (_fake_run(), lambda: "ngspice-test")},
            clock=lambda: now[0], sleep=fake_sleep,
            connect_timeout_s=0.05, connect_attempts=1) == 0
        elapsed = time.monotonic() - elapsed_started
    finally:
        pool.close()
    assert elapsed < 2.0
    assert now[0] >= 60.0


def test_pilot_exits_when_session_heartbeat_is_missing(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=10.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        # No endpoint (pool never started) and no session heartbeat: the
        # file-mode fallback sees a missing heartbeat at once.
        started = time.monotonic()
        assert run_pilot(
            pool.directory, pilot_id="missing-session",
            backends={"ngspice": (_fake_run(), lambda: "ngspice-test")},
            connect_timeout_s=0.05, connect_attempts=1) == 0
        elapsed = time.monotonic() - started
    finally:
        pool.close()
    assert elapsed < 1.0


def test_the_pilot_loop_stops_on_the_stop_file(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=10.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    (pool.directory / "session.heartbeat").write_text("1\n")
    try:
        result = []
        thread = threading.Thread(
            target=lambda: result.append(run_pilot(
                pool.directory, pilot_id="stop-pilot",
                backends={"ngspice": (_fake_run(), lambda: "ngspice-test")},
                connect_timeout_s=0.05, connect_attempts=1)),
            daemon=True)
        thread.start()
        _wait_until(lambda: (pool.directory / "claimed" / "stop-pilot").is_dir())
        (pool.directory / "stop").write_text("stop\n")
        thread.join(timeout=2.0)
        assert not thread.is_alive() and result == [0]
    finally:
        pool.close()


def test_counter_watch_uses_its_own_clock_not_file_times(tmp_path):
    path = tmp_path / "heartbeat"
    path.write_text("1\n")
    now = [10.0]
    watch = CounterWatch(path, timeout_s=60.0, clock=lambda: now[0])
    assert watch.poll() is False
    now[0] += 59.0
    assert watch.poll() is False
    now[0] += 1.0
    assert watch.poll() is True
    # A changed counter resets the timer even after a long quiet period.
    path.write_text("2\n")
    assert watch.poll() is False
    now[0] += 61.0
    assert watch.poll() is True


def test_farm_pilot_never_reads_st_mtime():
    from longhaul import farm_pilot

    source = Path(farm_pilot.__file__).read_text()
    assert "st_mtime" not in source
    assert "mtime" not in source


def test_fallback_when_port_unreachable_uses_file_queue_and_status_via_files(
        tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("LSB_JOBID", "1")
    settings = _settings(max_jobs=1)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    dead = DeadPort()
    pilot_thread = None
    try:
        pool.start()
        _wait_until(lambda: len(sched.submitted) == 1)
        endpoint = json.loads((pool.directory / "endpoint.json").read_text())
        endpoint["port"] = dead.port
        (pool.directory / "endpoint.json").write_text(json.dumps(endpoint))
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            pilot_thread = _start_pilot(
                pool, "file-pilot", connect_timeout_s=0.5, connect_attempts=1)
            _wait_until(lambda: pool.stats().via_files == 1, timeout=5.0)
            assert time.monotonic() - started < 5.0
            assert pool.status_text() == (
                "LSF pilots 1/1 running · 0 pending · 1 via files")
            ex = _executor(pool, settings)
            work = tmp_path / "work"
            work.mkdir()
            outcome = ex.run_probe(_job("via-files"), work)
            assert outcome.edges["cycle"].output.values == {"delay": 1.5}
            assert (work / "cycle.sp").is_file()
            assert (work / "cycle.log").read_text() == "ok\n"
            assert (work / "farm_request.json").is_file()
            assert (work / "farm_response.json").is_file()
            # File-mode heartbeat is an integer counter, not a touch time.
            heartbeat = pool.claimed_dir / "file-pilot" / "heartbeat"
            _wait_until(lambda: heartbeat.is_file())
            int(heartbeat.read_text().strip())
        messages = [record.getMessage() for record in caplog.records]
        assert any("fell back to the file queue" in message
                   and "file-pilot" in message and "TCP" in message
                   for message in messages)
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        else:
            pool.close()
        dead.close()
    # The fallback marker is removed when the pilot exits.
    assert not (pool.fallback_dir / "file-pilot.json").exists()


def test_claimed_file_fallback_request_requeued_once_on_unchanged_counter(
        tmp_path, monkeypatch):
    import longhaul.pilot as pilot_module

    monkeypatch.setattr(pilot_module, "PILOT_STALE_S", 0.05)
    settings = _settings(max_jobs=1, timeout_s=30.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        pool.start()
        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        box = {}

        def run():
            try:
                ex.run_probe(_job("dead-pilot"), work)
            except BaseException as error:  # noqa: BLE001 - asserted below
                box["error"] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        _wait_until(lambda: len(list(pool.queue_dir.glob("*.json"))) == 1)
        queued = next(pool.queue_dir.glob("*.json"))
        first_dir = pool.claimed_dir / "dead-1"
        first_dir.mkdir(parents=True)
        first_claimed = first_dir / queued.name
        os.replace(queued, first_claimed)
        (first_dir / "heartbeat").write_text("0\n")
        _wait_until(lambda: len(list(pool.queue_dir.glob("*.json"))) == 1)
        assert not first_claimed.exists()
        queued = next(pool.queue_dir.glob("*.json"))
        second_dir = pool.claimed_dir / "dead-2"
        second_dir.mkdir(parents=True)
        second_claimed = second_dir / queued.name
        os.replace(queued, second_claimed)
        (second_dir / "heartbeat").write_text("0\n")
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert isinstance(box.get("error"), SimulationFailed)
        assert "stopped responding" in str(box["error"])
    finally:
        pool.close()


def test_pilot_worker_response_failure_is_packratted(tmp_path):
    settings = _settings(max_jobs=1, timeout_s=30.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    pilot_thread = None
    try:
        pool.start()

        def failing_run(deck, workdir, cancel):
            (workdir / f"{deck.edge}.sp").write_text(deck.text)
            (workdir / f"{deck.edge}.log").write_text("boom\n")
            raise SimulationFailed("simulation exploded")

        pilot_thread = _start_pilot(
            pool, "failing-pilot",
            backends={"ngspice": (failing_run, lambda: "ngspice-test")})
        _wait_until(lambda: pool.stats().running == 1)
        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        with pytest.raises(SimulationFailed, match="simulation exploded"):
            ex.run_probe(_job("worker-fail"), work)
        assert (work / "cycle.failed.sp").is_file()
        assert (work / "cycle.failed.log").read_text() == "boom\n"
        assert (work / "farm_request.json").is_file()
        assert (work / "farm_response.json").is_file()
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()


def test_pending_limit_flag_is_passed_only_when_supported(tmp_path, caplog):
    settings = _settings(max_jobs=1, pilot_pending_limit_min=15.0)
    sched = RecordingScheduler(supports_ptl=True)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    try:
        pool.start()
        _wait_until(lambda: len(sched.submitted) == 1)
        _id, spec = sched.submitted[0]
        assert spec.pending_limit_min == 15.0
        argv = submit_argv(spec)
        assert argv[argv.index("-ptl") + 1] == "15"
    finally:
        pool.close()

    sched = RecordingScheduler(supports_ptl=False)
    settings = _settings(max_jobs=1, pilot_pending_limit_min=15.0)
    pool = PilotPool(settings, tmp_path / "farm2", scheduler=sched)
    try:
        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            pool.start()
            _wait_until(lambda: len(sched.submitted) == 1)
            _wait_until(lambda: any("does not support -ptl" in record.getMessage()
                                    for record in caplog.records))
        spec = sched.submitted[0][1]
        assert spec.pending_limit_min is None
        assert "-ptl" not in submit_argv(spec)
    finally:
        pool.close()


def test_bjobs_policy_checks_only_unconnected_pilots_on_fake_clock(tmp_path):
    settings = _settings(max_jobs=3, pilot_idle_min=10.0)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched,
                     clock=lambda: now[0], sleep=lambda seconds: None)
    now = [0.0]
    try:
        # A 10-minute fake-clock session with all pilots connected: zero calls.
        pool._started = True
        pool._initial_fill_done = True
        pool._burst_at = 0.0
        pool._started_at = 0.0
        for index in range(3):
            job_id = str(index + 1)
            conn = SimpleNamespace(ready=True, closed=False)
            pool._pilots[job_id] = pilot_module_pilot(
                f"longhaul-pilot-{job_id}", job_id, conn=conn, fallback=False)
        for _ in range(600):
            now[0] += 1.0
            pool._poll_unconnected_pilots()
        assert sched.statuses_calls == []
        assert sched.status_calls == []

        # Three unconnected pilots: at most 3 batched calls in 10 minutes.
        for record in pool._pilots.values():
            record.conn = None
        for _ in range(600):
            now[0] += 1.0
            pool._poll_unconnected_pilots()
        assert 1 <= len(sched.statuses_calls) <= 3
        assert all(len(call) <= 3 for call in sched.statuses_calls)
        assert sched.status_calls == []
    finally:
        pool.close()


def pilot_module_pilot(name, job_id, *, conn=None, fallback=False):
    from longhaul.pilot import _Pilot

    return _Pilot(name=name, job_id=job_id, conn=conn, fallback=fallback)


def test_pilot_environment_is_a_private_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("LONGHAUL_TEST_SECRET", "hunter2 with spaces")
    monkeypatch.setenv("UNRELATED_PILOT_SECRET", "nope")
    settings = _settings(max_jobs=1, env=("LONGHAUL_TEST_SECRET",))
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        command = pool._pilot_command()
        assert len(command) == 1
        script = command[0]
        assert script.startswith("exec env -i ")
        assert "hunter2" not in script
        assert 'LONGHAUL_TEST_SECRET="${LONGHAUL_TEST_SECRET:-}"' in script
        assert f'{PILOT_SECRET_ENV}="${{{PILOT_SECRET_ENV}:-}}"' in script
        assert "UNRELATED_PILOT_SECRET" not in script
        assert pool._secret.hex() not in script
        assert "pilot.sh" not in script and "pilot-env.sh" not in script
    finally:
        pool.close()


def test_pilot_command_is_one_bourne_expression_with_quoted_args_and_env(
        tmp_path, monkeypatch):
    """The scheduler shell sees one command, with argv and env intact."""
    import longhaul.pilot as pilot_module

    recorded = tmp_path / "recorded"
    fake = tmp_path / "fake-pilot"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {shlex.quote(str(recorded))}.args\n"
        f"env > {shlex.quote(str(recorded))}.env\n")
    fake.chmod(0o700)
    monkeypatch.setenv("LONGHAUL_TEST_SECRET", "hunter2 with 'quotes' and $dollar")
    monkeypatch.setenv("UNRELATED_PILOT_SECRET", "nope")
    monkeypatch.setattr(pilot_module.sys, "executable", str(fake))
    settings = _settings(max_jobs=1, env=("LONGHAUL_TEST_SECRET",))
    pool = PilotPool(settings, tmp_path / "farm with spaces",
                     scheduler=RecordingScheduler())
    pool._endpoint = {"host": "127.0.0.1", "port": 4567, "nonce": "n once"}
    secret = "s3cret with 'quotes' and $dollar"
    try:
        command = pool._pilot_command()
        assert len(command) == 1
        assert "/bin/sh" not in command[0]
        assert secret not in command[0]
        subprocess.run(
            ["/bin/sh", "-c", command[0]], check=True, cwd=tmp_path,
            env={**os.environ, PILOT_SECRET_ENV: secret})
    finally:
        pool.close()
    assert recorded.with_suffix(".args").read_text().splitlines() == [
        "-m", "longhaul.farm_pilot", "--tcp", "127.0.0.1:4567",
        "--nonce", "n once", "--idle-min", "10",
        "--pool-dir", str(tmp_path / "farm with spaces" / "pool")]
    child_env = dict(
        line.split("=", 1)
        for line in recorded.with_suffix(".env").read_text().splitlines()
        if "=" in line)
    assert child_env["LONGHAUL_TEST_SECRET"] == "hunter2 with 'quotes' and $dollar"
    assert child_env[PILOT_SECRET_ENV] == secret
    assert "UNRELATED_PILOT_SECRET" not in child_env


def test_pilot_idle_min_zero_keeps_the_one_job_path(tmp_path):
    from typing import cast

    from longhaul.execution import run_executor
    from longhaul.lsf import LsfExecutor
    from longhaul.tech import Tech

    backend = SimpleNamespace(simulator_identity="sim", identity="id")
    settings = _settings(max_jobs=1, pilot_idle_min=0.0)
    tech = SimpleNamespace(cfg=SimpleNamespace(execution_lsf=settings),
                           transient_backend=backend,
                           farm_dir=tmp_path / "farm")
    executor = run_executor(cast(Tech, tech))
    try:
        assert isinstance(executor, LsfExecutor)
        assert not (tmp_path / "farm" / "pool").exists()
    finally:
        executor.close()


def test_payload_round_trip_through_tcp_with_include_rewriting(tmp_path):
    """The deck references a run-root netlist; the pilot gets a moved copy."""
    run_root = tmp_path / "run"
    cache = run_root / "cache"
    cache.mkdir(parents=True)
    netlist = cache / "cell.sp"
    netlist.write_text(".subckt cell a b\nR1 a b 1\n.ends\n")
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    model = pdk / "models.lib"
    model.write_text(".model nch nmos\n")
    deck_text = f".lib {model} TT\n.include {netlist}\n.end\n"
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", run_root=run_root,
                     scheduler=RecordingScheduler())
    pilot_thread = None
    seen = {}

    def run(deck, workdir, cancel):
        seen["text"] = deck.text
        lines = deck.text.splitlines()
        include = next(Path(line.split()[1]) for line in lines
                       if line.startswith(".include "))
        seen["netlist"] = include.read_text()
        seen["model"] = next(Path(line.split()[1]) for line in lines
                             if line.startswith(".lib "))
        (workdir / f"{deck.edge}.log").write_text("ok\n")
        return RunOutput({name: 1.75 for name in deck.names}, "ok", 0.1, runs=1)

    try:
        pool.start()
        pilot_thread = _start_pilot(
            pool, "payload-pilot",
            backends={"ngspice": (run, lambda: "ngspice-test")})
        _wait_until(lambda: pool.stats().running == 1)
        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(
            _job("payload", text=deck_text), work)
        assert outcome.edges["cycle"].output.values == {"delay": 1.75}
        assert ".subckt cell a b" in seen["netlist"]
        assert str(seen["model"]) == str(model)
        assert str(run_root / "cache") not in seen["text"]
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()


def test_unreadable_collateral_is_reported_by_pilot_and_logged(tmp_path, caplog):
    run_root = tmp_path / "run"
    run_root.mkdir()
    missing = tmp_path / "pdk" / "missing.lib"
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", run_root=run_root,
                     scheduler=RecordingScheduler())
    pilot_thread = None
    try:
        pool.start()
        pilot_thread = _start_pilot(pool, "collateral-pilot")
        _wait_until(lambda: pool.stats().running == 1)
        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            outcome = ex.run_probe(
                _job("bad-collateral", text=f".lib {missing} TT\n.end\n"), work)
            assert outcome.edges["cycle"].output.values == {"delay": 1.5}
            _wait_until(lambda: str(missing) in pool.unreadable_collateral)
        assert pool.unreadable_collateral[str(missing)] == "collateral-pilot"
        messages = [record.getMessage() for record in caplog.records]
        assert any(str(missing) in message and "collateral" in message
                   for message in messages)
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()


def test_unauthenticated_peer_is_refused_with_a_warning(tmp_path, caplog):
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        pool.start()
        endpoint = json.loads((pool.directory / "endpoint.json").read_text())
        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            from longhaul.pilot_protocol import encode_frame

            frame = encode_frame(b"wrong-secret-" * 2, {
                "type": "auth", "nonce": endpoint["nonce"], "seq": 0,
                "data": {"response": "0" * 64}})
            with socket.create_connection(
                    (endpoint["host"], endpoint["port"]), timeout=2) as sock:
                sock.sendall(frame)
                _wait_until(lambda: any(
                    "refused unauthenticated peer" in record.getMessage()
                    for record in caplog.records), timeout=3.0)
        # A wrong secret is refused too.
        from longhaul.pilot_protocol import AuthenticationError, client_handshake

        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            import time as _time
            deadline = _time.monotonic() + 3.0
            error = None
            while _time.monotonic() < deadline:
                try:
                    sock = socket.create_connection(
                        (endpoint["host"], endpoint["port"]), timeout=2)
                except OSError:
                    _time.sleep(0.02)
                    continue
                try:
                    client_handshake(sock, b"x" * 32, endpoint["nonce"],
                                     timeout_s=2)
                except AuthenticationError as exc:
                    error = exc
                    break
                finally:
                    sock.close()
            assert error is not None
    finally:
        pool.close()


def test_status_text_and_logs_report_pool_changes(tmp_path, caplog):
    settings = _settings(max_jobs=1)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pilot_thread = None
    with caplog.at_level(logging.INFO, logger="longhaul.lsf"):
        try:
            pool.start()
            _wait_until(lambda: len(sched.submitted) == 1)
            pilot_thread = _start_pilot(pool, "log-pilot")
            _wait_until(lambda: pool.stats().running == 1)
            _wait_until(lambda: pool.status_text() == "LSF pilots 1/1 running · 0 pending")
        finally:
            if pilot_thread is not None:
                _stop_pilot_thread(pool, pilot_thread)
            pool.close()
    messages = [record.getMessage() for record in caplog.records
                if record.levelno == logging.INFO]
    assert any("LSF pilots 1/1 running" in message for message in messages)
    assert any("LSF pilots: submitted" in message for message in messages)


# --- elastic pilot pool -------------------------------------------------------


def _fake_clock_pool(tmp_path, settings, scheduler, now):
    return PilotPool(settings, tmp_path / "farm", scheduler=scheduler,
                     clock=lambda: now[0], sleep=lambda _seconds: None)


def _no_bjobs_due(pool, now=0.0):
    pool._initial_fill_done = True
    pool._burst_checked = True
    pool._last_bjobs_check = now


def test_elastic_pool_submits_only_demand_after_pilots_idle_out(tmp_path, caplog):
    now = [0.0]
    settings = _settings(max_jobs=8)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        pool._fill_if_needed()
        assert len(sched.submitted) == 8
        assert pool._initial_fill_done
        pool._pilots.clear()  # all eight idle out and end
        _register_requests(pool, 3)
        with caplog.at_level(logging.INFO, logger="longhaul.lsf"):
            pool._fill_if_needed()
        assert len(sched.submitted) == 11
        new_ids = [job_id for job_id, _spec in sched.submitted[8:]]
        assert len(new_ids) == 3
        messages = [record.getMessage() for record in caplog.records]
        assert "LSF pilots: submitted 3 for 3 queued simulations (3 alive)" in messages
    finally:
        pool.close()


def test_elastic_pool_submits_max_jobs_in_one_burst_for_a_large_wave(tmp_path, caplog):
    now = [0.0]
    settings = _settings(max_jobs=12)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    pool._initial_fill_done = True
    try:
        _register_requests(pool, 50, "wave")
        with caplog.at_level(logging.INFO, logger="longhaul.lsf"):
            pool._fill_if_needed()
        assert len(sched.submitted) == 12
        messages = [record.getMessage() for record in caplog.records]
        assert "LSF pilots: submitted 12 for 50 queued simulations (12 alive)" in messages
    finally:
        pool.close()


def test_elastic_pool_releases_newest_pending_after_grace_in_one_call(
        tmp_path, caplog):
    now = [0.0]
    settings = _settings(max_jobs=12)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    _no_bjobs_due(pool)
    try:
        for _ in range(10):
            assert pool._submit_pilot()
        _register_requests(pool, 2)
        pool._supervisor_tick()
        assert sched.cancelled_many == []
        assert sched.cancelled == []
        now[0] = 29.9
        pool._supervisor_tick()
        assert sched.cancelled_many == []
        now[0] = 30.0
        with caplog.at_level(logging.INFO, logger="longhaul.lsf"):
            pool._supervisor_tick()
        assert sched.cancelled_many == [["10", "9", "8", "7", "6", "5", "4", "3"]]
        assert set(pool._pilots) == {"1", "2"}
        assert pool._released_job_ids == {"3", "4", "5", "6", "7", "8", "9", "10"}
        assert sched.statuses_calls == [] and sched.status_calls == []
        messages = [record.getMessage() for record in caplog.records]
        assert "LSF pilots: released 8 pending pilots (demand 2, 0 connected)" in messages
        now[0] = 31.0
        pool._supervisor_tick()
        assert len(sched.cancelled_many) == 1
    finally:
        pool.close()


def test_elastic_pool_never_releases_connected_pilots(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=12)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    _no_bjobs_due(pool)
    try:
        for _ in range(12):
            assert pool._submit_pilot()
        conn = SimpleNamespace(ready=True, closed=False)
        pool._pilots["11"].conn = conn
        pool._pilots["12"].conn = conn
        _register_requests(pool, 4)
        now[0] = 30.0
        pool._supervisor_tick()
        assert sched.cancelled_many == [["10", "9", "8", "7", "6", "5", "4", "3"]]
        assert set(pool._pilots) == {"1", "2", "11", "12"}
        assert pool._pilots["11"].conn is conn and pool._pilots["12"].conn is conn
    finally:
        pool.close()


def test_initial_warm_fill_does_not_replace_pilot_exiting_mid_fill(tmp_path):
    """If an early warm-fill pilot idles out and exits before all max_jobs
    submissions complete, warm fill must stop at max_jobs total submitted."""
    class ExitingDuringFillScheduler(RecordingScheduler):
        def submit(self, spec):
            job_id = super().submit(spec)
            if len(self.submitted) == 2:
                # Simulate pilot 1 connecting and idling out before submit 3+.
                pool._pilots.pop("1", None)
            return job_id

    settings = _settings(max_jobs=4)
    sched = ExitingDuringFillScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    try:
        pool._fill_if_needed()
        assert len(sched.submitted) == 4
        assert pool._initial_fill_done
        pool._fill_if_needed()
        assert len(sched.submitted) == 4
    finally:
        pool.close()


def test_initial_warm_fill_waits_for_first_request_then_releases_after_grace(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=4)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        pool._fill_if_needed()
        assert len(sched.submitted) == 4
        pool._burst_checked = True
        pool._last_bjobs_check = 0.0
        now[0] = 100.0
        pool._supervisor_tick()
        assert sched.cancelled_many == []
        _register_requests(pool, 1, "first")
        pool.finish_request("first-0")
        assert pool._demand_locked() == 0
        now[0] = 129.9
        pool._supervisor_tick()
        assert sched.cancelled_many == []
        now[0] = 130.0
        pool._supervisor_tick()
        assert sched.cancelled_many == [["4", "3", "2", "1"]]
        assert pool._pilots == {}
        assert sched.statuses_calls == [] and sched.status_calls == []
    finally:
        pool.close()


def test_released_pilot_connecting_late_is_told_stop_and_gets_no_work(
        tmp_path, monkeypatch, caplog):
    now = [0.0]
    monkeypatch.setenv("LSB_JOBID", "42")
    settings = _settings(max_jobs=2)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    pilot_thread = None
    try:
        pool._start_server()
        assert pool._endpoint is not None
        pool._initial_fill_done = True
        pool._pilots["42"] = pilot_module_pilot("longhaul-pilot-late", "42")
        pool._first_request_seen = True
        pool._release_since = 0.0
        now[0] = 30.0
        pool._maybe_release_pending()
        assert sched.cancelled_many == [["42"]]
        assert pool._pilots == {}
        _register_requests(pool, 1, "queued")
        with caplog.at_level(logging.INFO, logger="longhaul.lsf"):
            pilot_thread = _start_pilot(pool, "late-pilot")
            pilot_thread.join(timeout=3.0)
        assert not pilot_thread.is_alive()
        assert not pool._connections
        assert "42" not in pool._pilots
        assert (pool.queue_dir / "queued-0.json").is_file()
        messages = [record.getMessage() for record in caplog.records]
        assert any("released pilot job 42 connected after release; sent stop" in message
                   for message in messages)
    finally:
        if pilot_thread is not None and pilot_thread.is_alive():
            pilot_thread.join(timeout=1.0)
        pool.close()


def test_file_fallback_requests_count_toward_demand(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=4)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    pool._initial_fill_done = True
    try:
        _register_requests(pool, 1, "file")
        assert pool._demand_locked() == 1
        claimed_dir = pool.claimed_dir / "file-pilot"
        claimed_dir.mkdir(parents=True)
        os.replace(pool.queue_dir / "file-0.json", claimed_dir / "file-0.json")
        assert pool._demand_locked() == 1
        pool._fill_if_needed()
        assert len(sched.submitted) == 1
        pool.cancel_request("file-0")
        assert pool._demand_locked() == 0
        external = pool.queue_dir / "external.json"
        external.write_text("{}")
        assert pool._demand_locked() == 1
        pool.cancel_request("external")
        assert pool._demand_locked() == 0
    finally:
        pool.close()


def test_release_falls_back_to_individual_cancel_without_cancel_many(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=2)
    sched = NoBatchScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    _no_bjobs_due(pool)
    try:
        assert pool._submit_pilot() and pool._submit_pilot()
        pool._first_request_seen = True
        pool._release_since = 0.0
        now[0] = 30.0
        pool._maybe_release_pending()
        assert sched.cancelled_many == []
        assert sched.cancelled == ["2", "1"]
        assert pool._pilots == {}
    finally:
        pool.close()


# --- submit-failure backoff (issue #84) --------------------------------------


class FailingSubmitScheduler(RecordingScheduler):
    """A scheduler whose bsub answer can be switched from rejected to accepted."""

    def __init__(self, reason: str = "User cannot use the queue. Job not submitted."):
        super().__init__()
        self.reason = reason
        self.fail = True
        self.attempts: list[str] = []

    def submit(self, spec):
        with self.lock:
            self.attempts.append(spec.name)
        if self.fail:
            raise SimulationFailed(
                f"bsub did not submit {spec.name}: {self.reason}")
        return super().submit(spec)


def test_early_connection_is_reconciled_with_its_submitted_job(tmp_path):
    settings = _settings(max_jobs=1)
    sched = _EarlyScheduler(job_ids=("1",))
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    sched.pool = pool
    try:
        pool._fill_if_needed()
        assert [job_id for job_id, _spec in sched.submitted] == ["1"]
        record = pool._pilots["1"]
        assert record.conn is sched.connections[0]
        assert record.status == "running"
        assert pool.stats().pending == 0
        assert pool.stats().running == 1
    finally:
        pool.close()


def test_early_out_of_order_connections_reconcile_by_job_id(tmp_path):
    settings = _settings(max_jobs=2)
    sched = _EarlyScheduler(job_ids=("2", "1"))
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    sched.pool = pool
    try:
        pool._fill_if_needed()
        assert set(pool._pilots) == {"1", "2"}
        assert pool._pilots["1"].conn is sched.connections[1]
        assert pool._pilots["2"].conn is sched.connections[0]
        assert pool.stats().pending == 0
        assert pool.stats().running == 2
    finally:
        pool.close()


def test_pilot_that_ends_before_submit_returns_is_not_pending(tmp_path):
    settings = _settings(max_jobs=1)
    sched = _EarlyScheduler(job_ids=("1",), close_early=True)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    sched.pool = pool
    try:
        pool._fill_if_needed()
        assert pool._pilots == {}
        assert pool._connections == set()
        assert pool.stats().pending == 0
        assert sched.cancelled == []
    finally:
        pool.close()


def test_repeated_early_pilot_exits_stop_warm_fill_and_allow_recovery(tmp_path):
    sched = _EarlyScheduler(close_early=True)
    pool = PilotPool(_settings(max_jobs=1), tmp_path / "farm", scheduler=sched)
    sched.pool = pool
    try:
        for _ in range(6):
            pool._fill_if_needed()
        assert len(sched.submitted) == 3
        waiting, = _register_requests(pool, 1)
        for _ in range(6):
            pool._fill_if_needed()
        assert len(sched.submitted) == 6
        assert waiting.done.is_set()
        assert "ended before submission returned" in (waiting.error or "")
        assert not waiting.queue_path.exists()
        sched.close_early = False
        _register_requests(pool, 1, "recovery")
        pool._fill_if_needed()
        assert pool.stats().running == 1
    finally:
        pool.close()


def test_early_pilot_exit_does_not_fail_requests_with_a_live_peer(tmp_path):
    sched = _EarlyScheduler()
    pool = PilotPool(_settings(max_jobs=2), tmp_path / "farm", scheduler=sched)
    sched.pool = pool
    try:
        assert pool._submit_pilot()
        waiting = _register_requests(pool, 2)
        sched.close_early = True
        for _ in range(4):
            pool._fill_if_needed()
        assert pool.stats().running == 1
        assert not pool._submit_blocked
        assert not any(req.done.is_set() for req in waiting)
    finally:
        pool.close()


def test_pilots_returning_results_before_submit_returns_are_successful(tmp_path):
    sched = _EarlyScheduler(close_early=True, finish_request=True)
    pool = PilotPool(_settings(max_jobs=1), tmp_path / "farm", scheduler=sched)
    sched.pool = pool
    try:
        requests = _register_requests(pool, 4)
        for req in requests:
            pool._fill_if_needed()
            assert req.done.is_set() and req.result is not None
        assert not pool._submit_blocked
    finally:
        pool.close()


def test_submit_warnings_deduplicate_on_the_scheduler_reason(tmp_path, caplog):
    now = [0.0]
    settings = _settings(max_jobs=1)
    sched = FailingSubmitScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        with caplog.at_level(logging.DEBUG, logger="longhaul.lsf"):
            for _ in range(3):
                assert pool._submit_pilot() is False
        warnings = [record.getMessage() for record in caplog.records
                    if record.levelno == logging.WARNING
                    and "could not submit LSF pilot" in record.getMessage()]
        repeats = [record.getMessage() for record in caplog.records
                   if record.levelno == logging.DEBUG
                   and "could not submit LSF pilot" in record.getMessage()
                   and " again:" in record.getMessage()]
        assert len(warnings) == 1
        assert "User cannot use the queue. Job not submitted." in warnings[0]
        assert len(repeats) == 2
    finally:
        pool.close()


def test_three_submit_failures_fail_every_waiting_request(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=2)
    sched = FailingSubmitScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        requests = _register_requests(pool, 2, "waiting")
        for _ in range(3):
            pool._fill_if_needed()
        assert len(sched.attempts) == 3
        assert pool._submit_blocked
        assert list(pool._pending) == []
        assert not list(pool.queue_dir.glob("*.json"))
        for req in requests:
            assert req.done.is_set()
            assert "LSF rejected the pilot job 3 times:" in (req.error or "")
            assert "User cannot use the queue. Job not submitted." in (req.error or "")
            assert "[execution.lsf] queue/project/resources (longhaul doctor)" in (
                req.error or "")
    finally:
        pool.close()


def test_a_failed_pool_stays_idle_until_new_demand_retries_one_submission(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=1)
    sched = FailingSubmitScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        for _ in range(3):
            assert pool._submit_pilot() is False
        assert pool._submit_blocked
        for _ in range(5):
            now[0] += 5.0
            pool._fill_if_needed()
        assert len(sched.attempts) == 3

        sched.fail = False
        _register_requests(pool, 1, "recovery")
        assert not pool._submit_blocked
        assert pool._submit_failures == 0
        pool._fill_if_needed()
        assert len(sched.attempts) == 4
        assert len(pool._pilots) == 1

        # A success reset the counter: two later failures do not trip the limit.
        pool._pilots.clear()
        sched.fail = True
        assert pool._submit_pilot() is False
        assert pool._submit_pilot() is False
        assert pool._submit_failures == 2
        assert not pool._submit_blocked
    finally:
        pool.close()


# --- inline pilot bootstrap and fail-fast status (issue #85) -----------------


class Exit127Scheduler(RecordingScheduler):
    """A scheduler whose submitted pilots all exit 127 before connecting."""

    def status_details(self, job_ids):
        with self.lock:
            self.statuses_calls.append(list(job_ids))
            names = {job_id: spec.name for job_id, spec in self.submitted}
        return {job_id: ("failed", names.get(job_id, ""), 127)
                for job_id in job_ids}


def test_farm_pilot_connects_from_argv_and_env_without_the_pool_dir(
        tmp_path, monkeypatch):
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    missing_pool = tmp_path / "not-shared" / "pool"
    pilot_thread = None
    try:
        pool.start()
        endpoint = pool._endpoint
        assert endpoint is not None
        monkeypatch.setenv(PILOT_SECRET_ENV, pool._secret.hex())
        pilot_thread = threading.Thread(
            target=run_pilot, kwargs={
                "pool_dir": missing_pool,
                "tcp": f"{endpoint['host']}:{endpoint['port']}",
                "nonce": endpoint["nonce"],
                "idle_min": 10.0,
                "pilot_id": "argv-env-pilot",
                "backends": {"ngspice": (_fake_run(), lambda: "ngspice-test")},
            }, daemon=True)
        pilot_thread.start()
        _wait_until(lambda: pool.stats().running == 1)
        assert not missing_pool.exists()

        ex = _executor(pool, settings)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(_job("argv-env"), work)
        assert outcome.edges["cycle"].output.values == {"delay": 1.5}
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        else:
            pool.close()


def test_farm_pilot_main_parses_inline_submission_options(monkeypatch):
    from longhaul import farm_pilot

    seen = {}

    def fake_run_pilot(pool_dir=None, **kwargs):
        seen["pool_dir"] = pool_dir
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(farm_pilot, "run_pilot", fake_run_pilot)
    assert farm_pilot.main([
        "--tcp", "127.0.0.1:1234", "--nonce", "N1", "--idle-min", "2.5"]) == 0
    assert seen["pool_dir"] is None
    assert seen["tcp"] == "127.0.0.1:1234"
    assert seen["nonce"] == "N1"
    assert seen["idle_min"] == 2.5
    assert farm_pilot.main(["--tcp", "127.0.0.1:1234"]) == 2


def test_exit_127_pilots_fail_waiting_requests_after_the_burst_poll(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=1)
    sched = Exit127Scheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        request = _register_requests(pool, 1, "exit127")[0]
        pool._fill_if_needed()
        assert len(sched.submitted) == 1
        job_id, spec = sched.submitted[0]
        now[0] = 29.9
        pool._poll_unconnected_pilots()
        assert not request.done.is_set()
        assert sched.statuses_calls == []

        now[0] = 30.0
        pool._poll_unconnected_pilots()
        assert request.done.is_set()
        message = request.error or ""
        assert f"LSF pilot {job_id} exited 127 before connecting" in message
        assert "exit 127 usually means the command was not found on the " \
               "execution host" in message
        assert f"scheduler log {pool.jobs_dir / spec.name / 'scheduler.log'}" in message
        assert pool._pilots == {}
    finally:
        pool.close()


def test_each_burst_gets_its_own_30s_first_bjobs_check(tmp_path):
    now = [0.0]
    settings = _settings(max_jobs=2)
    sched = RecordingScheduler()
    pool = _fake_clock_pool(tmp_path, settings, sched, now)
    try:
        pool._fill_if_needed()
        assert len(sched.submitted) == 2
        now[0] = 30.0
        pool._poll_unconnected_pilots()
        assert len(sched.statuses_calls) == 1

        pool._pilots.clear()
        _register_requests(pool, 1, "later")
        now[0] = 100.0
        pool._fill_if_needed()
        assert len(sched.submitted) == 3
        now[0] = 129.9
        pool._poll_unconnected_pilots()
        assert len(sched.statuses_calls) == 1
        now[0] = 130.0
        pool._poll_unconnected_pilots()
        assert len(sched.statuses_calls) == 2
    finally:
        pool.close()


# --- lsf-emulator integration -------------------------------------------------


def _emulated_env(tmp_path, monkeypatch, *, hidden=(), queue_users=None,
                  host_slots=4, host_ncpus=4):
    import shutil

    bindir = Path(sys.executable).parent
    if not (bindir / "bsub").exists():
        found = shutil.which("bsub")
        if found is None:
            pytest.skip("lsf-emulator binaries not installed (dev dependency)")
        bindir = Path(found).parent
    root = tmp_path / "lsfem-root"
    conf = root / "conf"
    conf.mkdir(parents=True)
    hidden_text = "()" if not hidden else "(" + " ".join(
        str(Path(path).resolve()) for path in hidden) + ")"
    (conf / "lsb.hosts").write_text(
        "Begin Host\n"
        "HOST_NAME MXJ EMULATED TYPE NCPUS MAXMEM RESOURCES HIDDEN_PATHS\n"
        f"exec01 {host_slots} Y X86_64 {host_ncpus} 8192 () {hidden_text}\n"
        "End Host\n")
    users = f"USERS = {queue_users}\n" if queue_users is not None else ""
    (conf / "lsb.queues").write_text(
        "Begin Queue\nQUEUE_NAME = normal\nHOSTS = exec01\n"
        f"{users}End Queue\n")
    monkeypatch.setenv("LSF_EMULATOR_ROOT", str(root))
    monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])
    return bindir


def _emulator_ready(bindir):
    """Start/check the emulator daemon, skipping when namespaces are unavailable."""
    try:
        out = subprocess.run(
            [str(bindir / "bqueues")], capture_output=True, text=True,
            timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"emulator daemon unavailable: {error}")
    if out.returncode != 0:
        pytest.skip(f"emulator daemon unavailable: {out.stderr.strip()}")


def _stop_emulator(bindir):
    try:
        subprocess.run([str(bindir / "lsf-emulator"), "daemon", "stop"],
                       capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _no_active_jobs(bindir):
    out = subprocess.run(
        [str(bindir / "bjobs"), "-a", "-o", "JOBID STAT JOB_NAME"],
        capture_output=True, text=True, timeout=30, check=False)
    if out.returncode != 0:
        return True
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].upper() in ("PEND", "RUN"):
            return False
    return True


def _quick_deck() -> str:
    return (
        "* quick emulator pilot request\n"
        "V1 in 0 PULSE(0 1 0 1n 1n 1n 2n)\n"
        "R1 in out 1k\n"
        "C1 out 0 1f\n"
        ".tran 0.1n 5n\n"
        ".meas tran delay trig v(in) val=0.5 rise=1 "
        "targ v(out) val=0.5 rise=1\n"
        ".end\n")


@pytest.mark.slow
def test_pilots_run_a_request_through_the_real_emulator(tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch)
    sched = LsfScheduler()
    settings = _settings(max_jobs=1, timeout_s=30.0, poll_interval_s=0.1,
                         pilot_idle_min=0.05)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    try:
        try:
            pool.start()
            # A pilot can connect before bsub returns: it counts as running
            # before the pool has its job record.
            _wait_until(lambda: pool.stats().running >= 1 and pool._pilots,
                        timeout=20.0)
        except Exception as error:  # noqa: BLE001 - skip when daemon unavailable
            pytest.skip(f"emulator daemon unavailable: {error}")
        pilot_name = next(iter(pool._pilots.values())).name
        job = _job("emulator-solve", text=_quick_deck(), names=("delay",),
                   backend="ngspice", simulator="")
        ex = PilotExecutor(settings, pool, simulator_id="", backend_identity="ngspice",
                           poll_s=0.01)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(job, work)
        assert set(outcome.edges) == {"cycle"}
        assert outcome.edges["cycle"].output.values["delay"] > 0
        assert outcome.farm is not None
        assert outcome.farm.queue_wait_s < 0.5
        assert (work / "cycle.log").is_file()
    finally:
        pool.close()
    assert (pool.directory / "stop").is_file()
    try:
        _wait_until(lambda: _no_active_jobs(bindir), timeout=15.0)
        assert (pool.jobs_dir / pilot_name / "scheduler.log").is_file()
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_pilots_fall_back_to_files_through_the_real_emulator(tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch)
    blocker = DeadPort()
    sched = LsfScheduler()
    settings = _settings(max_jobs=1, timeout_s=30.0, poll_interval_s=0.1,
                         pilot_idle_min=0.05, pilot_host="127.0.0.1",
                         pilot_port=blocker.port)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    try:
        try:
            pool.start()  # bind fails: no endpoint, so the pilot falls back
            _wait_until(lambda: pool.stats().via_files >= 1, timeout=20.0)
        except Exception as error:  # noqa: BLE001 - skip when daemon unavailable
            pytest.skip(f"emulator daemon unavailable: {error}")
        job = _job("emulator-fallback", text=_quick_deck(), names=("delay",),
                   backend="ngspice", simulator="")
        ex = PilotExecutor(settings, pool, simulator_id="", backend_identity="ngspice",
                           poll_s=0.01)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(job, work)
        assert outcome.edges["cycle"].output.values["delay"] > 0
        assert "via files" in pool.status_text()
    finally:
        pool.close()
        blocker.close()
    try:
        _wait_until(lambda: _no_active_jobs(bindir), timeout=15.0)
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_emulator_elastic_pool_submits_two_pilots_after_idling_out(
        tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch)
    sched = LsfScheduler()
    settings = _settings(max_jobs=8, timeout_s=30.0, poll_interval_s=0.1,
                         pilot_idle_min=0.02)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    threads = []
    try:
        try:
            pool.start()
            _wait_until(lambda: pool.stats().running >= 1, timeout=20.0)
        except Exception as error:  # noqa: BLE001 - skip when daemon unavailable
            pytest.skip(f"emulator daemon unavailable: {error}")
        # The eight warm-fill pilots exit after pilot_idle_min (four at a
        # time on the emulator's four-CPU host); none are resubmitted.
        _wait_until(lambda: not pool._pilots and pool.stats().running == 0,
                    timeout=40.0)
        def submissions():
            return sum(1 for call in sched.calls if call.command == "bsub")

        before = submissions()
        assert before == 8
        ex = PilotExecutor(settings, pool, simulator_id="", backend_identity="ngspice",
                           poll_s=0.01)
        box = {}

        def run(index: int) -> None:
            work = tmp_path / f"work-{index}"
            work.mkdir()
            job = _job(f"emulator-elastic-{index}", text=_quick_deck(),
                       names=("delay",), backend="ngspice", simulator="")
            try:
                box[index] = ex.run_probe(job, work)
            except BaseException as error:  # noqa: BLE001 - read back below
                box[index] = error

        # A solve needing two simulations: two concurrent probe requests.
        for index in range(2):
            thread = threading.Thread(target=run, args=(index,), daemon=True)
            threads.append(thread)
            thread.start()
        for thread in threads:
            thread.join(timeout=30.0)
            assert not thread.is_alive()
        assert all(index in box for index in range(2))
        assert all(not isinstance(box[index], BaseException)
                   for index in range(2)), box
        assert submissions() == before + 2
    finally:
        pool.close()
        for thread in threads:
            thread.join(timeout=1.0)
    try:
        _wait_until(lambda: _no_active_jobs(bindir), timeout=15.0)
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_emulator_rejected_queue_fails_waiting_requests(tmp_path, monkeypatch):
    bindir = _emulated_env(
        tmp_path, monkeypatch,
        queue_users="longhaul-no-such-user-" + uuid.uuid4().hex[:8])
    _emulator_ready(bindir)
    sched = LsfScheduler()
    settings = _settings(max_jobs=1, timeout_s=30.0, poll_interval_s=0.05)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    try:
        request = _register_requests(pool, 1, "rejected")[0]
        pool.start()
        _wait_until(request.done.is_set, timeout=30.0)
        message = request.error or ""
        assert "LSF rejected the pilot job 3 times:" in message
        assert "Job not submitted." in message
        assert "queue <normal>" in message
        assert "[execution.lsf] queue/project/resources (longhaul doctor)" in message
        attempts = sum(1 for call in sched.calls if call.command == "bsub")
        assert attempts == 3
        time.sleep(0.2)
        assert sum(1 for call in sched.calls if call.command == "bsub") == attempts
    finally:
        pool.close()
    _stop_emulator(bindir)


@pytest.mark.slow
def test_emulator_hidden_run_root_pilot_connects_and_runs_a_probe(
        tmp_path, monkeypatch):
    run_root = tmp_path / "run-root"
    run_root.mkdir()
    bindir = _emulated_env(tmp_path, monkeypatch, hidden=(run_root,))
    _emulator_ready(bindir)
    sched = LsfScheduler()
    settings = _settings(max_jobs=1, timeout_s=30.0, poll_interval_s=0.1,
                         pilot_idle_min=0.05, pilot_host="127.0.0.1")
    pool = PilotPool(settings, run_root / "farm", scheduler=sched,
                     run_root=run_root)
    try:
        pool.start()
        # A pilot can connect before bsub returns: it counts as running before
        # the pool has its job record.
        _wait_until(lambda: pool.stats().running >= 1 and pool._pilots, timeout=20.0)
        pilot_name = next(iter(pool._pilots.values())).name
        job = _job("emulator-hidden-root", text=_quick_deck(), names=("delay",),
                   backend="ngspice", simulator="")
        ex = PilotExecutor(settings, pool, simulator_id="", backend_identity="ngspice",
                           poll_s=0.01)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(job, work)
        assert set(outcome.edges) == {"cycle"}
        assert outcome.edges["cycle"].output.values["delay"] > 0
        assert (work / "cycle.log").is_file()
    finally:
        pool.close()
    try:
        _wait_until(lambda: _no_active_jobs(bindir), timeout=15.0)
        assert not (pool.jobs_dir / pilot_name / "scheduler.log").exists()
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_emulator_pending_time_limit_is_reported_and_fails_waiting_requests(
        tmp_path, monkeypatch):
    bindir = _emulated_env(
        tmp_path, monkeypatch, host_slots=1, host_ncpus=1)
    _emulator_ready(bindir)

    class RecordingLsfScheduler(LsfScheduler):
        def __init__(self):
            super().__init__()
            self.submitted = []

        def submit(self, spec, cancel=None):
            job_id = super().submit(spec, cancel=cancel)
            self.submitted.append((job_id, spec))
            return job_id

    sched = RecordingLsfScheduler()
    busy_id = None
    pool = None
    try:
        import shutil

        busy_dir = tmp_path / "busy-job"
        busy_dir.mkdir()
        sleep = shutil.which("sleep") or "/bin/sleep"
        busy = job_spec(
            _settings(max_jobs=1, timeout_s=120.0), name="longhaul-emu-busy",
            command=(sleep, "90"), directory=busy_dir, timeout_s=120.0)
        busy_id = sched.submit(busy)
        _wait_until(lambda: sched.status(busy_id)[0] == "running",
                    timeout=15.0, interval=0.2)

        settings = _settings(max_jobs=1, timeout_s=180.0, poll_interval_s=0.1,
                             pilot_idle_min=0.05,
                             pilot_pending_limit_min=1.0)
        pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
        request = _register_requests(pool, 1, "pending-limit")[0]
        pool.start()
        _wait_until(lambda: bool(pool._pilots), timeout=10.0)
        pilot_job_id = next(iter(pool._pilots))
        pilot_spec = next(spec for job_id, spec in sched.submitted
                          if job_id == pilot_job_id)
        assert pilot_spec.pending_limit_min == 1.0
        assert sched.supports_pending_limit() is True

        _wait_until(lambda: sched.status(pilot_job_id)[0] == "failed",
                    timeout=90.0, interval=1.0)
        assert sched.exit_reason(pilot_job_id) == "pending time limit reached"

        # Make the five-minute status poll due and let the supervisor run it.
        # Calling it from this thread can race the supervisor's next fill.
        with pool._cv:
            pool._last_bjobs_check = time.monotonic() - 1000.0
            pool._burst_checked = True
            pool._cv.notify_all()
        _wait_until(request.done.is_set, timeout=5.0)
        message = request.error or ""
        assert "was killed before connecting: pending time limit reached" in message
        assert "scheduler log" in message
        assert pool._pilots == {}
        assert pool.stats().pending == 0
    finally:
        if pool is not None:
            pool.close()
        if busy_id is not None:
            try:
                sched.cancel(busy_id)
            except Exception:  # noqa: BLE001 - cleanup only
                pass
        _stop_emulator(bindir)


@pytest.mark.slow
def test_kill_9_of_session_process_makes_pilot_kill_ngspice_and_exit(tmp_path):
    import textwrap

    if __import__("shutil").which("ngspice") is None:
        pytest.skip("ngspice not installed")
    farm = tmp_path / "farm"
    script = tmp_path / "session.py"
    script.write_text(textwrap.dedent("""
        import sys, time
        from pathlib import Path
        from longhaul.config import LsfSettings
        from longhaul.deck import Deck
        from longhaul.execution import ProbeJob
        from longhaul.pilot import PilotExecutor, PilotPool

        farm = Path(sys.argv[1])
        settings = LsfSettings(
            enabled=True, queue="normal", project=None, max_jobs=1,
            memory_mb=64, timeout_s=30.0, poll_interval_s=0.02, grace_s=1.0,
            pilot_idle_min=10.0, pilot_host="127.0.0.1", pilot_port=0)

        class Scheduler:
            def submit(self, spec): return "1"
            def status(self, job_id): return ("running", "")
            def statuses(self, job_ids): return {j: ("running", "") for j in job_ids}
            def cancel(self, job_id): pass
            def supports_pending_limit(self): return False

        pool = PilotPool(settings, farm, scheduler=Scheduler())
        pool.start()
        deadline = time.monotonic() + 20
        while pool.stats().running < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        deck_text = (
            "* long-running kill-9 session test\\n"
            "V1 in 0 PULSE(0 1 0 1n 1n 1n 2n)\\n"
            "R1 in out 1k\\n"
            "C1 out 0 1\\n"
            ".tran 10u 1000\\n"
            ".meas tran delay trig v(in) val=0.5 rise=1 "
            "targ v(out) val=0.5 rise=1\\n"
            ".end\\n")
        def make_deck(edge, tstop):
            return Deck(text=deck_text, edge=edge, n_stages=1,
                        tstop_s=tstop or 1e-9, names=("delay",), derate=1.0)
        job = ProbeJob(key="k", make_deck=make_deck,
                       backend_identity="ngspice", simulator_identity="",
                       retries=0)
        executor = PilotExecutor(settings, pool, simulator_id="",
                                 backend_identity="ngspice")
        work = farm / "work"
        work.mkdir()
        try:
            executor.run_probe(job, work)
        except BaseException as error:
            print("DONE", type(error).__name__, flush=True)
    """))
    env = dict(os.environ)
    project = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = project + os.pathsep + env.get("PYTHONPATH", "")
    session = subprocess.Popen(
        [sys.executable, str(script), str(farm)], cwd=project, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    pilot_tmp = tmp_path / "pilottmp"
    pilot_tmp.mkdir()
    pilot_thread = None
    try:
        endpoint = farm / "pool" / "endpoint.json"
        _wait_until(endpoint.is_file, timeout=10.0)
        pilot_thread = threading.Thread(
            target=run_pilot, args=(farm / "pool",),
            kwargs={"pilot_id": "kill9-pilot", "temp_dir": pilot_tmp},
            daemon=True)
        pilot_thread.start()

        def ngspice_pids():
            pids = []
            for proc in Path("/proc").iterdir():
                if not proc.name.isdigit():
                    continue
                try:
                    cmd = (proc / "cmdline").read_bytes().split(b"\0")
                    cwd = os.readlink(proc / "cwd")
                except OSError:
                    continue
                if any(Path(part.decode(errors="ignore")).name == "ngspice"
                       for part in cmd if part) and str(pilot_tmp) in cwd:
                    pids.append(int(proc.name))
            return pids

        _wait_until(lambda: bool(ngspice_pids()), timeout=15.0)
        os.kill(session.pid, 9)
        session.wait(timeout=5.0)
        killed_at = time.monotonic()
        pilot_thread.join(timeout=2.0)
        assert not pilot_thread.is_alive()
        _wait_until(lambda: not ngspice_pids(), timeout=2.0)
        assert time.monotonic() - killed_at < 2.5
    finally:
        if session.poll() is None:
            session.kill()
            session.wait(timeout=5.0)
        if pilot_thread is not None:
            pilot_thread.join(timeout=3.0)
        for stream in (session.stdout, session.stderr):
            if stream is not None:
                stream.close()


# --- GUI status bar and config UI ---------------------------------------------


def test_gui_status_bar_shows_the_live_pilot_pool(qtbot, pdk, tmp_path):
    from helpers import fake_solve, fake_tech, keep_alive

    from longhaul.gui.main_window import MainWindow

    settings = _settings(max_jobs=2)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pool.start()
    tech = fake_tech(pdk, tmp_path / "cache")
    tech.pilot_pool = pool
    pilots = []
    try:
        _wait_until(lambda: len(sched.submitted) == 2)
        pilots.append(_start_pilot(pool, "gui-pilot-1"))
        _wait_until(lambda: pool.stats().running == 1)
        w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
        qtbot.addWidget(keep_alive(w))
        w._update_pilot_label()
        assert w.pilot_label is not None
        assert not w.pilot_label.isHidden()
        assert w.pilot_label.text() == "LSF pilots 1/2 running · 1 pending"
        pilots.append(_start_pilot(pool, "gui-pilot-2"))
        _wait_until(lambda: pool.stats().running == 2)
        w._update_pilot_label()
        assert w.pilot_label.text() == "LSF pilots 2/2 running · 0 pending"
    finally:
        pool.close()
        for thread in pilots:
            thread.join(timeout=3.0)
        tech.pilot_pool = None


def test_pilot_idle_min_and_tcp_keys_are_visible_in_the_gui_config_dialog(
        qtbot, pdk, tmp_path):
    from helpers import fake_solve, fake_tech, keep_alive

    from longhaul.gui.config_dialog import ConfigDialog
    from longhaul.gui.main_window import MainWindow

    tech = fake_tech(pdk, tmp_path)
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    dialog = ConfigDialog(w, cfg=tech.cfg)
    qtbot.addWidget(dialog)
    page = dialog.execution_page
    page.lsf_enabled.setChecked(True)
    page.fields["queue"].setText("normal")
    page.fields["max_jobs"].setText("4")
    page.fields["project"].setText("")
    page.fields["slots"].setText("1")
    page.fields["memory_mb"].setText("512")
    page.fields["memory_limit_mb"].setText("")
    page.fields["select"].setText("")
    page.fields["timeout_s"].setText("60")
    page.fields["poll_interval_s"].setText("1")
    page.fields["grace_s"].setText("1")
    page.fields["pilot_idle_min"].setText("0")
    page.fields["pilot_host"].setText("submit.example.com")
    page.fields["pilot_port"].setText("4567")
    page.fields["pilot_pending_limit_min"].setText("15")
    page.fields["env"].setText("")
    lsf = page.values()["execution_lsf"]
    assert lsf.pilot_idle_min == 0.0
    assert lsf.pilot_host == "submit.example.com"
    assert lsf.pilot_port == 4567
    assert lsf.pilot_pending_limit_min == 15.0
    # Default value is shown before editing: never hidden.
    page.load_from(tech.cfg)
    assert page.fields["pilot_idle_min"].text() == "10.0" or \
        page.fields["pilot_idle_min"].text() == "10"
    assert page.fields["pilot_host"].text()
    assert page.fields["pilot_port"].text() == "0"
    assert page.fields["pilot_pending_limit_min"].text() in ("0.0", "0")


def test_pilot_ended_reasons_asks_bjobs_l_for_a_few_failed_pilots_only():
    asked: list[str] = []

    class Sched:
        def exit_reason(self, job_id, cancel=None):
            asked.append(job_id)
            return "pending time limit reached"

    ended = [(str(n), f"p{n}", "failed", None) for n in range(10)]
    ended.append(("99", "p99", "done", 0))
    reasons = pilot_ended_reasons(Sched(), ended)
    assert asked == [str(n) for n in range(MAX_REASON_LOOKUPS)]
    assert reasons == {job: "pending time limit reached" for job in asked}

"""LSF pilots: pool lifecycle, worker loop, executor and emulator wiring."""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import ProbeJob
from longhaul.farm_pilot import run_pilot
from longhaul.farm_worker import PILOT_LIFETIME_CAP_S
from longhaul.lsf import LsfScheduler
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.pilot import PilotExecutor, PilotPool


def _settings(*, max_jobs: int = 2, memory_mb: int = 128,
              timeout_s: float = 30.0, slots: int = 1,
              poll_interval_s: float = 0.02, grace_s: float = 1.0,
              pilot_idle_min: float = 10.0,
              env: tuple[str, ...] = ()) -> LsfSettings:
    return LsfSettings(enabled=True, queue="normal", project=None,
                       max_jobs=max_jobs, memory_mb=memory_mb,
                       timeout_s=timeout_s, slots=slots,
                       poll_interval_s=poll_interval_s, grace_s=grace_s,
                       pilot_idle_min=pilot_idle_min, env=env)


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
              started=None):
    mapping: dict[str, float] = {"delay": 1.5} if values is None else values

    def run(deck, workdir, cancel):
        if started is not None:
            started.set()
        if delay:
            time.sleep(delay)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok\n")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput({name: mapping.get(name, 1.0) for name in deck.names},
                         "ok", 0.1, runs=1)
    return run


class RecordingScheduler:
    """A fake LsfScheduler: jobs stay pending/running until told otherwise."""

    def __init__(self):
        self.lock = threading.Lock()
        self.next_id = 1
        self.submitted = []
        self.cancelled = []
        self.status_by_id = {}

    def submit(self, spec):
        with self.lock:
            job_id = str(self.next_id)
            self.next_id += 1
            self.submitted.append((job_id, spec))
            self.status_by_id[job_id] = "pending"
            return job_id

    def status(self, job_id):
        with self.lock:
            return self.status_by_id.get(job_id, "gone"), ""

    def cancel(self, job_id):
        with self.lock:
            self.cancelled.append(job_id)
            self.status_by_id[job_id] = "gone"


def _stop_pilot_thread(pool, thread):
    (pool.directory / "stop").write_text("stop\n")
    thread.join(timeout=3.0)


def test_pilots_land_run_queued_requests_and_measure_dispatch_latency(tmp_path):
    settings = _settings(max_jobs=2, pilot_idle_min=10.0)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pilot_thread = None
    try:
        pool.start()
        _wait_until(lambda: len(sched.submitted) == 2)
        assert pool.directory == tmp_path / "farm" / "pool"
        assert (pool.directory / "queue").is_dir()
        assert (pool.directory / "claimed").is_dir()
        assert (pool.directory / "cancel").is_dir()
        assert (pool.directory / "session.heartbeat").is_file()
        assert (pool.directory / "config.json").is_file()
        _id, spec = sched.submitted[0]
        assert spec.name.startswith("longhaul-pilot-")
        assert spec.queue == settings.queue
        assert spec.slots == settings.slots
        assert spec.memory_mb == settings.memory_mb
        assert spec.command == ("/bin/sh", str(pool.directory / "pilot.sh"))
        assert spec.wall_minutes == max(1, int(PILOT_LIFETIME_CAP_S / 60))
        assert spec.env_names == settings.env
        assert spec.log_path.parent.parent == pool.jobs_dir

        (pool.directory / "claimed").mkdir(exist_ok=True)
        pilot_thread = threading.Thread(
            target=run_pilot, args=(pool.directory,),
            kwargs={"backends": {"ngspice": (_fake_run(), lambda: "ngspice-test")},
                    "pilot_id": "pilot-a"},
            daemon=True)
        pilot_thread.start()
        _wait_until(lambda: (pool.directory / "claimed" / "pilot-a").is_dir())

        ex = PilotExecutor(settings, pool, simulator_id="ngspice-test",
                           backend_identity="ngspice:test", poll_s=0.01)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(_job("land"), work)
        assert outcome.edges["cycle"].output.values == {"delay": 1.5}
        assert outcome.farm is not None
        assert outcome.farm.queue_wait_s < 0.5
        assert (work / "cycle.sp").is_file()
        assert (work / "farm_request.json").is_file()
        assert (work / "farm_response.json").is_file()
        assert not list(pool.queue_dir.glob("*.json"))
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()
    assert (pool.directory / "stop").is_file()
    assert {job_id for job_id, _spec in sched.submitted} <= set(sched.cancelled)


def test_pilot_exits_after_pilot_idle_min_with_no_claim(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=0.002)  # 0.12 s
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    pool._touch_session_heartbeat()
    try:
        started = time.monotonic()
        assert run_pilot(pool.directory, pilot_id="idle-pilot") == 0
        elapsed = time.monotonic() - started
    finally:
        pool.close()
    assert 0.08 <= elapsed < 2.0
    assert not (pool.directory / "claimed" / "idle-pilot").exists()


def test_pilot_exits_when_the_session_heartbeat_is_stale(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=10.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        heartbeat = pool.directory / "session.heartbeat"
        heartbeat.write_text("")
        old = time.time() - 60.0
        os.utime(heartbeat, (old, old))
        started = time.monotonic()
        assert run_pilot(pool.directory, pilot_id="dead-session") == 0
        elapsed = time.monotonic() - started
    finally:
        pool.close()
    assert elapsed < 1.0


def test_pilot_exits_when_the_session_heartbeat_is_missing(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=10.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        (pool.directory / "session.heartbeat").unlink(missing_ok=True)
        started = time.monotonic()
        assert run_pilot(pool.directory, pilot_id="missing-session") == 0
        elapsed = time.monotonic() - started
    finally:
        pool.close()
    assert elapsed < 1.0


def test_the_pilot_loop_stops_on_the_stop_file(tmp_path):
    settings = _settings(max_jobs=1, pilot_idle_min=10.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    pool._touch_session_heartbeat()
    try:
        result = []
        thread = threading.Thread(
            target=lambda: result.append(run_pilot(pool.directory, pilot_id="stop-pilot")),
            daemon=True)
        thread.start()
        _wait_until(lambda: (pool.directory / "claimed" / "stop-pilot").is_dir())
        (pool.directory / "stop").write_text("stop\n")
        thread.join(timeout=2.0)
        assert not thread.is_alive() and result == [0]
    finally:
        pool.close()


def test_close_writes_stop_and_bkills_every_live_pilot(tmp_path):
    settings = _settings(max_jobs=2)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pool.start()
    _wait_until(lambda: len(sched.submitted) == 2)
    first_id, second_id = sched.submitted[0][0], sched.submitted[1][0]
    sched.status_by_id[first_id] = "running"
    sched.status_by_id[second_id] = "pending"
    _wait_until(lambda: pool.stats().running == 1)
    _wait_until(lambda: pool.status_text()
                == "LSF pilots 1/2 running · 1 pending")
    # Queued requests are tracked apart from the pilot states.
    pool.queue_dir.mkdir(exist_ok=True)
    (pool.queue_dir / "pending.json").write_text(json.dumps({"id": "pending"}))
    _wait_until(lambda: pool.stats().pending_requests == 1)
    assert pool.status_text() == "LSF pilots 1/2 running · 1 pending"
    pool.close()
    assert (pool.directory / "stop").is_file()
    assert set(sched.cancelled) == {first_id, second_id}


def test_pilot_environment_is_a_private_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("LONGHAUL_PILOT_SECRET", "hunter2 with spaces")
    monkeypatch.setenv("UNRELATED_PILOT_SECRET", "nope")
    settings = _settings(max_jobs=1, env=("LONGHAUL_PILOT_SECRET",))
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        script = (pool.directory / "pilot.sh").read_text()
        env_file = pool.directory / "pilot-env.sh"
        assert "hunter2" not in script
        assert "env -i" in script
        assert "LONGHAUL_PILOT_SECRET=" in script
        assert "UNRELATED_PILOT_SECRET" not in script
        assert env_file.read_text() == "LONGHAUL_PILOT_SECRET='hunter2 with spaces'\n"
        assert env_file.stat().st_mode & 0o777 == 0o600
        subprocess.run(["/bin/sh", "-n", str(pool.directory / "pilot.sh")], check=True)
    finally:
        pool.close()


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


def test_status_text_and_logs_report_pool_changes(tmp_path, caplog):
    settings = _settings(max_jobs=1)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    with caplog.at_level(logging.INFO, logger="longhaul.lsf"):
        try:
            pool.start()
            _wait_until(lambda: len(sched.submitted) == 1)
            sched.status_by_id["1"] = "running"
            _wait_until(lambda: pool.stats().running == 1)
            _wait_until(lambda: pool.status_text() == "LSF pilots 1/1 running · 0 pending")
        finally:
            pool.close()
    messages = [record.getMessage() for record in caplog.records
                if record.levelno == logging.INFO]
    assert any("LSF pilots 1/1 running" in message for message in messages)
    assert any("LSF pilots: submitted" in message for message in messages)


def test_cancel_of_a_queued_request_removes_it_from_the_queue(tmp_path):
    settings = _settings(max_jobs=1)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        pool.start()
        ex = PilotExecutor(settings, pool, simulator_id="ngspice-test",
                           backend_identity="ngspice:test", poll_s=0.01)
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
    finally:
        pool.close()


@pytest.mark.slow
def test_cancel_of_a_running_request_kills_ngspice_and_writes_cancelled(tmp_path):
    import shutil

    if shutil.which("ngspice") is None:
        pytest.skip("ngspice not installed")
    settings = _settings(max_jobs=1, timeout_s=30.0)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pilot_thread = None
    ex_thread = None
    try:
        pool.start()
        _wait_until(lambda: len(sched.submitted) == 1)
        pilot_thread = threading.Thread(
            target=run_pilot, args=(pool.directory,),
            kwargs={"pilot_id": "cancel-pilot"}, daemon=True)
        pilot_thread.start()
        _wait_until(lambda: (pool.directory / "claimed" / "cancel-pilot").is_dir())
        ex = PilotExecutor(settings, pool, simulator_id="", backend_identity="ngspice",
                           poll_s=0.01)
        work = tmp_path / "work"
        work.mkdir()
        long_deck = (
            "* long-running cancel test\n"
            "V1 in 0 PULSE(0 1 0 1n 1n 1n 2n)\n"
            "R1 in out 1k\n"
            "C1 out 0 1\n"
            ".tran 10u 1000\n"
            ".meas tran delay trig v(in) val=0.5 rise=1 "
            "targ v(out) val=0.5 rise=1\n"
            ".end\n")
        job = _job("cancel-running", text=long_deck, names=("delay",),
                   backend="ngspice", simulator="")
        token = CancelToken()
        box = {}

        def run():
            try:
                ex.run_probe(job, work, cancel=token)
            except BaseException as error:  # noqa: BLE001 - asserted below
                box["error"] = error

        ex_thread = threading.Thread(target=run, daemon=True)
        ex_thread.start()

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
                       for part in cmd if part) and str(pool.requests_dir) in cwd:
                    pids.append(int(proc.name))
            return pids

        _wait_until(lambda: bool(ngspice_pids()), timeout=5.0)
        token.cancel()
        ex_thread.join(timeout=5.0)
        assert not ex_thread.is_alive()
        assert isinstance(box.get("error"), Cancelled)
        _wait_until(lambda: not ngspice_pids(), timeout=5.0)
        responses = list(pool.requests_dir.glob("*/response.json"))
        assert responses
        doc = json.loads(responses[0].read_text())
        assert doc.get("cancelled") is True
    finally:
        if ex_thread is not None:
            ex_thread.join(timeout=1.0)
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()


def test_a_dead_pilot_request_is_requeued_once_then_fails(
        tmp_path, monkeypatch):
    import longhaul.pilot as pilot_module

    monkeypatch.setattr(pilot_module, "PILOT_STALE_S", 0.05)
    settings = _settings(max_jobs=1, timeout_s=30.0)
    pool = PilotPool(settings, tmp_path / "farm", scheduler=RecordingScheduler())
    try:
        pool.start()
        ex = PilotExecutor(settings, pool, simulator_id="ngspice-test",
                           backend_identity="ngspice:test", poll_s=0.01)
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
        # First pilot claims it and dies.
        first_dir = pool.claimed_dir / "dead-1"
        first_dir.mkdir(parents=True)
        first_claimed = first_dir / queued.name
        os.replace(queued, first_claimed)
        heartbeat = first_dir / "heartbeat"
        heartbeat.write_text("")
        old = time.time() - 100.0
        os.utime(heartbeat, (old, old))
        # The executor sees the stale heartbeat and requeues it once.
        _wait_until(lambda: len(list(pool.queue_dir.glob("*.json"))) == 1)
        assert not first_claimed.exists()
        # A second pilot claims it and also dies: now it fails.
        queued = next(pool.queue_dir.glob("*.json"))
        second_dir = pool.claimed_dir / "dead-2"
        second_dir.mkdir(parents=True)
        second_claimed = second_dir / queued.name
        os.replace(queued, second_claimed)
        second_hb = second_dir / "heartbeat"
        second_hb.write_text("")
        os.utime(second_hb, (old, old))
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert isinstance(box.get("error"), SimulationFailed)
        assert "stopped responding" in str(box["error"])
    finally:
        pool.close()


def test_pilot_worker_response_failure_is_packed_rat(tmp_path):
    settings = _settings(max_jobs=1, timeout_s=30.0)
    sched = RecordingScheduler()
    pool = PilotPool(settings, tmp_path / "farm", scheduler=sched)
    pilot_thread = None
    try:
        pool.start()
        _wait_until(lambda: len(sched.submitted) == 1)

        def failing_run(deck, workdir, cancel):
            (workdir / f"{deck.edge}.sp").write_text(deck.text)
            (workdir / f"{deck.edge}.log").write_text("boom\n")
            raise SimulationFailed("simulation exploded")

        pilot_thread = threading.Thread(
            target=run_pilot, args=(pool.directory,),
            kwargs={"backends": {"ngspice": (failing_run, lambda: "ngspice-test")},
                    "pilot_id": "failing-pilot"}, daemon=True)
        pilot_thread.start()
        _wait_until(lambda: (pool.directory / "claimed" / "failing-pilot").is_dir())
        ex = PilotExecutor(settings, pool, simulator_id="ngspice-test",
                           backend_identity="ngspice:test", poll_s=0.01)
        work = tmp_path / "work"
        work.mkdir()
        with pytest.raises(SimulationFailed, match="simulation exploded"):
            ex.run_probe(_job("worker-fail"), work)
        assert (work / "cycle.failed.sp").is_file()
        assert (work / "cycle.failed.log").is_file()
        assert (work / "farm_request.json").is_file()
        assert (work / "farm_response.json").is_file()
    finally:
        if pilot_thread is not None:
            _stop_pilot_thread(pool, pilot_thread)
        pool.close()


# --- lsf-emulator integration -------------------------------------------------


def _emulated_env(tmp_path, monkeypatch):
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
    (conf / "lsb.hosts").write_text(
        "Begin Host\n"
        "HOST_NAME MXJ EMULATED TYPE NCPUS MAXMEM RESOURCES HIDDEN_PATHS\n"
        "exec01 4 Y X86_64 4 8192 () ()\n"
        "End Host\n")
    (conf / "lsb.queues").write_text(
        "Begin Queue\nQUEUE_NAME = normal\nHOSTS = exec01\nEnd Queue\n")
    monkeypatch.setenv("LSF_EMULATOR_ROOT", str(root))
    monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])
    return bindir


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
            _wait_until(lambda: pool.stats().running >= 1, timeout=20.0)
        except Exception as error:  # noqa: BLE001 - skip when daemon unavailable
            pytest.skip(f"emulator daemon unavailable: {error}")
        quick_deck = (
            "* quick emulator pilot request\n"
            "V1 in 0 PULSE(0 1 0 1n 1n 1n 2n)\n"
            "R1 in out 1k\n"
            "C1 out 0 1f\n"
            ".tran 0.1n 5n\n"
            ".meas tran delay trig v(in) val=0.5 rise=1 "
            "targ v(out) val=0.5 rise=1\n"
            ".end\n")
        job = _job("emulator-solve", text=quick_deck, names=("delay",),
                   backend="ngspice", simulator="")
        ex = PilotExecutor(settings, pool, simulator_id="", backend_identity="ngspice",
                           poll_s=0.02)
        work = tmp_path / "work"
        work.mkdir()
        outcome = ex.run_probe(job, work)
        assert set(outcome.edges) == {"cycle"}
        assert outcome.edges["cycle"].output.values["delay"] > 0
        assert outcome.farm is not None
        assert outcome.farm.queue_wait_s < 0.5
        assert (work / "cycle.sp").is_file()
    finally:
        pool.close()
    assert (pool.directory / "stop").is_file()
    try:
        _wait_until(lambda: _no_active_jobs(bindir), timeout=15.0)
    finally:
        _stop_emulator(bindir)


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
    try:
        _wait_until(lambda: len(sched.submitted) == 2)
        for job_id, _spec in sched.submitted:
            sched.status_by_id[job_id] = "running"
        _wait_until(lambda: pool.stats().running == 2)
        w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
        qtbot.addWidget(keep_alive(w))
        w._update_pilot_label()
        assert w.pilot_label is not None
        assert not w.pilot_label.isHidden()
        assert w.pilot_label.text() == "LSF pilots 2/2 running · 0 pending"
        # One pilot job goes back to pending in the scheduler: live update.
        sched.status_by_id[sched.submitted[1][0]] = "pending"
        _wait_until(lambda: pool.stats().pending == 1)
        w._update_pilot_label()
        assert w.pilot_label.text() == "LSF pilots 1/2 running · 1 pending"
    finally:
        pool.close()
        tech.pilot_pool = None


def test_pilot_idle_min_is_visible_in_the_gui_config_dialog(qtbot, pdk, tmp_path):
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
    page.fields["env"].setText("")
    lsf = page.values()["execution_lsf"]
    assert lsf.pilot_idle_min == 0.0
    # Default value is shown before editing: never hidden.
    page.load_from(tech.cfg)
    assert page.fields["pilot_idle_min"].text() == "10.0" or \
        page.fields["pilot_idle_min"].text() == "10"

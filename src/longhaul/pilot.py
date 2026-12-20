"""LSF pilots and the executor that submits requests through their pool.

A pilot is one long-lived scheduler job per `execution.lsf.max_jobs` slot. The
pool lives under the run's farm directory (``<farm>/pool``); each pilot claims
requests from ``queue/`` and publishes responses in the request's directory.
`PilotExecutor` implements the ordinary `ProbeExecutor` seam: it stages a
request, queues it, and waits for that response (with the same response
validation, retry/packrat rules and compute budget as the one-job path).
"""

from __future__ import annotations

import itertools
import json
import os
import shlex
import shutil
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from longhaul import lsf as lsf_module
from longhaul.compute import FARM, ComputeBudget
from longhaul.config import LsfSettings
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import (
    FarmStats,
    ProbeJob,
    ProbeOutcome,
)
from longhaul.farm_pilot import (
    PILOT_HEARTBEAT_S,
    PILOT_LIFETIME_CAP_S,
    PILOT_STALE_S,
    SESSION_HEARTBEAT_STALE_S,
)
from longhaul.farm_worker import RESPONSE_VERSION
from longhaul.logging_setup import logger
from longhaul.lsf import (
    DONE,
    FAILED,
    GONE,
    PENDING,
    RUNNING,
    prepare_request,
    validate_response,
)
from longhaul.ngspice import CancelToken, raise_if_cancelled

__all__ = [
    "PILOT_HEARTBEAT_S",
    "PILOT_LIFETIME_CAP_S",
    "PILOT_STALE_S",
    "SESSION_HEARTBEAT_STALE_S",
    "PilotExecutor",
    "PilotPool",
    "PilotStats",
]

# How often the session's daemon thread refreshes <pool>/session.heartbeat.
SESSION_HEARTBEAT_WRITE_S = 1.0
# How long a cancel waits for the pilot to kill its simulator and answer.
CANCEL_RESPONSE_WAIT_S = 3.0
# How long a timed-out request waits for the pilot to notice its cancel file.
TIMEOUT_CANCEL_WAIT_S = 1.0
# How often PilotExecutor polls for the response file.
RESPONSE_POLL_S = 0.1

_ORIG_LSF_SCHEDULER = lsf_module.LsfScheduler
LsfScheduler = _ORIG_LSF_SCHEDULER


def _default_scheduler():
    """Resolve LsfScheduler at call time so tests can patch either module."""
    if LsfScheduler is not _ORIG_LSF_SCHEDULER:
        return LsfScheduler()
    return lsf_module.LsfScheduler()


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _write_json(path: Path, doc: object) -> None:
    _write_atomic(path, json.dumps(doc))


@dataclass
class _Pilot:
    name: str
    job_id: str
    status: str = PENDING
    submitted_at: float = 0.0


@dataclass(frozen=True)
class PilotStats:
    """A snapshot of one pilot pool (safe to read from any thread)."""

    running: int
    total: int
    pending: int  # pilot jobs the scheduler still shows as pending
    pending_requests: int = 0  # requests queued but not yet claimed
    active_pilots: int = 0


class PilotPool:
    """The session's shared pool of pilot jobs under one farm directory."""

    def __init__(self, settings: LsfSettings, farm_dir: Path | str, *,
                 scheduler=None, study_id: str | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.settings = settings
        self.farm_dir = Path(farm_dir)
        self.directory = self.farm_dir / "pool"
        self.requests_dir = self.directory / "requests"
        self.queue_dir = self.directory / "queue"
        self.claimed_dir = self.directory / "claimed"
        self.cancel_dir = self.directory / "cancel"
        self.jobs_dir = self.directory / "jobs"
        self._scheduler = scheduler
        self._sleep = sleep
        self._pool_id = (study_id or uuid.uuid4().hex)[:8]
        self._name_counter = itertools.count(1)
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._pilots: dict[str, _Pilot] = {}
        self._started = False
        self._closed = False
        self._stop_event = threading.Event()
        self._supervisor_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._initial_fill_done = False
        self._last_logged_snapshot: tuple[int, int, int, int, int] | None = None
        self._last_submit_error: str | None = None
        self._ensure_dirs()
        self._prepare_files()

    # -- paths / static files --------------------------------------------------

    @property
    def pool_dir(self) -> Path:
        return self.directory

    @property
    def scheduler(self):
        if self._scheduler is None:
            self._scheduler = _default_scheduler()
        return self._scheduler

    @property
    def started(self) -> bool:
        return self._started

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_dirs(self) -> None:
        for path in (self.directory, self.requests_dir, self.queue_dir,
                     self.claimed_dir, self.cancel_dir, self.jobs_dir):
            path.mkdir(parents=True, exist_ok=True)

    def ensure_dirs(self) -> None:
        self._ensure_dirs()

    def _prepare_files(self) -> None:
        _write_json(self.directory / "config.json", {
            "version": 1, "pilot_idle_min": float(self.settings.pilot_idle_min)})
        env = os.environ
        lines = [f"{name}={shlex.quote(env[name])}"
                 for name in self.settings.env if name in env]
        env_file = self.directory / "pilot-env.sh"
        env_file.write_text("\n".join(lines) + ("\n" if lines else ""))
        try:
            env_file.chmod(0o600)
        except OSError:
            pass
        forwarded = [name for name in dict.fromkeys(
            ("PATH", "HOME", "PYTHONPATH", *self.settings.env)) if name in env]
        assignments = " ".join(f'{name}="${{{name}:-}}"' for name in forwarded)
        script = self.directory / "pilot.sh"
        script.write_text("\n".join([
            "#!/bin/sh",
            "set -eu",
            f"cd {shlex.quote(str(self.directory))}",
            "if [ -f pilot-env.sh ]; then . ./pilot-env.sh; fi",
            (f"exec env -i {assignments} {shlex.quote(sys.executable)} "
             f"-m longhaul.farm_pilot {shlex.quote(str(self.directory))}"),
        ]) + "\n")
        try:
            script.chmod(0o700)
        except OSError:
            pass

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        with self._cv:
            if self._closed:
                raise RuntimeError("the LSF pilot pool is closed")
            if self._started:
                return
            self._started = True
            self._ensure_dirs()
            try:
                (self.directory / "stop").unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            self._touch_session_heartbeat()
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop, daemon=True,
                name=f"lsf-pilot-heartbeat-{self._pool_id}")
            self._supervisor_thread = threading.Thread(
                target=self._supervisor_loop, daemon=True,
                name=f"lsf-pilot-supervisor-{self._pool_id}")
            self._heartbeat_thread.start()
            self._supervisor_thread.start()
        logger("lsf").info(
            "LSF pilots: pool at %s (%d slot(s), idle exit %g min)",
            self.directory, self.settings.max_jobs, self.settings.pilot_idle_min)

    def ensure_started(self) -> None:
        if not self._started:
            self.start()

    def notify_work(self) -> None:
        with self._cv:
            if not self._closed:
                self._cv.notify_all()

    def _touch_session_heartbeat(self) -> None:
        try:
            path = self.directory / "session.heartbeat"
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.utime(path, None)
            except OSError:
                path.write_text("")
        except OSError:
            pass

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(SESSION_HEARTBEAT_WRITE_S):
            self._touch_session_heartbeat()

    def close(self) -> None:
        """Stop the heartbeat, write `stop`, and bkill every live pilot."""
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            pilots = list(self._pilots.values())
            self._pilots.clear()
            self._cv.notify_all()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / "stop").write_text("stop\n")
        except OSError:
            pass
        for pilot in pilots:
            self._cancel_job(pilot)
        for thread in (self._supervisor_thread, self._heartbeat_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        if pilots:
            logger("lsf").info("LSF pilots: stopped %d pilot(s)", len(pilots))

    def _cancel_job(self, pilot: _Pilot) -> None:
        try:
            self.scheduler.cancel(pilot.job_id)
        except Exception as error:  # noqa: BLE001 - cleanup is best effort
            logger("lsf").warning(
                "could not cancel LSF pilot %s (%s): %s",
                pilot.job_id, pilot.name, error)

    # -- queue helpers ---------------------------------------------------------

    def enqueue(self, request_id: str, pointer: dict) -> Path:
        self._ensure_dirs()
        path = self.queue_dir / f"{request_id}.json"
        _write_json(path, pointer)
        self.notify_work()
        return path

    def _count_queue(self) -> int:
        try:
            return sum(1 for path in self.queue_dir.glob("*.json") if path.is_file())
        except OSError:
            return 0

    def _count_claimed(self) -> int:
        try:
            return sum(1 for path in self.claimed_dir.glob("*/*.json")
                       if path.is_file())
        except OSError:
            return 0

    def _has_work_locked(self) -> bool:
        return self._count_queue() > 0 or self._count_claimed() > 0

    def stats(self) -> PilotStats:
        with self._lock:
            pilots = list(self._pilots.values())
            running = sum(pilot.status == RUNNING for pilot in pilots)
            pending_pilots = sum(pilot.status == PENDING for pilot in pilots)
            active = len(pilots)
            pending_requests = self._count_queue()
        return PilotStats(running=running, total=self.settings.max_jobs,
                          pending=pending_pilots,
                          pending_requests=pending_requests,
                          active_pilots=active)

    def status_text(self) -> str:
        stats = self.stats()
        return (f"LSF pilots {stats.running}/{stats.total} running"
                f" · {stats.pending} pending")

    # -- supervisor ------------------------------------------------------------

    def _poll_pilots(self) -> None:
        with self._lock:
            job_ids = list(self._pilots)
        for job_id in job_ids:
            with self._lock:
                pilot = self._pilots.get(job_id)
                if pilot is None:
                    continue
            try:
                status, _reported = self.scheduler.status(job_id)
            except Exception as error:  # noqa: BLE001 - transient scheduler issue
                logger("lsf").debug("LSF pilot status %s failed: %s", job_id, error)
                continue
            with self._lock:
                pilot = self._pilots.get(job_id)
                if pilot is None:
                    continue
                if status in (DONE, GONE, FAILED):
                    self._pilots.pop(job_id, None)
                    logger("lsf").info(
                        "LSF pilots: pilot %s (job %s) ended (%s)",
                        pilot.name, pilot.job_id, status)
                elif status != pilot.status:
                    pilot.status = status

    def _submit_pilot(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            name = f"longhaul-pilot-{self._pool_id}-{next(self._name_counter)}"
        try:
            job_dir = self.jobs_dir / name
            job_dir.mkdir(parents=True, exist_ok=True)
            spec = lsf_module.job_spec(
                self.settings, name=name,
                command=("/bin/sh", str(self.directory / "pilot.sh")),
                directory=job_dir,
                timeout_s=max(self.settings.timeout_s, PILOT_LIFETIME_CAP_S))
            job_id = self.scheduler.submit(spec)
        except Exception as error:  # noqa: BLE001 - retried on the next poll
            message = str(error)
            if message != self._last_submit_error:
                self._last_submit_error = message
                logger("lsf").warning("could not submit LSF pilot %s: %s", name, error)
            return False
        self._last_submit_error = None
        with self._cv:
            if self._closed:
                pilot = _Pilot(name=name, job_id=job_id, status=PENDING,
                               submitted_at=time.monotonic())
                self._cancel_job(pilot)
                return False
            self._pilots[job_id] = _Pilot(
                name=name, job_id=job_id, status=PENDING,
                submitted_at=time.monotonic())
            logger("lsf").info("LSF pilots: submitted %s as job %s", name, job_id)
            self._cv.notify_all()
        return True

    def _snapshot(self) -> tuple[PilotStats, tuple[int, int, int, int, int]]:
        stats = self.stats()
        return stats, (stats.running, stats.total, stats.pending,
                       stats.active_pilots, stats.pending_requests)

    def _supervisor_loop(self) -> None:
        poll_s = max(0.01, float(self.settings.poll_interval_s))
        while True:
            with self._lock:
                if self._closed:
                    return
            self._poll_pilots()
            self._fill_if_needed()
            with self._lock:
                stats, snapshot = self._snapshot()
                if snapshot != self._last_logged_snapshot:
                    self._last_logged_snapshot = snapshot
                    logger("lsf").info("%s", self._status_text_for(stats))
            with self._cv:
                if self._closed:
                    return
                self._cv.wait(timeout=poll_s)

    @staticmethod
    def _status_text_for(stats: PilotStats) -> str:
        return (f"LSF pilots {stats.running}/{stats.total} running"
                f" · {stats.pending} pending")

    def _fill_if_needed(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    return
                active = len(self._pilots)
                max_jobs = self.settings.max_jobs
                if not self._initial_fill_done:
                    wanted = active < max_jobs
                    if not wanted:
                        self._initial_fill_done = True
                else:
                    wanted = self._has_work_locked() and active < max_jobs
                if not wanted:
                    if not self._initial_fill_done and active >= max_jobs:
                        self._initial_fill_done = True
                    return
            if not self._submit_pilot():
                return


class PilotExecutor:
    """Run a probe's request through the shared LSF pilot pool."""

    # The farm slot bounds requests in flight; concurrent points are allowed.
    allows_concurrent_points = True

    def __init__(self, settings: LsfSettings, pool: PilotPool, *,
                 simulator_id: str = "", backend_identity: str = "",
                 simulator_args: Sequence[str] = (),
                 deck_timeout_min: float | None = None,
                 client=None, owns_pool: bool = False, owner_tech=None,
                 study_id: str | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time,
                 poll_s: float = RESPONSE_POLL_S) -> None:
        self.settings = settings
        self.simulator_id = simulator_id
        self.backend_identity = backend_identity
        self.simulator_args = tuple(simulator_args)
        self.deck_timeout_min = (None if deck_timeout_min is None
                                 else float(deck_timeout_min))
        self.sleep = sleep
        self.clock = clock
        self._client = (client if client is not None else
                        ComputeBudget(farm=settings.max_jobs).client(
                            "lsf", interactive=False))
        self._prep_slots = threading.BoundedSemaphore(
            max(1, (os.cpu_count() or 1) - 1))
        self._closed = False
        self.pool = pool
        self.owns_pool = owns_pool
        self._owner_tech = owner_tech
        self._wall_clock = wall_clock
        self._poll_s = max(0.01, float(poll_s))

    @property
    def max_jobs(self) -> int:
        return self.settings.max_jobs

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.owns_pool:
            self.pool.close()
            if self._owner_tech is not None and getattr(
                    self._owner_tech, "pilot_pool", None) is self.pool:
                try:
                    self._owner_tech.pilot_pool = None
                except Exception as error:  # noqa: BLE001 - stand-in tech
                    logger("lsf").debug("could not clear tech pilot pool: %s", error)

    # -- small helpers shared in spirit with LsfExecutor ------------------------

    def _say(self, progress: Callable[[str], None] | None, message: str) -> None:
        logger("lsf").debug("%s", message)
        if progress is not None:
            progress(message)

    def _validate(self, job: ProbeJob, request: dict,
                  path: Path) -> tuple[dict, str]:
        return validate_response(
            job, request, path, backend_identity=self.backend_identity,
            simulator_id=self.simulator_id)

    @staticmethod
    def _copy_best_effort(source: Path, destination: Path) -> bool:
        try:
            if source.is_file():
                shutil.copy2(source, destination)
                return True
        except OSError:
            pass
        return False

    @staticmethod
    def _copy_back(source: Path, work_dir: Path) -> None:
        if not source.is_dir():
            return
        for path in source.iterdir():
            if path.is_file():
                shutil.copy2(path, work_dir / path.name)

    def _prepare(self, job: ProbeJob,
                 cancel: CancelToken | None = None) -> tuple[Path, str, dict]:
        while not self._prep_slots.acquire(timeout=0.05):
            if cancel is not None and cancel.wait(0.05):
                raise Cancelled("cancelled")
            raise_if_cancelled(cancel)
        try:
            return self._prepare_job(job, cancel)
        finally:
            self._prep_slots.release()

    # -- preparation -----------------------------------------------------------

    def _prepare_job(self, job: ProbeJob,
                     cancel: CancelToken | None = None) -> tuple[Path, str, dict]:
        self.pool.ensure_dirs()
        name = f"{job.key[:12]}-{uuid.uuid4().hex[:8]}"
        directory = self.pool.requests_dir / name
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        request = prepare_request(
            directory, job, self.settings, simulator_id=self.simulator_id,
            backend_identity=self.backend_identity,
            simulator_args=self.simulator_args,
            deck_timeout_min=self.deck_timeout_min, cancel=cancel)
        return directory, name, request

    # -- ProbeExecutor ---------------------------------------------------------

    def run_probe(self, job: ProbeJob, work_dir: Path, *,
                  progress: Callable[[str], None] | None = None,
                  cancel: CancelToken | None = None) -> ProbeOutcome:
        if self._closed:
            raise RuntimeError("the LSF executor is closed")
        if self.pool.closed:
            raise RuntimeError("the LSF pilot pool is closed")
        raise_if_cancelled(cancel)
        self.pool.ensure_started()
        with self._client.slot(FARM, cancel):
            return self._run_pilot(job, work_dir, progress, cancel)

    def _run_pilot(self, job: ProbeJob, work_dir: Path,
                   progress: Callable[[str], None] | None,
                   cancel: CancelToken | None) -> ProbeOutcome:
        try:
            directory, request_id, request = self._prepare(job, cancel)
        except Cancelled:
            raise
        except OSError as error:
            raise SimulationFailed(
                f"cannot prepare the LSF request: {error}") from None
        request_path = directory / "request.json"
        response_path = directory / "response.json"
        queue_path = self.pool.queue_dir / f"{request_id}.json"
        pointer = {
            "version": 1, "id": request_id, "key": job.key,
            "directory": str(directory), "request": str(request_path),
            "response": str(response_path), "queued_at": self._wall_clock(),
        }
        self.pool.enqueue(request_id, pointer)
        self._say(progress, f"LSF pilot request {request_id}: queued")
        timeout_s = job.timeout_s or self.settings.timeout_s
        deadline = self.clock() + timeout_s
        requeued = False
        try:
            while True:
                if cancel is not None and cancel.cancelled:
                    self._signal_cancel(request_id, queue_path, response_path,
                                        wait_s=CANCEL_RESPONSE_WAIT_S)
                    raise Cancelled("cancelled")
                if response_path.is_file():
                    return self._collect(job, work_dir, progress, request_id,
                                         directory, request, response_path)
                stale = self._stale_claim(request_id)
                if stale is not None:
                    claimed_file, pilot_id = stale
                    if requeued:
                        raise SimulationFailed(
                            f"the LSF pilot {pilot_id} running request {request_id} "
                            f"stopped responding (no heartbeat for {PILOT_STALE_S:g} s)")
                    self._requeue(claimed_file, queue_path)
                    requeued = True
                    self.pool.notify_work()
                    logger("lsf").warning(
                        "LSF pilot %s stopped responding; requeued request %s",
                        pilot_id, request_id)
                    self._say(progress, f"LSF pilot request {request_id}: requeued")
                    continue
                if self.clock() >= deadline:
                    state = self._signal_cancel(
                        request_id, queue_path, response_path,
                        wait_s=TIMEOUT_CANCEL_WAIT_S)
                    raise SimulationFailed(
                        f"LSF pilot request {request_id} timed out after "
                        f"{timeout_s:g} s (queue wait included); {state}")
                self._wait_response(cancel)
        except SimulationFailed as error:
            if isinstance(error, Cancelled):
                raise
            self._packrat_failure(directory, work_dir)
            raise

    def _wait_response(self, cancel: CancelToken | None) -> None:
        if cancel is not None and self.sleep is time.sleep:
            cancel.wait(self._poll_s)
        else:
            self.sleep(self._poll_s)

    def _stale_claim(self, request_id: str) -> tuple[Path, str] | None:
        try:
            claimed = sorted(self.pool.claimed_dir.glob(f"*/{request_id}.json"))
        except OSError:
            return None
        now = self._wall_clock()
        for path in claimed:
            pilot_dir = path.parent
            heartbeat = pilot_dir / "heartbeat"
            stamp = None
            for candidate in (heartbeat, pilot_dir):
                try:
                    stamp = candidate.stat().st_mtime
                    break
                except OSError:
                    continue
            if stamp is None:
                continue
            if now - stamp > PILOT_STALE_S:
                return path, pilot_dir.name
        return None

    def _requeue(self, claimed_file: Path, queue_path: Path) -> None:
        try:
            queue_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(claimed_file, queue_path)
        except OSError as error:
            raise SimulationFailed(
                f"cannot requeue LSF pilot request {claimed_file.stem}: {error}") from None

    def _signal_cancel(self, request_id: str, queue_path: Path,
                       response_path: Path, *, wait_s: float) -> str:
        if response_path.is_file():
            return "already finished"
        try:
            queue_path.unlink()
            return "removed from queue"
        except FileNotFoundError:
            pass
        except OSError as error:
            logger("lsf").warning(
                "could not unlink queued LSF request %s: %s", request_id, error)
        cancel_path = self.pool.cancel_dir / request_id
        try:
            _write_atomic(cancel_path, "cancel\n")
        except OSError as error:
            logger("lsf").warning(
                "could not write cancel file for LSF request %s: %s",
                request_id, error)
        if wait_s > 0:
            steps = max(1, int(wait_s / 0.05))
            for _ in range(steps):
                if response_path.is_file():
                    break
                self.sleep(0.05)
        return "cancel requested"

    def _read_response_doc(self, response_path: Path) -> dict | None:
        try:
            doc = json.loads(response_path.read_text())
        except (OSError, ValueError):
            return None
        return doc if isinstance(doc, dict) else None

    def _collect(self, job: ProbeJob, work_dir: Path,
                 progress: Callable[[str], None] | None, request_id: str,
                 directory: Path, request: dict,
                 response_path: Path) -> ProbeOutcome:
        doc = self._read_response_doc(response_path)
        if isinstance(doc, dict):
            if doc.get("cancelled") is True:
                self._cleanup_claim(request_id)
                cancel_file = self.pool.cancel_dir / request_id
                cancel_file.unlink(missing_ok=True)
                raise Cancelled("cancelled")
            if doc.get("failed") is True:
                if doc.get("version") != RESPONSE_VERSION:
                    raise SimulationFailed(
                        "the LSF response has an unknown version")
                if doc.get("key") != job.key:
                    raise SimulationFailed(
                        f"the LSF response does not answer probe {job.key}: "
                        f"{doc.get('key')!r}")
                message = doc.get("error")
                raise SimulationFailed(
                    str(message) if message else "the farm worker failed")
        edges, host = self._validate(job, request, response_path)
        try:
            self._copy_back(directory / "result", work_dir)
        except OSError as error:
            raise SimulationFailed(
                f"cannot copy the LSF request's artifacts back: {error}") from None
        self._copy_best_effort(directory / "request.json",
                               work_dir / "farm_request.json")
        self._copy_best_effort(directory / "response.json",
                               work_dir / "farm_response.json")
        stats = self._farm_stats(doc, host)
        if stats is not None:
            self._say(progress, f"LSF {stats.text()}")
        self._cleanup_request(request_id, directory)
        return ProbeOutcome(edges, farm=stats)

    @staticmethod
    def _farm_stats(doc: dict | None, host: str) -> FarmStats | None:
        if not isinstance(doc, dict):
            return None
        info = doc.get("pilot")
        if not isinstance(info, dict):
            return None
        try:
            pilot_id = str(info.get("id", ""))
            if not pilot_id:
                return None
            return FarmStats(
                job_id=pilot_id, submit_name=pilot_id,
                queue_wait_s=max(0.0, float(info.get("queue_wait_s", 0.0))),
                runtime_s=max(0.0, float(info.get("runtime_s", 0.0))),
                transfer_s=max(0.0, float(info.get("transfer_s", 0.0))),
                host=host)
        except (TypeError, ValueError):
            return None

    def _packrat_failure(self, directory: Path, work_dir: Path) -> None:
        result_dir = directory / "result"
        try:
            if result_dir.is_dir():
                for path in sorted(result_dir.iterdir()):
                    if not path.is_file():
                        continue
                    if ".failed." in path.name or ".attempt" in path.name \
                            or path.name.endswith(".log"):
                        shutil.copy2(path, work_dir / path.name)
        except OSError:
            pass
        self._copy_best_effort(directory / "request.json",
                               work_dir / "farm_request.json")
        self._copy_best_effort(directory / "response.json",
                               work_dir / "farm_response.json")

    def _cleanup_claim(self, request_id: str) -> None:
        try:
            for path in self.pool.claimed_dir.glob(f"*/{request_id}.json"):
                path.unlink(missing_ok=True)
        except OSError:
            pass

    def _cleanup_request(self, request_id: str, directory: Path) -> None:
        self._cleanup_claim(request_id)
        try:
            (self.pool.cancel_dir / request_id).unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(directory, ignore_errors=True)

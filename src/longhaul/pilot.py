"""LSF pilots: the session-side TCP server, file-queue fallback and executor.

A pilot is one long-lived scheduler job per `execution.lsf.max_jobs` slot.
The session listens on an authenticated TCP endpoint and submits each pilot
with the endpoint/nonce inline and the secret only in bsub's environment
(`LONGHAUL_PILOT_SECRET`); the `endpoint.json`/`secret` files remain for the
file-queue fallback.  The session pushes each request's deck, run-root files
and metadata to an idle pilot; the pilot runs it under its local `$TMPDIR` and
returns the measures and small log, with full artifacts only for failures.
A pilot that cannot connect within 30 s falls back to the shared file queue,
whose heartbeats are plain counters (never file times).  The session serves
both kinds at once.

`PilotExecutor` implements the ordinary `ProbeExecutor` seam: it prepares a
portable request, submits it to the pool, waits for the pilot's result (or the
fallback response file) and applies the same response validation, retry,
packrat and compute-budget rules as the one-job path.
"""

from __future__ import annotations

import hashlib
import ipaddress
import itertools
import json
import os
import queue
import shlex
import shutil
import socket
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from longhaul import lsf as lsf_module
from longhaul.compute import FARM, ComputeBudget
from longhaul.config import LsfSettings, _default_pilot_host
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import (
    FarmStats,
    ProbeJob,
    ProbeOutcome,
)
from longhaul.farm_pilot import (
    FALLBACK_DIR,
    PILOT_HEARTBEAT_S,
    PILOT_LIFETIME_CAP_S,
    PILOT_SECRET_ENV,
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
    job_spec,
    scheduler_exit_reason,
    scheduler_status_details,
    validate_response,
    validate_response_doc,
)
from longhaul.measure import measure_to_json, signal_to_json
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.pilot_payload import PortableCollector
from longhaul.pilot_protocol import (
    AUTH_TIMEOUT_S,
    HEARTBEAT_S,
    HEARTBEAT_TIMEOUT_S,
    AuthenticationError,
    Channel,
    Message,
    ProtocolError,
    ReplayError,
    server_handshake,
)

__all__ = [
    "PILOT_HEARTBEAT_S",
    "PILOT_LIFETIME_CAP_S",
    "PILOT_RELEASE_GRACE_S",
    "PILOT_STALE_S",
    "SESSION_HEARTBEAT_STALE_S",
    "PilotExecutor",
    "PilotPool",
    "PilotStats",
    "pilot_ended_failure",
    "pilot_ended_reasons",
]

# How often the session's daemon thread increments <pool>/session.heartbeat.
SESSION_HEARTBEAT_WRITE_S = 1.0
# How long excess pending pilots must stay unneeded before being cancelled.
PILOT_RELEASE_GRACE_S = 30.0
# Consecutive bsub failures with no live pilot before waiting work is failed.
SUBMIT_FAILURE_LIMIT = 3
# How long a cancel waits for the pilot to kill its simulator and answer.
CANCEL_RESPONSE_WAIT_S = 3.0
# How long a timed-out request waits for the pilot to notice its cancel.
TIMEOUT_CANCEL_WAIT_S = 1.0
# How often PilotExecutor polls for a response file / in-memory result.
RESPONSE_POLL_S = 0.01
# The real sleep/monotonic functions, so injected or monkeypatched clocks
# are never mistaken for real waiting.
_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic
# bjobs policy: one batched call while a submitted pilot is unconnected, at
# most once per 5 minutes, plus once 30 s after each submission burst.
# Connected and file-fallback pilots cost zero scheduler calls.
BJOB_CHECK_INTERVAL_S = 300.0
BJOB_INITIAL_DELAY_S = 30.0
# Server loop pacing.
ACCEPT_TIMEOUT_S = 0.2
ACCEPT_BACKLOG = 64
# Connections that have not finished authenticating; past this new ones are closed.
# Real pilots authenticate in milliseconds, so they never accumulate.
MAX_UNAUTHENTICATED = 256

_ORIG_LSF_SCHEDULER = lsf_module.LsfScheduler
LsfScheduler = _ORIG_LSF_SCHEDULER


def _default_scheduler():
    """Resolve LsfScheduler at call time so tests can patch either module."""
    if LsfScheduler is not _ORIG_LSF_SCHEDULER:
        return LsfScheduler()
    return lsf_module.LsfScheduler()


def _is_explicit_bind_host(host: str) -> bool:
    """An IP literal or localhost binds directly; other hostnames bind wildcards."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return True
    name = host.rstrip(".").lower()
    return name == "localhost" or name.startswith("localhost.")


def _bind_listener(family: int, socktype: int, proto: int, sockaddr, *,
                   dual_stack: bool = False) -> socket.socket:
    candidate = socket.socket(family, socktype, proto)
    try:
        candidate.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if dual_stack:
            candidate.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        candidate.bind(sockaddr)
        candidate.listen(ACCEPT_BACKLOG)
        candidate.settimeout(ACCEPT_TIMEOUT_S)
    except BaseException:
        try:
            candidate.close()
        except OSError:
            pass
        raise
    return candidate


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _write_json(path: Path, doc: object) -> None:
    _write_atomic(path, json.dumps(doc))


def _write_bytes_atomic(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    if mode is not None:
        try:
            tmp.chmod(mode)
        except OSError:
            pass
    os.replace(tmp, path)


def _submit_reason(error: BaseException, name: str) -> str:
    """The scheduler's reason, with this pilot's generated job name removed."""
    text = str(error).strip()
    if not text:
        text = type(error).__name__
    prefix = f"bsub did not submit {name}"
    if text.startswith(prefix):
        text = text[len(prefix):].lstrip(": ").strip()
    text = text.replace(name, "<pilot job>")
    return text or "bsub rejected the pilot job"


def pilot_ended_failure(
        ended: Sequence[tuple[str, str, str, int | None]],
        jobs_dir: Path | str | None,
        reasons: Mapping[str, str] | None = None) -> str:
    """One SimulationFailed reason for pilots that ended before connecting."""
    clauses: list[str] = []
    exit_codes: list[int] = []
    logs: list[str] = []
    reasons = reasons or {}
    for job_id, name, status, exit_code in ended:
        reason = reasons.get(job_id)
        if reason:
            clauses.append(
                f"LSF pilot {job_id} was killed before connecting: {reason}")
        elif exit_code is not None:
            clauses.append(
                f"LSF pilot {job_id} exited {exit_code} before connecting")
            exit_codes.append(exit_code)
        else:
            clauses.append(
                f"LSF pilot {job_id} ended ({status}) before connecting")
        if jobs_dir is not None and name:
            logs.append(str(Path(jobs_dir) / name / "scheduler.log"))
    if any(code == 127 for code in exit_codes):
        clauses.append(
            "exit 127 usually means the command was not found on the "
            "execution host")
    if logs:
        clauses.append("scheduler log " + ", ".join(dict.fromkeys(logs)))
    return "; ".join(clauses)


# Ended pilots whose bjobs -l reason the fail-fast message looks up.
MAX_REASON_LOOKUPS = 3


def pilot_ended_reasons(
        scheduler, ended: Sequence[tuple[str, str, str, int | None]],
        cancel: CancelToken | None = None) -> dict[str, str]:
    """Long-format reasons for failed pilots that report one.

    One bjobs -l per pilot, so at most MAX_REASON_LOOKUPS of them: the
    fail-fast message must not wait out a slow scheduler once per pilot.
    """
    reasons: dict[str, str] = {}
    failed = [job_id for job_id, _name, status, _code in ended
              if status == FAILED]
    for job_id in failed[:MAX_REASON_LOOKUPS]:
        try:
            reason = scheduler_exit_reason(scheduler, job_id, cancel=cancel)
        except Exception as error:  # noqa: BLE001 - diagnostics only
            logger("lsf").debug(
                "LSF pilot %s exit reason lookup failed: %s", job_id, error)
            continue
        if reason:
            reasons[job_id] = reason
    return reasons


@dataclass
class _Pilot:
    name: str
    job_id: str
    status: str = PENDING
    submitted_at: float = 0.0
    conn: _Connection | None = None
    fallback: bool = False
    fallback_pilot: str | None = None
    submit_order: int = 0


@dataclass
class _PoolRequest:
    request_id: str
    key: str
    directory: Path
    request_path: Path
    response_path: Path
    queue_path: Path
    request: dict
    files: dict[str, bytes]
    collateral: tuple[str, ...]
    queued_at: float
    seq: int
    pointer: dict = field(default_factory=dict)
    done: threading.Event = field(default_factory=threading.Event)
    result: dict | None = None
    blobs: dict[str, bytes] = field(default_factory=dict)
    error: str | None = None
    cancelled: bool = False
    requeued: int = 0
    assigned_conn: _Connection | None = None
    assigned_pilot_id: str = ""
    dispatched_at: float | None = None
    queue_written: bool = False


@dataclass(frozen=True)
class PilotStats:
    """A snapshot of one pilot pool (safe to read from any thread)."""

    running: int
    total: int
    pending: int  # submitted pilots not yet connected (file fallback counts as running)
    pending_requests: int = 0  # requests active or queued and not yet answered
    active_pilots: int = 0
    via_files: int = 0


class _Connection:
    """One authenticated pilot socket on the session side."""

    def __init__(self, pool: PilotPool, channel: Channel,
                 address: tuple | str) -> None:
        self.pool = pool
        self.channel = channel
        self.address = address
        self.ready = False
        self.closed = False
        self.closing = threading.Event()
        self.pilot_id = ""
        self.job_id = ""
        self.host = ""
        self.cpus = 0
        self.pid = 0
        self.record: _Pilot | None = None
        self.active_request: _PoolRequest | None = None
        self.returned_result = False
        self.last_recv = time.monotonic()
        self.out_queue: queue.Queue = queue.Queue()
        self.writer_thread: threading.Thread | None = None

    def enqueue(self, kind: str, data: dict | None = None,
                blobs: dict[str, bytes] | None = None) -> bool:
        if self.closing.is_set() or self.closed:
            return False
        self.out_queue.put((kind, dict(data or {}), dict(blobs or {})))
        return True


class PilotPool:
    """The session's shared pool of pilot jobs under one farm directory."""

    def __init__(self, settings: LsfSettings, farm_dir: Path | str, *,
                 scheduler=None, study_id: str | None = None,
                 sleep: Callable[[float], None] | None = None,
                 clock: Callable[[], float] | None = None,
                 run_root: Path | str | None = None) -> None:
        self.settings = settings
        self.farm_dir = Path(farm_dir)
        self.run_root = (Path(os.path.abspath(run_root))
                         if run_root is not None
                         else Path(os.path.abspath(self.farm_dir.parent)))
        self.directory = self.farm_dir / "pool"
        self.requests_dir = self.directory / "requests"
        self.queue_dir = self.directory / "queue"
        self.claimed_dir = self.directory / "claimed"
        self.cancel_dir = self.directory / "cancel"
        self.jobs_dir = self.directory / "jobs"
        self.fallback_dir = self.directory / FALLBACK_DIR
        self._scheduler = scheduler
        self._sleep = time.sleep if sleep is None else sleep
        self._clock = time.monotonic if clock is None else clock
        self._pool_id = (study_id or uuid.uuid4().hex)[:8]
        self._name_counter = itertools.count(1)
        self._seq_counter = itertools.count(1)
        self._submit_counter = itertools.count(1)
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._pilots: dict[str, _Pilot] = {}
        self._connections: set[_Connection] = set()
        self._requests: dict[str, _PoolRequest] = {}
        self._unauthenticated = 0
        self._warned_unauthenticated = False
        self._pending: deque[_PoolRequest] = deque()
        self._started = False
        self._closed = False
        self._stop_event = threading.Event()
        self._supervisor_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._accept_thread: threading.Thread | None = None
        self._server_socket: socket.socket | None = None
        self._nonce = uuid.uuid4().hex
        self._secret = os.urandom(32)
        self._endpoint: dict | None = None
        self._session_heartbeat_counter = 0
        self._initial_fill_done = False
        self._initial_submitted = 0
        self._burst_at: float | None = None
        self._burst_checked = False
        self._first_request_seen = False
        self._release_since: float | None = None
        self._released_job_ids: set[str] = set()
        self._early_exits: dict[str, bool] = {}  # job id -> returned a result
        self._early_exit_count = 0
        self._last_bjobs_check: float | None = None
        self._started_at: float | None = None
        self._last_logged_snapshot: tuple | None = None
        self._submit_failures = 0
        self._submit_error: str | None = None
        self._submit_blocked = False
        self._submit_reasons_warned: set[str] = set()
        self._pending_limit_checked = False
        self._pending_limit_supported = False
        self._pending_limit_warned = False
        self._collateral: set[str] = set()
        self._collateral_broadcast: set[str] = set()
        self._unreadable_collateral: dict[str, str] = {}
        self._fallbacks: dict[str, tuple[str, str]] = {}  # pilot id -> (job id, reason)
        self._fallback_logged: set[str] = set()
        self._pong_waiters: dict[str, tuple[threading.Event, list[float]]] = {}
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

    @property
    def unreadable_collateral(self) -> dict[str, str]:
        """Unreadable execution-host paths reported by pilots, path -> pilot."""
        with self._lock:
            return dict(self._unreadable_collateral)

    @property
    def submit_error(self) -> str | None:
        """Why the last pilot submission failed, or None when it did not."""
        with self._lock:
            return self._submit_error

    def unconnected_pilots(self) -> list[tuple[str, str]]:
        """(job_id, name) of submitted pilots not connected and not in file mode."""
        with self._lock:
            return [(pilot.job_id, pilot.name) for pilot in self._pilots.values()
                    if pilot.conn is None and not pilot.fallback]

    def _ensure_dirs(self) -> None:
        for path in (self.directory, self.requests_dir, self.queue_dir,
                     self.claimed_dir, self.cancel_dir, self.jobs_dir,
                     self.fallback_dir):
            path.mkdir(parents=True, exist_ok=True)

    def ensure_dirs(self) -> None:
        self._ensure_dirs()

    def _prepare_files(self) -> None:
        _write_json(self.directory / "config.json", {
            "version": 2, "pilot_idle_min": float(self.settings.pilot_idle_min)})
        # The file-queue fallback still reads these from the shared pool dir;
        # TCP pilots get the endpoint and secret inline from bsub instead.
        _write_bytes_atomic(self.directory / "secret", self._secret, mode=0o600)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        with self._cv:
            if self._closed:
                raise RuntimeError("the LSF pilot pool is closed")
            if self._started:
                return
            self._started = True
            self._started_at = self._clock()
            self._ensure_dirs()
            try:
                (self.directory / "stop").unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            try:
                (self.directory / "endpoint.json").unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            self._touch_session_heartbeat()
            self._start_server()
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
        if self._endpoint is not None:
            logger("lsf").info(
                "LSF pilots: TCP endpoint %s:%s", self._endpoint["host"],
                self._endpoint["port"])

    def ensure_started(self) -> None:
        if not self._started:
            self.start()

    def notify_work(self) -> None:
        with self._cv:
            if not self._closed:
                self._cv.notify_all()

    def _touch_session_heartbeat(self) -> None:
        with self._lock:
            self._session_heartbeat_counter += 1
            counter = self._session_heartbeat_counter
        try:
            _write_atomic(self.directory / "session.heartbeat", f"{counter}\n")
        except OSError:
            pass

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(SESSION_HEARTBEAT_WRITE_S):
            self._touch_session_heartbeat()
            if not self._closed:
                try:
                    self._scan_fallbacks()
                except Exception as error:  # noqa: BLE001 - status scan is best effort
                    logger("lsf").debug("LSF pilot fallback scan failed: %s", error)

    def fallback_reasons(self) -> dict[str, str]:
        """Currently registered file-fallback pilots, pilot id -> reason."""
        with self._lock:
            return {pilot_id: reason
                    for pilot_id, (_job_id, reason) in self._fallbacks.items()}

    def _start_server(self) -> None:
        host = self.settings.pilot_host or _default_pilot_host()
        port = int(self.settings.pilot_port or 0)
        explicit = _is_explicit_bind_host(host)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            logger("lsf").warning(
                "LSF pilots: cannot resolve pilot_host %r (%s); file fallback only",
                host, error)
            return
        if not infos:
            logger("lsf").warning(
                "LSF pilots: cannot resolve pilot_host %r (no addresses); "
                "file fallback only", host)
            return
        if explicit:
            attempts = [(family, socktype, proto, sockaddr, False)
                        for family, socktype, proto, _canon, sockaddr in infos]
        else:
            attempts = []
            if (socket.has_ipv6 and hasattr(socket, "IPV6_V6ONLY")
                    and hasattr(socket, "AF_INET6")
                    and hasattr(socket, "IPPROTO_IPV6")):
                attempts.append(
                    (socket.AF_INET6, socket.SOCK_STREAM, 0, ("::", port), True))
            attempts.append(
                (socket.AF_INET, socket.SOCK_STREAM, 0, ("0.0.0.0", port), False))
        server = None
        last_error: OSError | None = None
        for family, socktype, proto, sockaddr, dual_stack in attempts:
            try:
                server = _bind_listener(family, socktype, proto, sockaddr,
                                        dual_stack=dual_stack)
                break
            except OSError as error:
                last_error = error
        if server is None:
            logger("lsf").warning(
                "LSF pilots: cannot listen on %s:%s (%s); pilots will use the file queue",
                host, port, last_error)
            return
        self._server_socket = server
        actual_port = server.getsockname()[1]
        self._endpoint = {
            "version": 1, "host": host, "port": actual_port, "nonce": self._nonce,
        }
        _write_json(self.directory / "endpoint.json", self._endpoint)
        self._accept_thread = threading.Thread(
            target=self._accept_loop, daemon=True,
            name=f"lsf-pilot-server-{self._pool_id}")
        self._accept_thread.start()

    def close(self) -> None:
        """Stop the server, send stop, and bkill every live pilot."""
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            pilots = list(self._pilots.values())
            self._pilots.clear()
            connections = list(self._connections)
            self._pending.clear()
            for request in self._requests.values():
                if not request.done.is_set():
                    request.error = "the LSF pilot pool is closed"
                    request.done.set()
            self._cv.notify_all()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / "stop").write_text("stop\n")
        except OSError:
            pass
        for conn in connections:
            try:
                conn.channel.send_message("stop", {})
            except (OSError, ProtocolError):
                pass
            conn.closing.set()
            conn.out_queue.put(None)
            conn.channel.close()
        server, self._server_socket = self._server_socket, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        try:
            (self.directory / "endpoint.json").unlink(missing_ok=True)
        except OSError:
            pass
        for pilot in pilots:
            self._cancel_job(pilot)
        for thread in (self._supervisor_thread, self._heartbeat_thread,
                       self._accept_thread):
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

    # -- queue / request bookkeeping ------------------------------------------

    def enqueue(self, request_id: str, pointer: dict) -> Path:
        self._ensure_dirs()
        doc = dict(pointer)
        if "seq" not in doc:
            with self._lock:
                doc["seq"] = next(self._seq_counter)
        path = self.queue_dir / f"{request_id}.json"
        _write_json(path, doc)
        with self._lock:
            self._allow_new_submission_locked()
            self._first_request_seen = True
            self._update_release_timer_locked()
        self.notify_work()
        return path

    def _count_queue(self) -> int:
        try:
            return sum(1 for name in os.listdir(self.queue_dir)
                       if name.endswith(".json") and (self.queue_dir / name).is_file())
        except OSError:
            return 0

    def _count_claimed(self) -> int:
        try:
            total = 0
            for name in os.listdir(self.claimed_dir):
                pilot_dir = self.claimed_dir / name
                if not pilot_dir.is_dir():
                    continue
                try:
                    total += sum(1 for item in os.listdir(pilot_dir)
                                 if item.endswith(".json"))
                except OSError:
                    continue
            return total
        except OSError:
            return 0

    def _disk_request_ids_locked(self) -> set[str]:
        ids: set[str] = set()
        try:
            for name in os.listdir(self.queue_dir):
                if name.endswith(".json"):
                    ids.add(name[:-5])
        except OSError:
            pass
        try:
            for name in os.listdir(self.claimed_dir):
                pilot_dir = self.claimed_dir / name
                if not pilot_dir.is_dir():
                    continue
                try:
                    for item in os.listdir(pilot_dir):
                        if item.endswith(".json"):
                            ids.add(item[:-5])
                except OSError:
                    pass
        except OSError:
            pass
        return ids

    def _demand_locked(self) -> int:
        active = {
            request_id for request_id, req in self._requests.items()
            if not req.cancelled and not req.done.is_set()
            and req.result is None and req.error is None
        }
        inactive = set(self._requests) - active
        ids = active | self._disk_request_ids_locked()
        try:
            for name in os.listdir(self.cancel_dir):
                ids.discard(name)
        except OSError:
            pass
        ids.difference_update(inactive)
        return len(ids)

    def _pending_pilots_locked(self) -> list[_Pilot]:
        return [pilot for pilot in self._pilots.values()
                if pilot.conn is None and not pilot.fallback]

    @staticmethod
    def _conn_ready(conn) -> bool:
        if conn is None or getattr(conn, "closed", False):
            return False
        return bool(getattr(conn, "ready", True))

    def _connected_count_locked(self) -> int:
        matched = sum(1 for pilot in self._pilots.values()
                      if self._conn_ready(pilot.conn))
        fallback = sum(1 for pilot in self._pilots.values() if pilot.fallback)
        unmatched = sum(1 for conn in self._connections
                        if self._conn_ready(conn) and conn.record is None)
        return matched + fallback + unmatched

    def _alive_count_locked(self) -> int:
        unmatched = sum(1 for conn in self._connections
                        if self._conn_ready(conn) and conn.record is None)
        return len(self._pilots) + unmatched

    def _update_release_timer_locked(self, now: float | None = None) -> None:
        if now is None:
            now = self._clock()
        demand = self._demand_locked()
        if demand > 0:
            self._first_request_seen = True
        if not self._first_request_seen:
            self._release_since = None
            return
        target = min(self.settings.max_jobs, demand)
        allowed_pending = max(0, target - self._connected_count_locked())
        pending = len(self._pending_pilots_locked())
        if pending > allowed_pending:
            if self._release_since is None:
                self._release_since = now
        else:
            self._release_since = None

    def _refresh_release_timer_locked(self) -> None:
        if not self._closed:
            self._update_release_timer_locked()

    def _has_work_locked(self) -> bool:
        return self._demand_locked() > 0

    def _allow_new_submission_locked(self) -> None:
        """A new request revives a pool that stopped on repeated startup failures."""
        if not self._submit_blocked:
            return
        self._submit_blocked = False
        self._submit_failures = 0
        self._early_exit_count = 0
        self._submit_error = None
        logger("lsf").debug(
            "LSF pilots: new demand; retrying pilot submission after failure")

    def _fail_waiting_requests_locked(self, message: str) -> int:
        """Fail every unfinished request at once, with one shared reason."""
        failed = 0
        for req in self._requests.values():
            if (req.done.is_set() or req.result is not None
                    or req.error is not None or req.cancelled):
                continue
            req.error = message
            req.done.set()
            failed += 1
            try:
                self._pending.remove(req)
            except ValueError:
                pass
            try:
                req.queue_path.unlink(missing_ok=True)
                req.queue_written = False
            except OSError:
                pass
        if failed:
            self._refresh_release_timer_locked()
            self._cv.notify_all()
        return failed

    def register_request(self, *, request_id: str, key: str, directory: Path,
                         request_path: Path, response_path: Path, request: dict,
                         files: dict[str, bytes], collateral: tuple[str, ...],
                         queued_at: float) -> _PoolRequest:
        with self._lock:
            self.ensure_dirs()
            seq = next(self._seq_counter)
            queue_path = self.queue_dir / f"{request_id}.json"
            pointer = {
                "version": 1, "id": request_id, "key": key, "seq": seq,
                "directory": str(directory), "request": str(request_path),
                "response": str(response_path), "queued_at": queued_at,
            }
            req = _PoolRequest(
                request_id=request_id, key=key, directory=directory,
                request_path=request_path, response_path=response_path,
                queue_path=queue_path, request=request, files=dict(files),
                collateral=tuple(collateral), queued_at=queued_at, seq=seq,
                pointer=pointer)
            self._requests[request_id] = req
            self._pending.append(req)
            self._allow_new_submission_locked()
            self._first_request_seen = True
            if collateral:
                self._collateral.update(collateral)
            try:
                _write_json(queue_path, pointer)
                req.queue_written = True
            except OSError as error:
                logger("lsf").warning(
                    "could not write LSF pilot queue entry %s: %s", request_id, error)
            self._update_release_timer_locked()
            self._cv.notify_all()
        self._dispatch_pending()
        return req

    def register_collateral(self, paths: Sequence[str]) -> None:
        if not paths:
            return
        with self._lock:
            self._collateral.update(paths)

    def finish_request(self, request_id: str) -> None:
        with self._lock:
            req = self._requests.pop(request_id, None)
            if req is not None:
                try:
                    self._pending.remove(req)
                except ValueError:
                    pass
                try:
                    req.queue_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._refresh_release_timer_locked()
            self._cv.notify_all()

    def cancel_request(self, request_id: str) -> str:
        with self._lock:
            req = self._requests.get(request_id)
            if req is not None:
                req.cancelled = True
                if req.done.is_set() or req.result is not None:
                    return "already finished"
                try:
                    self._pending.remove(req)
                    queued = True
                except ValueError:
                    queued = False
                conn = req.assigned_conn
            else:
                queued = False
                conn = None
                req = None
        queue_path = (req.queue_path if req is not None
                      else self.queue_dir / f"{request_id}.json")
        if queued:
            try:
                queue_path.unlink(missing_ok=True)
            except OSError:
                pass
            with self._lock:
                self._refresh_release_timer_locked()
            return "removed from queue"
        if (conn is not None and not conn.closed and not conn.closing.is_set()
                and conn.enqueue("cancel", {"request_id": request_id})):
            with self._lock:
                self._refresh_release_timer_locked()
            return "cancel requested"
        try:
            queue_path.unlink()
            with self._lock:
                self._refresh_release_timer_locked()
            return "removed from queue"
        except FileNotFoundError:
            pass
        except OSError as error:
            logger("lsf").warning(
                "could not unlink queued LSF request %s: %s", request_id, error)
        try:
            _write_atomic(self.cancel_dir / request_id, "cancel\n")
        except OSError as error:
            logger("lsf").warning(
                "could not write cancel file for LSF request %s: %s",
                request_id, error)
        with self._lock:
            self._refresh_release_timer_locked()
        return "cancel requested"

    def stats(self) -> PilotStats:
        # Refresh fallback markers so status text is live even when the
        # supervisor's poll interval is long.
        self._scan_fallbacks()
        with self._lock:
            records = list(self._pilots.values())
            matched_connected = sum(
                1 for record in records
                if record.conn is not None and record.conn.ready
                and not record.conn.closed)
            matched_fallback = sum(1 for record in records if record.fallback)
            unmatched_connections = sum(
                1 for conn in self._connections
                if conn.ready and not conn.closed and conn.record is None)
            fallback_markers = len(self._fallbacks)
            matched_job_ids = {record.fallback_pilot for record in records
                               if record.fallback and record.fallback_pilot}
            unmatched_fallbacks = sum(
                1 for pilot_id in self._fallbacks
                if pilot_id not in matched_job_ids)
            running = (matched_connected + unmatched_connections
                       + matched_fallback + unmatched_fallbacks)
            pending = max(0, len(records) - matched_connected - matched_fallback)
            active = len(records)
            pending_requests = max(len(self._requests), self._count_queue())
        return PilotStats(running=running, total=self.settings.max_jobs,
                          pending=pending, pending_requests=pending_requests,
                          active_pilots=active, via_files=fallback_markers)

    def status_text(self) -> str:
        return self._status_text_for(self.stats())

    @staticmethod
    def _status_text_for(stats: PilotStats) -> str:
        text = (f"LSF pilots {stats.running}/{stats.total} running"
                f" · {stats.pending} pending")
        if stats.via_files:
            text += f" · {stats.via_files} via files"
        return text

    # -- server side -----------------------------------------------------------

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            server = self._server_socket
            if server is None:
                return
            try:
                sock, address = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self._reserve_handshake():
                sock.close()
                continue
            thread = threading.Thread(
                target=self._serve_connection, args=(sock, address), daemon=True,
                name=f"lsf-pilot-connection-{self._pool_id}")
            thread.start()

    def _reserve_handshake(self) -> bool:
        """Count one more peer that has not authenticated, if there is room."""
        with self._lock:
            if self._unauthenticated < MAX_UNAUTHENTICATED:
                self._unauthenticated += 1
                return True
            warn, self._warned_unauthenticated = not self._warned_unauthenticated, True
        if warn:
            logger("lsf").warning(
                "LSF pilots: %d connections are waiting to authenticate; "
                "closing further ones", MAX_UNAUTHENTICATED)
        return False

    def _release_handshake(self) -> None:
        with self._lock:
            self._unauthenticated -= 1

    def _serve_connection(self, sock: socket.socket, address) -> None:
        peer = (f"{address[0]}:{address[1]}"
                if isinstance(address, tuple) and len(address) >= 2 else str(address))
        channel: Channel | None = None
        try:
            channel = server_handshake(
                sock, self._secret, self._nonce, timeout_s=AUTH_TIMEOUT_S)
            hello = channel.recv_message(
                deadline=time.monotonic() + AUTH_TIMEOUT_S)
        except ReplayError as error:
            logger("lsf").warning(
                "LSF pilots: refused replayed or out-of-order message from %s: %s",
                peer, error)
            if channel is not None:
                channel.close()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
            return
        except AuthenticationError as error:
            logger("lsf").warning(
                "LSF pilots: refused unauthenticated peer %s: %s", peer, error)
            if channel is not None:
                channel.close()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
            return
        except (TimeoutError, EOFError, OSError, ProtocolError) as error:
            logger("lsf").warning(
                "LSF pilots: refused unauthenticated peer %s: %s", peer, error)
            if channel is not None:
                channel.close()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
            return
        finally:
            self._release_handshake()
        if hello is None or hello.type != "hello":
            logger("lsf").warning(
                "LSF pilots: refused peer %s: expected hello, got %r", peer,
                None if hello is None else hello.type)
            if channel is not None:
                channel.close()
            return
        data = hello.data
        pilot_id = data.get("pilot_id", data.get("pilot"))
        if not isinstance(pilot_id, str) or not pilot_id:
            logger("lsf").warning(
                "LSF pilots: refused peer %s: hello has no pilot id", peer)
            channel.close()
            return
        raw_job_id = data.get("job_id")
        job_id = str(raw_job_id) if isinstance(raw_job_id, str) else ""
        raw_host = data.get("host")
        host = str(raw_host) if isinstance(raw_host, str) else ""
        raw_cpus = data.get("cpus")
        cpus = (int(raw_cpus) if isinstance(raw_cpus, int)
                and not isinstance(raw_cpus, bool) else 0)
        raw_pid = data.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else 0
        with self._lock:
            released = bool(job_id and job_id in self._released_job_ids)
        if released:
            logger("lsf").info(
                "LSF pilots: released pilot job %s connected after release; sent stop",
                job_id)
            try:
                channel.send_message("stop", {})
            except (OSError, ProtocolError):
                pass
            try:
                channel.close()
            except OSError:
                pass
            return
        conn = _Connection(self, channel, address)
        conn.pilot_id = pilot_id
        conn.job_id = job_id
        conn.host = host
        conn.cpus = cpus
        conn.pid = pid
        conn.last_recv = time.monotonic()
        conn.writer_thread = threading.Thread(
            target=self._connection_writer, args=(conn,), daemon=True,
            name=f"lsf-pilot-writer-{pilot_id}")
        conn.writer_thread.start()
        hello_ack = {"heartbeat_s": HEARTBEAT_S}
        with self._lock:
            hello_ack["collateral"] = sorted(self._collateral)
        conn.enqueue("hello_ack", hello_ack)
        self._register_connection(conn)
        self._dispatch_pending()
        # Reader loop on this connection.
        reason = "closed"
        while not conn.closing.is_set() and not self._stop_event.is_set():
            def should_stop() -> bool:
                return (conn.closing.is_set() or self._stop_event.is_set()
                        or time.monotonic() - conn.last_recv >= HEARTBEAT_TIMEOUT_S)

            try:
                message = channel.recv_message(stop=should_stop)
            except (EOFError, OSError) as error:
                reason = f"connection lost: {error}"
                break
            except ReplayError as error:
                logger("lsf").warning(
                    "LSF pilots: refused message from pilot %s: %s", pilot_id, error)
                reason = f"protocol error: {error}"
                break
            except ProtocolError as error:
                logger("lsf").warning(
                    "LSF pilots: refused message from pilot %s: %s", pilot_id, error)
                reason = f"protocol error: {error}"
                break
            if message is None:
                if conn.closing.is_set() or self._stop_event.is_set():
                    reason = "closed"
                else:
                    reason = "heartbeat timeout"
                break
            conn.last_recv = time.monotonic()
            self._handle_message(conn, message)
            if not conn.closed:
                self._dispatch_pending()
        self._connection_closed(conn, reason)

    def _register_connection(self, conn: _Connection) -> None:
        with self._lock:
            if self._closed:
                conn.channel.close()
                return
            record: _Pilot | None = None
            if conn.job_id and conn.job_id in self._pilots:
                candidate = self._pilots[conn.job_id]
                if candidate.conn is None and not candidate.fallback:
                    record = candidate
            if record is None and not conn.job_id:
                record = next(
                    (p for p in self._pilots.values()
                     if p.conn is None and not p.fallback), None)
            if record is not None:
                record.conn = conn
                record.status = RUNNING
                record.fallback = False
                record.fallback_pilot = None
                conn.record = record
            conn.ready = True
            self._connections.add(conn)
            logger("lsf").info(
                "LSF pilots: pilot %s connected from %s (%d cpus, job %s)",
                conn.pilot_id, conn.host or conn.address, conn.cpus,
                conn.job_id or "?")
            self._update_release_timer_locked()
            self._cv.notify_all()

    def _connection_writer(self, conn: _Connection) -> None:
        while not conn.closing.is_set():
            try:
                item = conn.out_queue.get(timeout=HEARTBEAT_S)
            except queue.Empty:
                if conn.closing.is_set():
                    return
                item = ("heartbeat", {}, {})
            if item is None:
                return
            kind, data, blobs = item
            try:
                conn.channel.send_message(kind, data, blobs)
            except (OSError, ProtocolError) as error:
                self._connection_closed(conn, f"send failed: {error}")
                return

    def _handle_message(self, conn: _Connection, message: Message) -> None:
        kind = message.type
        if kind == "heartbeat":
            return
        if kind == "result":
            self._on_result(conn, message.data, message.blobs)
            return
        if kind == "collateral":
            self._on_collateral(conn, message.data)
            return
        if kind == "pong":
            self._on_pong(conn, message.data)
            return
        if kind == "bye":
            self._connection_closed(conn, "bye")
            return
        logger("lsf").debug("LSF pilot %s sent unknown message %r",
                            conn.pilot_id, kind)

    def _on_result(self, conn: _Connection, data: dict,
                   blobs: dict[str, bytes]) -> None:
        request_id = str(data.get("request_id", ""))
        with self._lock:
            req = self._requests.pop(request_id, None)
            conn.active_request = None
            if req is not None:
                conn.returned_result = True
                req.result = data
                req.blobs = dict(blobs or {})
                req.done.set()
                try:
                    req.queue_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._refresh_release_timer_locked()
            self._cv.notify_all()

    def _on_collateral(self, conn: _Connection, data: dict) -> None:
        paths = data.get("unreadable")
        if not isinstance(paths, (list, tuple)):
            return
        for path in paths:
            if not isinstance(path, str) or not path:
                continue
            with self._lock:
                if path in self._unreadable_collateral:
                    continue
                self._unreadable_collateral[path] = conn.pilot_id
            logger("lsf").warning(
                "LSF pilot %s cannot read collateral path %s on execution host %s",
                conn.pilot_id, path, conn.host or "?")

    def _on_pong(self, conn: _Connection, data: dict) -> None:
        ident = data.get("id")
        if not isinstance(ident, str):
            return
        with self._lock:
            waiter = self._pong_waiters.pop(ident, None)
            if waiter is not None:
                waiter[1].append(time.monotonic())
                waiter[0].set()

    def ping(self, timeout_s: float = 5.0) -> float | None:
        """Round-trip latency to an idle connected pilot, or None."""
        with self._lock:
            conn = next(
                (c for c in self._connections
                 if c.ready and not c.closed and not c.closing.is_set()
                 and c.active_request is None), None)
        if conn is None:
            return None
        ident = uuid.uuid4().hex
        event = threading.Event()
        times: list[float] = []
        with self._lock:
            self._pong_waiters[ident] = (event, times)
        started = time.monotonic()
        if not conn.enqueue("ping", {"id": ident}):
            with self._lock:
                self._pong_waiters.pop(ident, None)
            return None
        if not event.wait(timeout_s):
            with self._lock:
                self._pong_waiters.pop(ident, None)
            return None
        return max(0.0, (times[-1] if times else time.monotonic()) - started)

    def _connection_closed(self, conn: _Connection, reason: str) -> None:
        requeue: _PoolRequest | None = None
        fail_request: tuple[_PoolRequest, str] | None = None
        with self._lock:
            if conn.closed:
                return
            conn.closed = True
            conn.closing.set()
            self._connections.discard(conn)
            record = conn.record
            if record is not None:
                if self._pilots.get(record.job_id) is record:
                    self._pilots.pop(record.job_id, None)
                logger("lsf").info(
                    "LSF pilots: pilot %s (job %s) ended (%s)",
                    record.name, record.job_id, reason)
            elif conn.job_id:
                # The connection can finish before the scheduler's submit()
                # returns its job id; remember it so _submit_pilot does not
                # insert a stale pending record for an already-ended job.
                self._early_exits[conn.job_id] = conn.returned_result
            req = conn.active_request
            conn.active_request = None
            if req is not None and not req.done.is_set():
                if req.cancelled:
                    req.result = {"request_id": req.request_id, "status": "cancelled"}
                    req.done.set()
                elif self._closed:
                    req.error = "the LSF pilot pool closed before the request answered"
                    req.done.set()
                elif req.requeued == 0:
                    req.requeued = 1
                    req.assigned_conn = None
                    req.assigned_pilot_id = ""
                    self._pending.appendleft(req)
                    requeue = req
                else:
                    fail_request = (req, (
                        f"the LSF pilot {conn.pilot_id} running request "
                        f"{req.request_id} stopped responding (no heartbeat for "
                        f"{PILOT_STALE_S:g} s)"))
                    req.error = fail_request[1]
                    req.done.set()
            if requeue is not None:
                try:
                    _write_json(requeue.queue_path, requeue.pointer)
                    requeue.queue_written = True
                except OSError:
                    pass
            self._refresh_release_timer_locked()
            self._cv.notify_all()
        conn.closing.set()
        conn.out_queue.put(None)
        try:
            conn.channel.close()
        except OSError:
            pass
        if requeue is not None:
            logger("lsf").warning(
                "LSF pilot %s stopped responding; requeued request %s",
                conn.pilot_id, requeue.request_id)
        if fail_request is not None:
            logger("lsf").warning(
                "LSF pilot %s stopped responding; request %s failed after one requeue",
                conn.pilot_id, fail_request[0].request_id)
        self._dispatch_pending()

    # -- supervisor ------------------------------------------------------------

    def _supervisor_loop(self) -> None:
        poll_s = max(0.01, float(self.settings.poll_interval_s))
        real_sleep = (self._sleep is _REAL_SLEEP
                      and self._clock is _REAL_MONOTONIC)
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                self._dispatch_pending()
                self._supervisor_tick()
                with self._lock:
                    stats, snapshot = self._snapshot()
                    if snapshot != self._last_logged_snapshot:
                        self._last_logged_snapshot = snapshot
                        logger("lsf").info("%s", self._status_text_for(stats))
            except Exception as error:  # noqa: BLE001 - keep the pool alive
                logger("lsf").debug("LSF pilot supervisor tick failed: %s", error)
            with self._cv:
                if self._closed:
                    return
                if real_sleep:
                    self._cv.wait(timeout=poll_s)
            if not real_sleep:
                self._sleep(poll_s)

    def _snapshot(self) -> tuple[PilotStats, tuple]:
        stats = self.stats()
        return stats, (stats.running, stats.total, stats.pending,
                       stats.active_pilots, stats.pending_requests,
                       stats.via_files)

    def _supervisor_tick(self) -> None:
        self._scan_fallbacks()
        self._fill_if_needed()
        self._maybe_release_pending()
        self._poll_unconnected_pilots()

    def _dispatch_pending(self) -> None:
        while True:
            req: _PoolRequest | None = None
            conn: _Connection | None = None
            with self._lock:
                if self._closed:
                    return
                while self._pending:
                    candidate = self._pending.popleft()
                    if candidate.done.is_set() or candidate.assigned_conn is not None:
                        continue
                    idle = next(
                        (c for c in self._connections
                         if c.ready and not c.closed and not c.closing.is_set()
                         and c.active_request is None), None)
                    if idle is None:
                        self._pending.appendleft(candidate)
                        return
                    req, conn = candidate, idle
                    break
                if req is None or conn is None:
                    return
                if req.queue_written:
                    try:
                        req.queue_path.unlink()
                    except FileNotFoundError:
                        # A file-mode pilot claimed it first (or it is gone):
                        # leave the request to the response-file path.
                        req.queue_written = False
                        continue
                    except OSError:
                        pass
                    req.queue_written = False
                req.assigned_conn = conn
                req.assigned_pilot_id = conn.pilot_id
                req.dispatched_at = time.time()
                conn.active_request = req
            sent = conn.enqueue("work", {
                "request_id": req.request_id, "key": req.key,
                "request": req.request, "run_root": str(self.run_root),
                "collateral": list(req.collateral),
            }, req.files)
            if not sent:
                with self._lock:
                    conn.active_request = None
                    req.assigned_conn = None
                    req.dispatched_at = None
                    self._pending.appendleft(req)
                self._connection_closed(conn, "connection was closed")

    def _fill_if_needed(self) -> None:
        submitted = 0
        while True:
            with self._lock:
                if self._closed:
                    return
                if self._submit_blocked:
                    return
                now = self._clock()
                demand = self._demand_locked()
                if demand > 0:
                    self._first_request_seen = True
                max_jobs = self.settings.max_jobs
                alive = self._alive_count_locked()
                if not self._initial_fill_done:
                    target = max_jobs
                    wanted = alive < max_jobs and self._initial_submitted < max_jobs
                else:
                    target = min(max_jobs, demand)
                    wanted = alive < target
                if not wanted:
                    if not self._initial_fill_done and (
                            alive >= max_jobs or self._initial_submitted >= max_jobs):
                        self._initial_fill_done = True
                    self._update_release_timer_locked(now)
                    break
            if not self._submit_pilot():
                break
            submitted += 1
        if submitted:
            with self._lock:
                demand = self._demand_locked()
                alive = self._alive_count_locked()
                self._burst_at = self._clock()
                self._burst_checked = False
                self._update_release_timer_locked(self._clock())
            logger("lsf").info(
                "LSF pilots: submitted %d for %d queued simulations (%d alive)",
                submitted, demand, alive)

    def _maybe_release_pending(self) -> None:
        now = self._clock()
        released: list[_Pilot] = []
        demand = 0
        connected = 0
        with self._lock:
            if self._closed:
                return
            demand = self._demand_locked()
            self._update_release_timer_locked(now)
            if (self._release_since is None
                    or now - self._release_since < PILOT_RELEASE_GRACE_S):
                return
            target = min(self.settings.max_jobs, demand)
            connected = self._connected_count_locked()
            pending = sorted(
                ((index, pilot) for index, pilot in enumerate(self._pilots.values())
                 if pilot.conn is None and not pilot.fallback),
                key=lambda item: (item[1].submitted_at,
                                  item[1].submit_order, item[0]),
                reverse=True)
            excess = len(pending) - max(0, target - connected)
            if excess <= 0:
                self._release_since = None
                return
            released = [pilot for _index, pilot in pending[:excess]]
            for pilot in released:
                self._pilots.pop(pilot.job_id, None)
                if pilot.job_id:
                    self._released_job_ids.add(pilot.job_id)
                logger("lsf").debug(
                    "LSF pilots: pilot %s (job %s) ended (released)",
                    pilot.name, pilot.job_id)
            self._release_since = None
        if not released:
            return
        ids = [pilot.job_id for pilot in released]
        try:
            cancel_many = getattr(self.scheduler, "cancel_many", None)
            if callable(cancel_many):
                cancel_many(ids)
            else:
                for job_id in ids:
                    self.scheduler.cancel(job_id)
        except Exception as error:  # noqa: BLE001 - release is best effort
            logger("lsf").warning(
                "could not release %d pending LSF pilot(s): %s",
                len(released), error)
        logger("lsf").info(
            "LSF pilots: released %d pending pilots (demand %d, %d connected)",
            len(released), demand, connected)

    def _supports_pending_limit(self) -> bool:
        if not self._pending_limit_checked:
            probe = getattr(self.scheduler, "supports_pending_limit", None)
            try:
                self._pending_limit_supported = bool(probe()) if callable(probe) else False
            except Exception as error:  # noqa: BLE001 - best effort probe
                logger("lsf").debug("bsub -ptl support probe failed: %s", error)
                self._pending_limit_supported = False
            self._pending_limit_checked = True
        return self._pending_limit_supported

    def _pilot_command(self) -> tuple[str, ...]:
        """The inline bootstrap bsub runs; it never reads the run root.

        The command is one Bourne shell expression: bsub and the scheduler's
        shell expand the forwarded environment on the execution host.  A
        nested ``/bin/sh -c`` adds a quoting layer bsub already supplies, and
        real LSF turns the double-quoted script into a silent no-op.
        """
        args = [sys.executable, "-m", "longhaul.farm_pilot"]
        endpoint = self._endpoint
        if endpoint is not None:
            args.extend([
                "--tcp", f"{endpoint['host']}:{endpoint['port']}",
                "--nonce", str(endpoint["nonce"]),
            ])
        args.extend([
            "--idle-min", f"{float(self.settings.pilot_idle_min):g}",
            "--pool-dir", str(self.directory),
        ])
        forwarded = [name for name in dict.fromkeys(
            ("PATH", "HOME", "PYTHONPATH", "TMPDIR", "LSB_JOBID",
             PILOT_SECRET_ENV, *self.settings.env))
            if name == PILOT_SECRET_ENV or name in os.environ
            or name in ("LSB_JOBID", "TMPDIR")]
        assignments = " ".join(f'{name}="${{{name}:-}}"' for name in forwarded)
        inner = (f"exec env -i {assignments} "
                 + " ".join(shlex.quote(arg) for arg in args))
        return (inner,)

    def _submit_pilot(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            name = f"longhaul-pilot-{self._pool_id}-{next(self._name_counter)}"
        pending_limit: float | None = None
        if self.settings.pilot_pending_limit_min > 0:
            if self._supports_pending_limit():
                pending_limit = float(self.settings.pilot_pending_limit_min)
            elif not self._pending_limit_warned:
                self._pending_limit_warned = True
                logger("lsf").warning(
                    "pilot_pending_limit_min = %g min is set, but this bsub does "
                    "not support -ptl; ignoring it",
                    self.settings.pilot_pending_limit_min)
        try:
            job_dir = self.jobs_dir / name
            job_dir.mkdir(parents=True, exist_ok=True)
            spec = job_spec(
                self.settings, name=name,
                command=self._pilot_command(),
                directory=job_dir,
                timeout_s=max(self.settings.timeout_s, PILOT_LIFETIME_CAP_S),
                pending_limit_min=pending_limit,
                env={PILOT_SECRET_ENV: self._secret.hex()})
            job_id = self.scheduler.submit(spec)
        except Exception as error:  # noqa: BLE001 - retried on the next poll
            reason = _submit_reason(error, name)
            with self._cv:
                if reason in self._submit_reasons_warned:
                    logger("lsf").debug(
                        "could not submit LSF pilot %s again: %s", name, reason)
                else:
                    self._submit_reasons_warned.add(reason)
                    logger("lsf").warning(
                        "could not submit LSF pilot %s: %s", name, reason)
                self._submit_error = reason
                if self._alive_count_locked() == 0 and not self._fallbacks:
                    self._submit_failures += 1
                    if self._submit_failures >= SUBMIT_FAILURE_LIMIT:
                        self._submit_blocked = True
                        message = (
                            f"LSF rejected the pilot job "
                            f"{self._submit_failures} times: {reason}; "
                            "check [execution.lsf] queue/project/resources "
                            "(longhaul doctor)")
                        failed = self._fail_waiting_requests_locked(message)
                        if failed:
                            logger("lsf").warning(
                                "LSF pilots: failing %d waiting request(s)",
                                failed)
                self._cv.notify_all()
            return False
        with self._cv:
            if self._closed:
                pilot = _Pilot(name=name, job_id=job_id, status=PENDING,
                               submitted_at=self._clock())
                self._cancel_job(pilot)
                return False
            self._submit_failures = 0
            self._submit_error = None
            self._submit_blocked = False
            if job_id in self._early_exits:
                returned_result = self._early_exits.pop(job_id)
                logger("lsf").info(
                    "LSF pilots: pilot %s (job %s) ended before its "
                    "submission registered", name, job_id)
                # There is no pending record for bjobs to reap. Bound retries
                # even during warm fill, but never fail a working pool.
                if returned_result or self._alive_count_locked() or self._fallbacks:
                    self._early_exit_count = 0
                else:
                    self._early_exit_count += 1
                    if self._early_exit_count >= SUBMIT_FAILURE_LIMIT:
                        self._submit_blocked = True
                        message = (
                            f"{self._early_exit_count} consecutive LSF pilots "
                            f"ended before submission returned, with no results "
                            f"(last job {job_id}). Check the pilot logs and run longhaul doctor.")
                        self._fail_waiting_requests_locked(message)
                        logger("lsf").warning("%s", message)
                self._cv.notify_all()
                return False
            self._early_exit_count = 0
            self._initial_submitted += 1
            if self._initial_submitted >= self.settings.max_jobs:
                self._initial_fill_done = True
            record = _Pilot(
                name=name, job_id=job_id, status=PENDING,
                submitted_at=self._clock(),
                submit_order=next(self._submit_counter))
            self._pilots[job_id] = record
            early = next(
                (conn for conn in self._connections
                 if conn.job_id == job_id and conn.record is None
                 and conn.ready and not conn.closed
                 and not conn.closing.is_set()),
                None)
            if early is not None:
                record.conn = early
                record.status = RUNNING
                early.record = record
                logger("lsf").info(
                    "LSF pilots: pilot %s connected before its submission "
                    "registered; attached to job %s",
                    early.pilot_id, job_id)
            logger("lsf").debug(
                "LSF pilots: submitted %s as job %s", name, job_id)
            self._cv.notify_all()
        return True

    def _poll_unconnected_pilots(self) -> None:
        with self._lock:
            unconnected = [
                pilot for pilot in self._pilots.values()
                if pilot.conn is None and not pilot.fallback]
            if not unconnected:
                return
            now = self._clock()
            burst_due = (
                not self._burst_checked and self._burst_at is not None
                and now - self._burst_at >= BJOB_INITIAL_DELAY_S)
            if self._burst_at is not None and not self._burst_checked:
                # Wait for this burst's 30 s check before the 5 minute cadence.
                regular_due = False
            elif self._last_bjobs_check is not None:
                regular_due = now - self._last_bjobs_check >= BJOB_CHECK_INTERVAL_S
            else:
                regular_due = (
                    self._started_at is not None
                    and now - self._started_at >= BJOB_CHECK_INTERVAL_S)
            if not (burst_due or regular_due):
                return
            ids = [pilot.job_id for pilot in unconnected]
            self._last_bjobs_check = now
            self._burst_checked = True
        try:
            statuses = scheduler_status_details(self.scheduler, ids)
        except Exception as error:  # noqa: BLE001 - transient scheduler issue
            logger("lsf").debug(
                "LSF pilot status check of %d unconnected pilot(s) failed: %s",
                len(ids), error)
            return
        ended: list[tuple[str, str, str, int | None]] = []
        with self._lock:
            for job_id, (status, _reported, exit_code) in statuses.items():
                pilot = self._pilots.get(job_id)
                if pilot is None or pilot.conn is not None or pilot.fallback:
                    continue
                if status in (DONE, GONE, FAILED):
                    self._pilots.pop(job_id, None)
                    ended.append((pilot.job_id, pilot.name, status, exit_code))
                    logger("lsf").info(
                        "LSF pilots: pilot %s (job %s) ended (%s%s)",
                        pilot.name, pilot.job_id, status,
                        "" if exit_code is None else f", exit {exit_code}")
                else:
                    pilot.status = status
            should_fail = bool(
                ended and not self._pilots and not self._connections
                and not self._fallbacks)
            self._refresh_release_timer_locked()
            self._cv.notify_all()
        if not should_fail:
            return
        reasons = pilot_ended_reasons(self.scheduler, ended)
        with self._lock:
            if (ended and not self._pilots and not self._connections
                    and not self._fallbacks):
                message = pilot_ended_failure(
                    ended, self.jobs_dir, reasons=reasons)
                failed = self._fail_waiting_requests_locked(message)
                if failed:
                    logger("lsf").warning(
                        "LSF pilots: failing %d waiting request(s): %s",
                        failed, message)
                self._cv.notify_all()

    # -- file-fallback status --------------------------------------------------

    def _scan_fallbacks(self) -> None:
        markers: dict[str, tuple[str, str]] = {}
        try:
            names = os.listdir(self.fallback_dir)
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = self.fallback_dir / name
            try:
                doc = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            pilot_id = doc.get("pilot")
            if not isinstance(pilot_id, str) or not pilot_id:
                pilot_id = path.stem
            job_id = doc.get("job_id") if isinstance(doc.get("job_id"), str) else ""
            reason = doc.get("reason") if isinstance(doc.get("reason"), str) else ""
            markers[pilot_id] = (job_id, reason or "unknown reason")
        with self._lock:
            for pilot_id, (job_id, reason) in markers.items():
                if pilot_id not in self._fallback_logged:
                    self._fallback_logged.add(pilot_id)
                    logger("lsf").warning(
                        "LSF pilot %s fell back to the file queue: %s",
                        pilot_id, reason)
                if job_id and job_id in self._pilots:
                    record = self._pilots[job_id]
                    if record.conn is None:
                        record.fallback = True
                        record.fallback_pilot = pilot_id
                elif not job_id:
                    record = next(
                        (candidate for candidate in self._pilots.values()
                         if candidate.conn is None and not candidate.fallback
                         and candidate.fallback_pilot is None), None)
                    if record is not None:
                        record.fallback = True
                        record.fallback_pilot = pilot_id
            for pilot_id in list(self._fallbacks):
                if pilot_id in markers:
                    continue
                for job_id, record in list(self._pilots.items()):
                    if record.fallback and record.fallback_pilot == pilot_id:
                        self._pilots.pop(job_id, None)
                        logger("lsf").info(
                            "LSF pilots: pilot %s (job %s) ended (file mode)",
                            record.name, record.job_id)
            self._fallbacks = markers
            self._refresh_release_timer_locked()
            self._cv.notify_all()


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
                 sleep: Callable[[float], None] | None = None,
                 clock: Callable[[], float] | None = None,
                 wall_clock: Callable[[], float] | None = None,
                 poll_s: float = RESPONSE_POLL_S) -> None:
        self.settings = settings
        self.simulator_id = simulator_id
        self.backend_identity = backend_identity
        self.simulator_args = tuple(simulator_args)
        self.deck_timeout_min = (None if deck_timeout_min is None
                                 else float(deck_timeout_min))
        self.sleep = time.sleep if sleep is None else sleep
        self.clock = time.monotonic if clock is None else clock
        self._client = (client if client is not None else
                        ComputeBudget(farm=settings.max_jobs).client(
                            "lsf", interactive=False))
        self._prep_slots = threading.BoundedSemaphore(
            max(1, (os.cpu_count() or 1) - 1))
        self._closed = False
        self.pool = pool
        self.owns_pool = owns_pool
        self._owner_tech = owner_tech
        self._wall_clock = time.time if wall_clock is None else wall_clock
        self._poll_s = max(0.005, float(poll_s))
        self._file_heartbeats: dict[str, tuple[int | None, float]] = {}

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

    def _validate_doc(self, job: ProbeJob, request: dict,
                      doc: dict) -> tuple[dict, str]:
        return validate_response_doc(
            job, request, doc, backend_identity=self.backend_identity,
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
                 cancel: CancelToken | None = None) -> tuple[Path, str, dict, dict, tuple]:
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
                     cancel: CancelToken | None = None
                     ) -> tuple[Path, str, dict, dict[str, bytes], tuple[str, ...]]:
        self.pool.ensure_dirs()
        name = f"{job.key[:12]}-{uuid.uuid4().hex[:8]}"
        directory = self.pool.requests_dir / name
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        collector = PortableCollector(self.pool.run_root)
        edges = []
        for edge in job.decks:
            raise_if_cancelled(cancel)
            attempts = []
            tstop = None
            for _ in range(job.retry_count() + 1):
                raise_if_cancelled(cancel)
                deck = job.make_deck(edge, tstop)
                text = collector.prepare_deck(deck.text)
                attempts.append({
                    "text": text, "n_stages": deck.n_stages,
                    "tstop_s": deck.tstop_s, "names": list(deck.names),
                    "optional": list(deck.optional), "derate": deck.derate,
                    "tran_step_ps": deck.tran_step_ps,
                    "measures": [measure_to_json(m) for m in deck.measures],
                    "waveform": [signal_to_json(s) for s in deck.waveform],
                    "sha256": hashlib.sha256(text.encode()).hexdigest(),
                })
                tstop = deck.tstop_s * 2
            edges.append({"edge": edge, "attempts": attempts})
        request = {
            "version": lsf_module.REQUEST_VERSION, "key": job.key,
            "backend": job.backend_identity or self.backend_identity,
            "simulator": job.simulator_identity or self.simulator_id,
            "edges": edges,
        }
        sim_args = job.simulator_args or tuple(self.simulator_args)
        if sim_args:
            request["simulator_args"] = list(sim_args)
        timeout = (job.deck_timeout_min if job.deck_timeout_min is not None
                   else self.deck_timeout_min)
        if timeout is not None:
            request["deck_timeout_min"] = float(timeout)
        _write_json(directory / "request.json", request)
        collateral = tuple(sorted(collector.external))
        self.pool.register_collateral(collateral)
        return directory, name, request, dict(collector.files), collateral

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
            directory, request_id, request, files, collateral = self._prepare(job, cancel)
        except Cancelled:
            raise
        except OSError as error:
            raise SimulationFailed(
                f"cannot prepare the LSF request: {error}") from None
        request_path = directory / "request.json"
        response_path = directory / "response.json"
        queued_at = self._wall_clock()
        req = self.pool.register_request(
            request_id=request_id, key=job.key, directory=directory,
            request_path=request_path, response_path=response_path,
            request=request, files=files, collateral=collateral,
            queued_at=queued_at)
        self._say(progress, f"LSF pilot request {request_id}: queued")
        timeout_s = job.timeout_s or self.settings.timeout_s
        deadline = self.clock() + timeout_s
        requeued = False
        try:
            while True:
                if cancel is not None and cancel.cancelled:
                    self._cancel_request(req, wait_s=CANCEL_RESPONSE_WAIT_S)
                    self._write_cancelled_provenance(req, directory, job.key)
                    raise Cancelled("cancelled")
                if req.done.is_set():
                    if req.error is not None:
                        raise SimulationFailed(req.error)
                    result = req.result or {}
                    status = result.get("status")
                    if status == "cancelled" or result.get("cancelled") is True:
                        self._write_cancelled_provenance(req, directory, job.key)
                        raise Cancelled("cancelled")
                    if status == "failed" or result.get("failed") is True:
                        message = str(result.get("error") or "the farm worker failed")
                        note = result.get("artifacts_truncated")
                        if isinstance(note, str) and note:
                            message = f"{message} ({note})"
                        raise SimulationFailed(message)
                    return self._collect_tcp(
                        job, work_dir, progress, request_id, directory, request,
                        req, result)
                if response_path.is_file():
                    return self._collect_file(
                        job, work_dir, progress, request_id, directory, request,
                        req)
                stale = self._stale_claim(request_id)
                if stale is not None:
                    claimed_file, pilot_id = stale
                    if requeued:
                        raise SimulationFailed(
                            f"the LSF pilot {pilot_id} running request {request_id} "
                            f"stopped responding (no heartbeat for {PILOT_STALE_S:g} s)")
                    self._requeue(claimed_file, req.queue_path)
                    requeued = True
                    req.queue_written = True
                    self.pool.notify_work()
                    logger("lsf").warning(
                        "LSF pilot %s stopped responding; requeued request %s",
                        pilot_id, request_id)
                    self._say(progress, f"LSF pilot request {request_id}: requeued")
                    continue
                if self.clock() >= deadline:
                    state = self._cancel_request(req, wait_s=TIMEOUT_CANCEL_WAIT_S)
                    raise SimulationFailed(
                        f"LSF pilot request {request_id} timed out after "
                        f"{timeout_s:g} s (queue wait included); {state}")
                self._wait_response(req, cancel)
        except SimulationFailed as error:
            if isinstance(error, Cancelled):
                self._write_cancelled_provenance(req, directory, job.key)
                raise
            self._packrat_failure(directory, work_dir, req)
            raise
        finally:
            self.pool.finish_request(request_id)

    def _wait_response(self, req: _PoolRequest,
                       cancel: CancelToken | None) -> None:
        if self.sleep is _REAL_SLEEP and cancel is None:
            # Wake at once for a TCP result; the timeout still polls a
            # file-fallback response file.
            req.done.wait(timeout=self._poll_s)
        elif cancel is not None and self.sleep is _REAL_SLEEP:
            cancel.wait(self._poll_s)
        else:
            self.sleep(self._poll_s)

    def _stale_claim(self, request_id: str) -> tuple[Path, str] | None:
        try:
            claimed = sorted(self.pool.claimed_dir.glob(f"*/{request_id}.json"))
        except OSError:
            return None
        now = self.clock()
        active_pilots: set[str] = set()
        for path in claimed:
            pilot_dir = path.parent
            pilot_id = pilot_dir.name
            active_pilots.add(pilot_id)
            try:
                raw = (pilot_dir / "heartbeat").read_text().strip()
                counter: int | None = int(raw)
            except (OSError, ValueError):
                counter = None
            previous = self._file_heartbeats.get(pilot_id)
            if previous is None or previous[0] != counter:
                self._file_heartbeats[pilot_id] = (counter, now)
                continue
            if now - previous[1] >= PILOT_STALE_S:
                return path, pilot_id
        for pilot_id in list(self._file_heartbeats):
            if pilot_id not in active_pilots:
                self._file_heartbeats.pop(pilot_id, None)
        return None

    def _requeue(self, claimed_file: Path, queue_path: Path) -> None:
        try:
            queue_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(claimed_file, queue_path)
        except OSError as error:
            raise SimulationFailed(
                f"cannot requeue LSF pilot request {claimed_file.stem}: {error}") from None

    def _cancel_request(self, req: _PoolRequest, *, wait_s: float) -> str:
        state = self.pool.cancel_request(req.request_id)
        if state != "removed from queue" and wait_s > 0:
            deadline = self.clock() + wait_s
            while self.clock() < deadline:
                if req.done.is_set() or req.response_path.is_file():
                    break
                if self.sleep is _REAL_SLEEP:
                    time.sleep(0.05)
                else:
                    self.sleep(0.05)
        return state

    def _write_cancelled_provenance(self, req: _PoolRequest, directory: Path,
                                    key: str) -> None:
        result = req.result or {}
        if result.get("status") == "cancelled":
            try:
                _write_json(directory / "response.json", {
                    "version": RESPONSE_VERSION, "key": key,
                    "cancelled": True, "host": socket.gethostname()})
            except OSError:
                pass

    def _read_response_doc(self, response_path: Path) -> dict | None:
        try:
            doc = json.loads(response_path.read_text())
        except (OSError, ValueError):
            return None
        return doc if isinstance(doc, dict) else None

    def _collect_tcp(self, job: ProbeJob, work_dir: Path,
                     progress: Callable[[str], None] | None, request_id: str,
                     directory: Path, request: dict, req: _PoolRequest,
                     result: dict) -> ProbeOutcome:
        doc = result.get("response")
        if not isinstance(doc, dict):
            # A failure payload can still be valid for cancelled/failed docs.
            if result.get("failed") is True:
                raise SimulationFailed(
                    str(result.get("error") or "the farm worker failed"))
            raise SimulationFailed("the LSF pilot returned no response document")
        self._copy_best_effort(directory / "request.json",
                               work_dir / "farm_request.json")
        try:
            (work_dir / "farm_response.json").write_text(json.dumps(doc))
        except OSError:
            pass
        edges, host = self._validate_doc(job, request, doc)
        logs = result.get("logs")
        if isinstance(logs, dict):
            for name, text in logs.items():
                if (not isinstance(name, str) or not isinstance(text, str)
                        or Path(name).name != name):
                    continue
                try:
                    (work_dir / name).write_text(text)
                except OSError:
                    pass
        stats = self._stats_from_result(result, req, host)
        if stats is not None:
            self._say(progress, f"LSF {stats.text()}")
        self._cleanup_request(request_id, directory)
        return ProbeOutcome(edges, farm=stats)

    def _stats_from_result(self, result: dict, req: _PoolRequest,
                           host: str) -> FarmStats | None:
        pilot_id = result.get("pilot_id")
        if not isinstance(pilot_id, str) or not pilot_id:
            pilot_id = req.assigned_pilot_id
        if not pilot_id:
            return None
        try:
            runtime_s = max(0.0, float(result.get("runtime_s", 0.0)))
        except (TypeError, ValueError):
            runtime_s = 0.0
        dispatched = req.dispatched_at
        queue_wait = (max(0.0, dispatched - req.queued_at)
                      if dispatched is not None else 0.0)
        transfer = 0.0
        if dispatched is not None:
            transfer = max(0.0, self._wall_clock() - dispatched - runtime_s)
        return FarmStats(
            job_id=pilot_id, submit_name=pilot_id, queue_wait_s=queue_wait,
            runtime_s=runtime_s, transfer_s=transfer, host=host)

    def _collect_file(self, job: ProbeJob, work_dir: Path,
                      progress: Callable[[str], None] | None, request_id: str,
                      directory: Path, request: dict,
                      req: _PoolRequest) -> ProbeOutcome:
        response_path = req.response_path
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

    def _packrat_failure(self, directory: Path, work_dir: Path,
                         req: _PoolRequest | None = None) -> None:
        if req is not None and req.result is not None:
            result = req.result
            if result.get("status") == "failed" or result.get("failed") is True:
                blobs = req.blobs or {}
                for name, data in blobs.items():
                    if name == "request.json":
                        destination = work_dir / "farm_request.json"
                    elif name.startswith("result/"):
                        destination = work_dir / name[len("result/"):]
                    else:
                        continue
                    try:
                        destination.write_bytes(data)
                    except OSError:
                        pass
                note = result.get("artifacts_truncated")
                if isinstance(note, str) and note:
                    logger("lsf").warning(
                        "LSF pilot failure artifacts for request %s: %s",
                        req.request_id, note)
                failed_doc = {
                    "version": RESPONSE_VERSION, "key": req.key,
                    "failed": True,
                    "error": str(result.get("error") or "the farm worker failed"),
                    "host": str(result.get("host", "")),
                }
                if isinstance(note, str) and note:
                    failed_doc["artifacts_truncated"] = note
                try:
                    (work_dir / "farm_response.json").write_text(
                        json.dumps(failed_doc))
                except OSError:
                    pass
                self._copy_best_effort(directory / "request.json",
                                       work_dir / "farm_request.json")
                return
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
        try:
            (self.pool.queue_dir / f"{request_id}.json").unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(directory, ignore_errors=True)

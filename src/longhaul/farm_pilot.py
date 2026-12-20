"""Long-lived LSF pilot worker: claims queued farm requests from a pool.

A pilot is one scheduler job with one slot. The session writes request
pointers under ``<pool>/queue/``; the pilot claims the oldest by an atomic
rename into ``<pool>/claimed/<pilot>/``, runs the request through the same
code the one-shot ``farm_worker`` uses, and writes the response atomically.
It heartbeats every 5 s and exits when idle for ``pilot_idle_min`` minutes,
when ``<pool>/stop`` appears, or when the session heartbeat is older than
3 x 5 s. A ``<pool>/cancel/<request id>`` file cancels the running request:
the pilot kills its own simulator process group and writes a cancelled
response.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

from longhaul.farm_worker import (
    PILOT_HEARTBEAT_S,
    PILOT_LIFETIME_CAP_S,
    PILOT_STALE_S,
    RESPONSE_VERSION,
    SESSION_HEARTBEAT_STALE_S,
    run_request,
)
from longhaul.ngspice import CancelToken

__all__ = [
    "PILOT_HEARTBEAT_S",
    "PILOT_LIFETIME_CAP_S",
    "PILOT_STALE_S",
    "SESSION_HEARTBEAT_STALE_S",
    "main",
    "run_pilot",
]

# The time a pilot waits between looks at the queue while idle. Keeping this
# well below 0.5 s bounds request -> claim dispatch latency once a pilot lands.
CLAIM_POLL_S = 0.05
# How often a running pilot checks its cancel, stop and session files.
CANCEL_POLL_S = 0.05


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.utime(path, None)
    except OSError:
        try:
            path.write_text("")
        except OSError:
            pass


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _pilot_id() -> str:
    host = re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname()) or "host"
    return f"{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _read_idle_min(pool_dir: Path) -> float:
    path = pool_dir / "config.json"
    try:
        doc = json.loads(path.read_text())
        value = float(doc.get("pilot_idle_min", 10.0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 10.0
    if not (value >= 0.0 and value != float("inf")):
        return 10.0
    return value


def _session_heartbeat_stale(pool_dir: Path) -> bool:
    try:
        stamp = (pool_dir / "session.heartbeat").stat().st_mtime
    except OSError:
        return True
    return time.time() - stamp > SESSION_HEARTBEAT_STALE_S


def _exit_reason(pool_dir: Path) -> str | None:
    if (pool_dir / "stop").exists():
        return "stop"
    if _session_heartbeat_stale(pool_dir):
        return "session heartbeat stale"
    return None


def _claim_oldest(pool_dir: Path, pilot_dir: Path) -> Path | None:
    queue_dir = pool_dir / "queue"
    try:
        entries = list(queue_dir.glob("*.json"))
    except OSError:
        return None
    ordered = []
    for path in entries:
        try:
            ordered.append((path.stat().st_mtime_ns, path.name, path))
        except OSError:
            continue
    ordered.sort(key=lambda item: (item[0], item[1]))
    for _mtime, _name, path in ordered:
        target = pilot_dir / path.name
        try:
            os.rename(path, target)
        except OSError:
            continue  # another pilot claimed it first, or it vanished
        return target
    return None


def _resolve(path_text: str, pool_dir: Path) -> Path:
    path = Path(path_text)
    return path if path.is_absolute() else pool_dir / path


def _read_pointer(claimed: Path, pool_dir: Path) -> tuple[str, Path, Path, str, float | None]:
    """(id, request path, response path, key, queued_at) from a claimed entry."""
    doc = json.loads(claimed.read_text())
    if not isinstance(doc, dict):
        raise TypeError("queue entry is not an object")
    request_id = str(doc.get("id") or claimed.stem)
    directory = doc.get("directory")
    if isinstance(directory, str):
        directory = str(_resolve(directory, pool_dir))
    request = doc.get("request")
    if not isinstance(request, str):
        if not isinstance(directory, str):
            raise TypeError("queue entry names no request")
        request = str(Path(directory) / "request.json")
    else:
        request = str(_resolve(request, pool_dir))
    response = doc.get("response")
    if not isinstance(response, str):
        if not isinstance(directory, str):
            raise TypeError("queue entry names no response")
        response = str(Path(directory) / "response.json")
    else:
        response = str(_resolve(response, pool_dir))
    key = doc.get("key")
    key = key if isinstance(key, str) else ""
    queued_at = doc.get("queued_at")
    if isinstance(queued_at, bool) or not isinstance(queued_at, (int, float)):
        queued_at = None
    else:
        queued_at = float(queued_at)
    return request_id, Path(request), Path(response), key, queued_at


def _request_key(request_path: Path, fallback: str) -> str:
    if fallback:
        return fallback
    try:
        doc = json.loads(request_path.read_text())
        key = doc.get("key") if isinstance(doc, dict) else None
        return key if isinstance(key, str) else ""
    except (OSError, ValueError):
        return ""


class _Tee:
    def __init__(self, stream, buffer: io.StringIO) -> None:
        self.stream = stream
        self.buffer = buffer

    def write(self, text: str) -> int:
        try:
            self.stream.write(text)
        except (OSError, ValueError):
            pass
        self.buffer.write(text)
        return len(text)

    def flush(self) -> None:
        try:
            self.stream.flush()
        except (OSError, ValueError):
            pass


def _write_cancelled(response_path: Path, key: str) -> None:
    _write_atomic(response_path, json.dumps({
        "version": RESPONSE_VERSION, "key": key, "cancelled": True,
        "host": socket.gethostname()}))


def _write_failed(response_path: Path, key: str, message: str) -> None:
    _write_atomic(response_path, json.dumps({
        "version": RESPONSE_VERSION, "key": key, "failed": True,
        "error": message, "host": socket.gethostname()}))


def _process_claim(pool_dir: Path, pilot_id: str, claimed: Path,
                   backends=None) -> None:
    """Run one claimed request and publish its final response."""
    request_id = claimed.stem
    response_path: Path | None = None
    request_path: Path | None = None
    key = ""
    queued_at: float | None = None
    try:
        request_id, request_path, response_path, key, queued_at = _read_pointer(
            claimed, pool_dir)
    except (OSError, ValueError, TypeError) as error:
        print(f"longhaul farm pilot: cannot read claim {claimed}: {error}",
              file=sys.stderr)
        claimed.unlink(missing_ok=True)
        return
    key = _request_key(request_path, key)
    cancel_path = pool_dir / "cancel" / request_id
    stop_file = pool_dir / "stop"
    claim_time = time.time()
    token = CancelToken()
    monitor_stop = threading.Event()

    def monitor() -> None:
        while not monitor_stop.is_set():
            if (cancel_path.exists() or stop_file.exists()
                    or _session_heartbeat_stale(pool_dir)):
                token.cancel()
                return
            monitor_stop.wait(CANCEL_POLL_S)

    if (cancel_path.exists() or stop_file.exists()
            or _session_heartbeat_stale(pool_dir)):
        _write_cancelled(response_path, key)
        claimed.unlink(missing_ok=True)
        cancel_path.unlink(missing_ok=True)
        return

    watcher = threading.Thread(target=monitor, daemon=True,
                               name=f"pilot-cancel-{pilot_id}")
    watcher.start()
    # The worker writes into a private temporary response; the pilot augments
    # it with pilot timing and publishes the real response atomically once.
    worker_response = request_path.parent / ".response.worker.json"
    worker_response.unlink(missing_ok=True)
    buffer = io.StringIO()
    code = 1
    try:
        with contextlib.redirect_stderr(_Tee(sys.stderr, buffer)):
            code = run_request(request_path, worker_response, backends=backends,
                               cancel=token)
    except BaseException as error:  # noqa: BLE001 - reported in the response
        buffer.write(f"longhaul farm worker: {error}\n")
        code = 1
    finally:
        monitor_stop.set()
        watcher.join(timeout=0.5)

    try:
        if token.cancelled or cancel_path.exists():
            _write_cancelled(response_path, key)
            worker_response.unlink(missing_ok=True)
            return
        if code == 0 and worker_response.is_file():
            try:
                doc = json.loads(worker_response.read_text())
            except (OSError, ValueError) as error:
                _write_failed(response_path, key,
                              f"the farm worker wrote an unreadable response: {error}")
                return
            if not isinstance(doc, dict):
                _write_failed(response_path, key,
                              "the farm worker wrote a non-object response")
                return
            wait_s = max(0.0, claim_time - queued_at) if queued_at is not None else 0.0
            doc["pilot"] = {
                "id": pilot_id,
                "queue_wait_s": wait_s,
                "runtime_s": max(0.0, time.time() - claim_time),
                "transfer_s": 0.0,
            }
            _write_atomic(response_path, json.dumps(doc))
            worker_response.unlink(missing_ok=True)
            return
        message = buffer.getvalue().strip()
        if not message:
            message = f"the farm worker exited with status {code}"
        if token.cancelled:
            _write_cancelled(response_path, key)
        else:
            _write_failed(response_path, key, message)
    finally:
        worker_response.unlink(missing_ok=True)
        claimed.unlink(missing_ok=True)
        cancel_path.unlink(missing_ok=True)


def run_pilot(pool_dir: Path | str, *, backends=None,
              pilot_id: str | None = None) -> int:
    """Loop until idle, stopped or the session heartbeat is stale; return 0."""
    pool_dir = Path(pool_dir)
    pilot_id = pilot_id or _pilot_id()
    pilot_dir = pool_dir / "claimed" / pilot_id
    pilot_dir.mkdir(parents=True, exist_ok=True)
    try:
        pilot_dir.chmod(0o700)
    except OSError:
        pass
    heartbeat = pilot_dir / "heartbeat"
    _touch(heartbeat)
    heartbeat_stop = threading.Event()

    def heartbeat_loop() -> None:
        while not heartbeat_stop.is_set():
            _touch(heartbeat)
            heartbeat_stop.wait(PILOT_HEARTBEAT_S)

    heartbeat_thread = threading.Thread(
        target=heartbeat_loop, daemon=True, name=f"pilot-heartbeat-{pilot_id}")
    heartbeat_thread.start()
    idle_timeout_s = _read_idle_min(pool_dir) * 60.0
    last_active = time.monotonic()
    try:
        while True:
            reason = _exit_reason(pool_dir)
            if reason is not None:
                break
            claimed = _claim_oldest(pool_dir, pilot_dir)
            if claimed is not None:
                _touch(heartbeat)
                _process_claim(pool_dir, pilot_id, claimed, backends=backends)
                last_active = time.monotonic()
                continue
            waited = time.monotonic() - last_active
            if waited >= idle_timeout_s:
                break
            time.sleep(min(CLAIM_POLL_S, max(0.0, idle_timeout_s - waited)))
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=0.5)
        heartbeat.unlink(missing_ok=True)
        try:
            pilot_dir.rmdir()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m longhaul.farm_pilot POOL_DIR", file=sys.stderr)
        return 2
    return run_pilot(Path(args[0]))


if __name__ == "__main__":
    raise SystemExit(main())

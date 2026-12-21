"""LSF pilot worker: authenticated TCP messages, file-queue fallback.

A pilot is one scheduler job with one slot.  It first tries to connect to the
session's TCP endpoint, from `--tcp HOST:PORT --nonce N` plus
`LONGHAUL_PILOT_SECRET` in its environment (the inline scheduler submission),
or from ``<pool>/endpoint.json`` + ``<pool>/secret`` (the file fallback path,
which needs a shared pool directory).  Once connected the session pushes work
messages carrying the request and every run-root file its decks reference;
the pilot stages them under its local ``$TMPDIR``, rewrites the include paths,
runs the request and replies with the measures and the small simulator log
(full artifacts only for failures).

If the endpoint cannot be reached or authenticated within 30 s (3 tries) the
pilot uses the shared file queue instead.  File heartbeats are monotonic
counters inside the files, not file times, and a counter unchanged for 60 s of
the reader's own clock makes the peer dead.  The pilot exits when idle for
``pilot_idle_min``, on a stop message/file, when the session dies, or when its
own scheduler job is killed.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import queue
import re
import shutil
import socket
import sys
import tempfile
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
from longhaul.pilot_payload import relocate_text
from longhaul.pilot_protocol import (
    HEARTBEAT_TIMEOUT_S,
    AuthenticationError,
    Channel,
    ProtocolError,
    ReplayError,
    client_handshake,
)

__all__ = [
    "HEARTBEAT_TIMEOUT_S",
    "PILOT_HEARTBEAT_S",
    "PILOT_LIFETIME_CAP_S",
    "PILOT_SECRET_ENV",
    "PILOT_STALE_S",
    "SESSION_HEARTBEAT_STALE_S",
    "CounterWatch",
    "main",
    "run_pilot",
]

# Time between looks at the file queue while idle.
CLAIM_POLL_S = 0.05
# How often a running file-mode pilot checks cancel, stop and the session counter.
CANCEL_POLL_S = 0.05
# Total time a pilot tries to establish the TCP session, and how many tries.
PILOT_CONNECT_TIMEOUT_S = 30.0
PILOT_CONNECT_ATTEMPTS = 3
# The failure packrat sent back over the socket is capped here.
ARTIFACT_CAP_BYTES = 50 * 1024 * 1024
SMALL_LOG_CAP_BYTES = 1 * 1024 * 1024
ENDPOINT_NAME = "endpoint.json"
SECRET_NAME = "secret"
FALLBACK_DIR = "fallback"
# Inline pilot submissions carry the secret only in bsub's environment.
PILOT_SECRET_ENV = "LONGHAUL_PILOT_SECRET"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _write_counter(path: Path, value: int) -> None:
    _write_atomic(path, f"{int(value)}\n")


def _read_counter(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


class CounterWatch:
    """Staleness from a heartbeat counter file and the reader's own clock.

    The counter is read as an integer; its value changing resets the timer.
    File times and the peer's wall clock are never compared.
    """

    def __init__(self, path: Path | str, *, timeout_s: float,
                 clock=None, missing_is_stale: bool = False) -> None:
        self.path = Path(path)
        self.timeout_s = float(timeout_s)
        self.clock = time.monotonic if clock is None else clock
        self.missing_is_stale = missing_is_stale
        self.value = _read_counter(self.path)
        self.seen_at = self.clock()

    def poll(self) -> bool:
        now = self.clock()
        value = _read_counter(self.path)
        if value is None:
            if self.missing_is_stale:
                return True
        elif value != self.value:
            self.value = value
            self.seen_at = now
        return now - self.seen_at >= self.timeout_s


class _CounterHeartbeat:
    """Increments a heartbeat counter file every PILOT_HEARTBEAT_S."""

    def __init__(self, path: Path, interval_s: float | None = None) -> None:
        self.path = path
        self.interval_s = float(
            PILOT_HEARTBEAT_S if interval_s is None else interval_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        stored = _read_counter(path)
        self._value: int = 0 if stored is None else stored
        try:
            _write_counter(path, self._value)
        except OSError:
            pass

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"pilot-heartbeat-{self.path.parent.name}")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._value += 1
            try:
                _write_counter(self.path, self._value)
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.5)


def _pilot_id() -> str:
    host = re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname()) or "host"
    return f"{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _read_idle_min(pool_dir: Path | None, explicit: float | None = None) -> float:
    if explicit is not None:
        try:
            value = float(explicit)
        except (TypeError, ValueError):
            value = float("nan")
        if value >= 0.0 and value != float("inf"):
            return value
        return 10.0
    if pool_dir is None:
        return 10.0
    path = pool_dir / "config.json"
    try:
        doc = json.loads(path.read_text())
        value = float(doc.get("pilot_idle_min", 10.0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 10.0
    if not (value >= 0.0 and value != float("inf")):
        return 10.0
    return value


def _marker_name(pilot_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", pilot_id) or "pilot"


def _write_fallback_marker(pool_dir: Path, pilot_id: str, reason: str) -> Path:
    path = pool_dir / FALLBACK_DIR / f"{_marker_name(pilot_id)}.json"
    _write_atomic(path, json.dumps({
        "pilot": pilot_id,
        "job_id": os.environ.get("LSB_JOBID", ""),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "reason": reason,
    }))
    return path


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


# ---------------------------------------------------------------------------
# Picking up work from the session (TCP)
# ---------------------------------------------------------------------------


def _temp_parent(temp_dir: str | Path | None = None) -> Path:
    if temp_dir is not None:
        parent = Path(temp_dir)
    else:
        parent = Path(os.environ.get("TMPDIR") or "/tmp")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return Path("/tmp")
    return parent


def _safe_relative(name: str) -> Path:
    path = Path(name)
    if path.is_absolute() or not path.parts:
        raise ValueError(f"unsafe payload path {name!r}")
    if any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"unsafe payload path {name!r}")
    return path


def _relocate_request(request_doc: dict, run_root: str, local_root: Path
                      ) -> tuple[dict, dict[tuple[str, int], str]]:
    """Copy the request and rewrite its deck texts to the local staging root."""
    copied = json.loads(json.dumps(request_doc))
    original_hashes: dict[tuple[str, int], str] = {}
    for edge_item in copied.get("edges", []):
        edge = edge_item.get("edge")
        attempts = edge_item.get("attempts", [])
        if not isinstance(attempts, list):
            continue
        for index, attempt in enumerate(attempts):
            text = attempt.get("text", "")
            if isinstance(attempt.get("sha256"), str):
                original_hashes[(str(edge), index)] = attempt["sha256"]
            if run_root and isinstance(text, str):
                text = relocate_text(text, old_root=run_root, new_root=local_root,
                                     base=local_root)
            attempt["text"] = text
            attempt["sha256"] = hashlib.sha256(
                text.encode("utf-8")).hexdigest()
    return copied, original_hashes


def _restore_deck_hashes(response_doc: dict,
                         original_hashes: dict[tuple[str, int], str]) -> None:
    """Report the session's submitted deck digest, not the relocated one."""
    edges = response_doc.get("edges")
    if not isinstance(edges, dict):
        return
    for edge, item in edges.items():
        if not isinstance(item, dict):
            continue
        attempt = item.get("attempt")
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            continue
        expected = original_hashes.get((edge, attempt))
        if expected is not None:
            item["deck_sha256"] = expected


def _collect_small_logs(result_dir: Path,
                        limit: int | None = None) -> dict[str, str]:
    cap = SMALL_LOG_CAP_BYTES if limit is None else max(0, int(limit))
    logs: dict[str, str] = {}
    if not result_dir.is_dir():
        return logs
    used = 0
    for path in sorted(result_dir.iterdir()):
        if not path.is_file() or not path.name.endswith(".log"):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        remaining = cap - used
        if remaining <= 0:
            logs[path.name] = "\n...(log truncated: response log cap reached)"
            continue
        if len(data) > remaining:
            logs[path.name] = (data[:remaining].decode("utf-8", errors="replace")
                               + "\n...(log truncated at response cap)")
            used = cap
        else:
            logs[path.name] = data.decode("utf-8", errors="replace")
            used += len(data)
    return logs


def _collect_artifacts(base: Path,
                       cap: int | None = None) -> tuple[dict[str, bytes], str | None]:
    """Packrat blobs for a failed request, capped at 50 MB by default."""
    budget = ARTIFACT_CAP_BYTES if cap is None else max(0, int(cap))
    entries: list[tuple[str, Path]] = []
    request_path = base / "request.json"
    if request_path.is_file():
        entries.append(("request.json", request_path))
    result_dir = base / "result"
    if result_dir.is_dir():
        for path in sorted(result_dir.iterdir()):
            if path.is_file():
                entries.append((f"result/{path.name}", path))
    blobs: dict[str, bytes] = {}
    used = 0
    note: str | None = None
    for name, path in entries:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        remaining = budget - used
        if remaining <= 0:
            note = f"artifacts truncated at {budget} bytes; omitted {name}"
            break
        if size > remaining:
            try:
                with open(path, "rb") as handle:
                    blobs[name] = handle.read(remaining)
            except OSError:
                continue
            used = budget
            note = f"artifacts truncated at {budget} bytes in {name}"
            break
        try:
            data = path.read_bytes()
        except OSError:
            continue
        blobs[name] = data
        used += len(data)
    return blobs, note


def _handle_work(data: dict, blobs: dict[str, bytes], *, backends=None,
                 cancel: CancelToken | None = None, temp_dir: str | Path | None = None,
                 clock=None) -> tuple[dict, dict[str, bytes]]:
    """Run one pushed request and build its result message and blobs."""
    if clock is None:
        clock = time.monotonic
    request_id = str(data.get("request_id", ""))
    request_doc = data.get("request")
    if not isinstance(request_doc, dict):
        return {"request_id": request_id, "status": "failed",
                "error": "the work message carried no request document"}, {}
    run_root = str(data.get("run_root") or "")
    started = clock()
    try:
        base = Path(tempfile.mkdtemp(prefix="longhaul-pilot-",
                                     dir=_temp_parent(temp_dir)))
        base.chmod(0o700)
    except OSError as error:
        return {"request_id": request_id, "status": "failed",
                "error": f"cannot create the pilot staging directory: {error}"}, {}
    try:
        local_root = base / "root"
        local_root.mkdir(mode=0o700)
        try:
            for name, content in blobs.items():
                target = local_root / _safe_relative(name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                if run_root and b"\0" not in content:
                    text = content.decode("latin-1")
                    relocated = relocate_text(
                        text, old_root=run_root, new_root=local_root,
                        base=target.parent)
                    if relocated != text:
                        target.write_bytes(relocated.encode("latin-1"))
        except (OSError, ValueError) as error:
            return {"request_id": request_id, "status": "failed",
                    "error": f"cannot stage the request payload: {error}"}, {}
        local_request, original_hashes = _relocate_request(
            request_doc, run_root, local_root)
        request_path = base / "request.json"
        request_path.write_text(json.dumps(local_request, indent=2))
        response_path = base / "response.json"
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stderr(_Tee(sys.stderr, buffer)):
                code = run_request(request_path, response_path,
                                   backends=backends, cancel=cancel)
        except BaseException as error:  # noqa: BLE001 - reported in the response
            buffer.write(f"longhaul farm worker: {error}\n")
            code = 1
        runtime = max(0.0, clock() - started)
        if cancel is not None and cancel.cancelled:
            return {"request_id": request_id, "status": "cancelled",
                    "runtime_s": runtime}, {}
        if code == 0 and response_path.is_file():
            try:
                doc = json.loads(response_path.read_text())
            except (OSError, ValueError) as error:
                return {"request_id": request_id, "status": "failed",
                        "error": f"the farm worker wrote an unreadable response: {error}",
                        "runtime_s": runtime}, {}
            if not isinstance(doc, dict):
                return {"request_id": request_id, "status": "failed",
                        "error": "the farm worker wrote a non-object response",
                        "runtime_s": runtime}, {}
            _restore_deck_hashes(doc, original_hashes)
            return {
                "request_id": request_id, "status": "ok", "response": doc,
                "logs": _collect_small_logs(base / "result"),
                "runtime_s": runtime, "host": socket.gethostname(),
            }, {}
        message = buffer.getvalue().strip()
        if not message:
            message = f"the farm worker exited with status {code}"
        artifacts, note = _collect_artifacts(base)
        result = {
            "request_id": request_id, "status": "failed", "error": message,
            "host": socket.gethostname(), "runtime_s": runtime,
        }
        if note:
            result["artifacts_truncated"] = note
        return result, artifacts
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _parse_tcp(text: str) -> tuple[str, int] | None:
    host, separator, port_text = text.rpartition(":")
    if not separator:
        return None
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_text)
    except ValueError:
        return None
    if not host or not 0 < port < 65536:
        return None
    return host, port


def _read_secret(value: str | bytes | None) -> tuple[bytes | None, str]:
    """The pilot secret from an explicit value or LONGHAUL_PILOT_SECRET (hex)."""
    if isinstance(value, bytes):
        secret = value
    else:
        text = value if value is not None else os.environ.get(PILOT_SECRET_ENV)
        if not text:
            return None, f"{PILOT_SECRET_ENV} missing"
        try:
            secret = bytes.fromhex(text.strip())
        except ValueError:
            return None, f"{PILOT_SECRET_ENV} is not hex"
    if not secret:
        return None, f"{PILOT_SECRET_ENV} is empty"
    return secret, ""


def _read_endpoint(pool_dir: Path | None, *, tcp: str | None = None,
                   nonce: str | None = None,
                   secret: str | bytes | None = None
                   ) -> tuple[dict | None, str]:
    """The endpoint from argv/env, else <pool>/endpoint.json + <pool>/secret."""
    if tcp is not None or nonce is not None:
        if not tcp:
            return None, "--tcp missing"
        if not nonce:
            return None, "--nonce missing"
        address = _parse_tcp(tcp)
        if address is None:
            return None, f"malformed --tcp {tcp!r}"
        secret_bytes, reason = _read_secret(secret)
        if secret_bytes is None:
            return None, reason
        return {"host": address[0], "port": address[1], "nonce": nonce,
                "secret": secret_bytes}, ""
    if pool_dir is None:
        return None, "no pool directory"
    endpoint_path = pool_dir / ENDPOINT_NAME
    try:
        doc = json.loads(endpoint_path.read_text())
    except FileNotFoundError:
        return None, "endpoint.json missing"
    except (OSError, ValueError) as error:
        return None, f"endpoint.json unreadable: {error}"
    if not isinstance(doc, dict):
        return None, "endpoint.json is not an object"
    host = doc.get("host")
    port = doc.get("port")
    nonce = doc.get("nonce")
    if (not isinstance(host, str) or not host
            or isinstance(port, bool) or not isinstance(port, int)
            or not isinstance(nonce, str) or not nonce):
        return None, "endpoint.json is malformed"
    try:
        secret = (pool_dir / SECRET_NAME).read_bytes()
    except OSError as error:
        return None, f"secret unreadable: {error}"
    if not secret:
        return None, "secret is empty"
    return {"host": host, "port": port, "nonce": nonce, "secret": secret}, ""


def _connect_session(endpoint: dict, *, connect_timeout_s: float,
                     connect_attempts: int, sleep, clock) -> tuple[Channel | None, str]:
    attempts = max(1, int(connect_attempts))
    deadline = clock() + max(0.0, float(connect_timeout_s))
    reasons: list[str] = []
    for attempt in range(attempts):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        per_attempt = min(remaining, max(0.05, float(connect_timeout_s) / attempts))
        sock: socket.socket | None = None
        try:
            sock = socket.create_connection(
                (endpoint["host"], endpoint["port"]), timeout=per_attempt)
            sock.settimeout(None)
            handshake_timeout = max(0.05, min(remaining, 10.0))
            channel = client_handshake(
                sock, endpoint["secret"], endpoint["nonce"],
                timeout_s=handshake_timeout)
            return channel, ""
        except (OSError, ProtocolError, AuthenticationError, TimeoutError) as error:
            if isinstance(error, OSError):
                reasons.append(str(error) or type(error).__name__)
            else:
                reasons.append(f"{type(error).__name__}: {error}")
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        remaining = deadline - clock()
        if attempt < attempts - 1 and remaining > 0:
            sleep(min(0.25, remaining))
    if not reasons:
        reasons.append("connect timed out")
    return None, "; ".join(dict.fromkeys(reasons))


def _path_readable(path: str) -> bool:
    try:
        if os.path.isdir(path):
            os.listdir(path)
            return True
        with open(path, "rb") as handle:
            handle.read(1)
        return True
    except OSError:
        return False


def _run_network_session(channel: Channel, pool_dir: Path | None, pilot_id: str, *,
                         backends=None, clock=None,
                         temp_dir: str | Path | None = None,
                         idle_min: float | None = None) -> int:
    """Serve work messages on an authenticated connection until stopped/idle."""
    if clock is None:
        clock = time.monotonic
    inbox: queue.Queue = queue.Queue()
    lost = threading.Event()
    closing = threading.Event()
    state_lock = threading.Lock()
    state: dict[str, object] = {"reason": None}
    active: list[tuple[str, CancelToken] | None] = [None]
    last_recv = [clock()]
    checked_collateral: set[str] = set()
    collateral_lock = threading.Lock()

    def mark_lost(reason: str) -> None:
        if state.get("reason") is None:
            state["reason"] = reason
        lost.set()
        with state_lock:
            current = active[0]
        if current is not None:
            current[1].cancel()
        inbox.put(None)
        closing.set()

    def check_collateral(paths) -> None:
        if not isinstance(paths, (list, tuple)):
            return
        unreadable: list[str] = []
        with collateral_lock:
            for item in paths:
                if not isinstance(item, str) or item in checked_collateral:
                    continue
                checked_collateral.add(item)
                if not _path_readable(item):
                    unreadable.append(item)
        if unreadable:
            try:
                channel.send_message("collateral", {"unreadable": unreadable})
            except OSError:
                mark_lost("connection lost while reporting unreadable collateral")

    def reader() -> None:
        while not closing.is_set():
            def should_stop() -> bool:
                if closing.is_set():
                    return True
                if clock() - last_recv[0] >= HEARTBEAT_TIMEOUT_S:
                    mark_lost("no heartbeat from the session for "
                              f"{HEARTBEAT_TIMEOUT_S:g} s")
                    return True
                return False

            try:
                message = channel.recv_message(stop=should_stop)
            except (EOFError, OSError, ProtocolError, ReplayError) as error:
                if not closing.is_set():
                    mark_lost(f"connection lost: {error}")
                break
            if message is None:
                if not closing.is_set():
                    mark_lost("no heartbeat from the session for "
                              f"{HEARTBEAT_TIMEOUT_S:g} s")
                break
            last_recv[0] = clock()
            kind = message.type
            if kind == "work":
                inbox.put(message)
            elif kind == "hello_ack":
                check_collateral(message.data.get("collateral", []))
            elif kind == "collateral":
                check_collateral(message.data.get("paths", []))
            elif kind == "cancel":
                request_id = message.data.get("request_id")
                with state_lock:
                    current = active[0]
                if current is not None and current[0] == request_id:
                    current[1].cancel()
            elif kind == "stop":
                mark_lost("stop requested")
                return
            elif kind == "ping":
                try:
                    channel.send_message("pong", {"id": message.data.get("id")})
                except OSError:
                    mark_lost("connection lost while answering ping")
                    return
            # heartbeat and unknown message types only refresh the timer.
        closing.set()

    heartbeat_stop = threading.Event()

    def heartbeat_sender() -> None:
        while not heartbeat_stop.wait(PILOT_HEARTBEAT_S):
            if closing.is_set():
                return
            try:
                channel.send_message("heartbeat", {})
            except OSError as error:
                mark_lost(f"heartbeat send failed: {error}")
                return

    try:
        channel.send_message("hello", {
            "pilot": pilot_id,
            "pilot_id": pilot_id,
            "job_id": os.environ.get("LSB_JOBID", ""),
            "host": socket.gethostname(),
            "cpus": os.cpu_count() or 1,
            "pid": os.getpid(),
        })
    except OSError as error:
        channel.close()
        print(f"longhaul farm pilot: cannot say hello: {error}", file=sys.stderr)
        return 0
    reader_thread = threading.Thread(
        target=reader, daemon=True, name=f"pilot-reader-{pilot_id}")
    heartbeat_thread = threading.Thread(
        target=heartbeat_sender, daemon=True, name=f"pilot-socket-heartbeat-{pilot_id}")
    reader_thread.start()
    heartbeat_thread.start()
    idle_timeout_s = _read_idle_min(pool_dir, idle_min) * 60.0
    last_active = clock()
    try:
        while not lost.is_set() and not closing.is_set():
            try:
                message = inbox.get(timeout=0.2)
            except queue.Empty:
                if idle_timeout_s >= 0 and clock() - last_active >= idle_timeout_s:
                    try:
                        channel.send_message("bye", {"reason": "idle"})
                    except OSError:
                        pass
                    break
                continue
            if message is None:
                break
            if message.type != "work":
                continue
            data = message.data
            request_id = str(data.get("request_id", ""))
            check_collateral(data.get("collateral", []))
            token = CancelToken()
            with state_lock:
                active[0] = (request_id, token)
            try:
                result, blobs = _handle_work(
                    data, message.blobs, backends=backends, cancel=token,
                    temp_dir=temp_dir, clock=clock)
            except BaseException as error:  # noqa: BLE001 - reported to the session
                result = {"request_id": request_id, "status": "failed",
                          "error": f"pilot internal error: {error}"}
                blobs = {}
            with state_lock:
                active[0] = None
            last_active = clock()
            if lost.is_set() or closing.is_set():
                break
            result.setdefault("pilot_id", pilot_id)
            try:
                channel.send_message("result", result, blobs)
            except OSError as error:
                mark_lost(f"connection lost while sending a result: {error}")
                break
        return 0
    finally:
        closing.set()
        with state_lock:
            current = active[0]
        if current is not None:
            current[1].cancel()
        heartbeat_stop.set()
        try:
            channel.close()
        except OSError:
            pass
        reader_thread.join(timeout=1.0)
        heartbeat_thread.join(timeout=1.0)


# ---------------------------------------------------------------------------
# File-queue fallback
# ---------------------------------------------------------------------------


def _resolve(path_text: str, pool_dir: Path) -> Path:
    path = Path(path_text)
    return path if path.is_absolute() else pool_dir / path


def _read_pointer(claimed: Path, pool_dir: Path
                  ) -> tuple[str, Path, Path, str, float | None, float]:
    """(id, request path, response path, key, queued_at, seq) from a claim."""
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
    seq = doc.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, (int, float)):
        seq = 0.0
    return request_id, Path(request), Path(response), key, queued_at, float(seq)


def _request_key(request_path: Path, fallback: str) -> str:
    if fallback:
        return fallback
    try:
        doc = json.loads(request_path.read_text())
        key = doc.get("key") if isinstance(doc, dict) else None
        return key if isinstance(key, str) else ""
    except (OSError, ValueError):
        return ""


def _write_cancelled(response_path: Path, key: str) -> None:
    _write_atomic(response_path, json.dumps({
        "version": RESPONSE_VERSION, "key": key, "cancelled": True,
        "host": socket.gethostname()}))


def _write_failed(response_path: Path, key: str, message: str) -> None:
    _write_atomic(response_path, json.dumps({
        "version": RESPONSE_VERSION, "key": key, "failed": True,
        "error": message, "host": socket.gethostname()}))


def _claim_oldest(pool_dir: Path, pilot_dir: Path) -> Path | None:
    """Claim the oldest queued pointer, re-opening the queue directory each poll.

    Ordering comes from the session's sequence number in the pointer JSON,
    never from file times (the pool can live on a slow NFS mount).
    """
    queue_dir = pool_dir / "queue"
    try:
        names = os.listdir(queue_dir)
    except OSError:
        return None
    ordered: list[tuple[float, str, Path]] = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = queue_dir / name
        seq = 0.0
        try:
            doc = json.loads(path.read_text())
            raw = doc.get("seq") if isinstance(doc, dict) else None
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                seq = float(raw)
        except (OSError, ValueError):
            pass
        ordered.append((seq, name, path))
    ordered.sort(key=lambda item: (item[0], item[1]))
    for _seq, _name, path in ordered:
        target = pilot_dir / path.name
        try:
            os.rename(path, target)
        except OSError:
            continue  # another pilot claimed it first, or it vanished
        return target
    return None


def _process_file_claim(pool_dir: Path, pilot_id: str, claimed: Path, *,
                        backends=None, session_watch: CounterWatch | None = None,
                        clock=None) -> None:
    """Run one claimed file request and publish its final response."""
    if clock is None:
        clock = time.monotonic
    request_id = claimed.stem
    response_path: Path | None = None
    request_path: Path | None = None
    key = ""
    queued_at: float | None = None
    try:
        request_id, request_path, response_path, key, queued_at, _seq = _read_pointer(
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
    watch = session_watch if session_watch is not None else CounterWatch(
        pool_dir / "session.heartbeat", timeout_s=SESSION_HEARTBEAT_STALE_S,
        clock=clock, missing_is_stale=True)

    def monitor() -> None:
        while not monitor_stop.is_set():
            if cancel_path.exists() or stop_file.exists() or watch.poll():
                token.cancel()
                return
            monitor_stop.wait(CANCEL_POLL_S)

    if (cancel_path.exists() or stop_file.exists() or watch.poll()):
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
            wait_s = (max(0.0, claim_time - queued_at)
                      if queued_at is not None else 0.0)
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


def _session_exit_reason(pool_dir: Path, session_watch: CounterWatch) -> str | None:
    if (pool_dir / "stop").exists():
        return "stop"
    if session_watch.poll():
        return "session heartbeat stale"
    return None


def _run_file_pilot(pool_dir: Path, pilot_id: str, *, reason: str, backends=None,
                    clock=None, sleep=None,
                    idle_min: float | None = None) -> int:
    if clock is None:
        clock = time.monotonic
    if sleep is None:
        sleep = time.sleep
    pilot_dir = pool_dir / "claimed" / pilot_id
    pilot_dir.mkdir(parents=True, exist_ok=True)
    try:
        pilot_dir.chmod(0o700)
    except OSError:
        pass
    heartbeat = _CounterHeartbeat(pilot_dir / "heartbeat")
    heartbeat.start()
    marker = _write_fallback_marker(pool_dir, pilot_id, reason)
    print(f"longhaul farm pilot: TCP unavailable ({reason}); using the file queue",
          file=sys.stderr)
    session_watch = CounterWatch(
        pool_dir / "session.heartbeat", timeout_s=SESSION_HEARTBEAT_STALE_S,
        clock=clock, missing_is_stale=True)
    idle_timeout_s = _read_idle_min(pool_dir, idle_min) * 60.0
    last_active = clock()
    try:
        while True:
            if _session_exit_reason(pool_dir, session_watch) is not None:
                break
            claimed = _claim_oldest(pool_dir, pilot_dir)
            if claimed is not None:
                _process_file_claim(
                    pool_dir, pilot_id, claimed, backends=backends,
                    session_watch=CounterWatch(
                        pool_dir / "session.heartbeat",
                        timeout_s=SESSION_HEARTBEAT_STALE_S,
                        clock=clock, missing_is_stale=True),
                    clock=clock)
                last_active = clock()
                continue
            waited = clock() - last_active
            if waited >= idle_timeout_s:
                break
            sleep(min(CLAIM_POLL_S, max(0.0, idle_timeout_s - waited)))
    finally:
        heartbeat.stop()
        try:
            (pilot_dir / "heartbeat").unlink(missing_ok=True)
        except OSError:
            pass
        marker.unlink(missing_ok=True)
        try:
            pilot_dir.rmdir()
        except OSError:
            pass
    return 0


def run_pilot(pool_dir: Path | str | None = None, *, backends=None,
              pilot_id: str | None = None, clock=None, sleep=None,
              connect_timeout_s: float | None = None,
              connect_attempts: int | None = None,
              temp_dir: str | Path | None = None,
              tcp: str | None = None, nonce: str | None = None,
              secret: str | bytes | None = None,
              idle_min: float | None = None) -> int:
    """Serve requests over TCP, or the robust file queue when unreachable.

    TCP endpoint and secret can come from arguments/environment (an inline
    scheduler submission); without them they are read from `pool_dir`, which
    the file queue needs on a shared filesystem.
    """
    if clock is None:
        clock = time.monotonic
    if sleep is None:
        sleep = time.sleep
    if connect_timeout_s is None:
        connect_timeout_s = PILOT_CONNECT_TIMEOUT_S
    if connect_attempts is None:
        connect_attempts = PILOT_CONNECT_ATTEMPTS
    pool_dir = Path(pool_dir) if pool_dir is not None else None
    pilot_id = pilot_id or _pilot_id()
    endpoint, reason = _read_endpoint(
        pool_dir, tcp=tcp, nonce=nonce, secret=secret)
    if endpoint is not None:
        channel, connect_reason = _connect_session(
            endpoint, connect_timeout_s=connect_timeout_s,
            connect_attempts=connect_attempts, sleep=sleep, clock=clock)
        if channel is not None:
            return _run_network_session(
                channel, pool_dir, pilot_id, backends=backends, clock=clock,
                temp_dir=temp_dir, idle_min=idle_min)
        reason = f"TCP connect/authenticate failed: {connect_reason}"
    if pool_dir is None:
        print(f"longhaul farm pilot: {reason}; no pool directory for the "
              "file-queue fallback", file=sys.stderr)
        return 1
    return _run_file_pilot(
        pool_dir, pilot_id, reason=reason, backends=backends, clock=clock,
        sleep=sleep, idle_min=idle_min)


_USAGE = ("usage: python -m longhaul.farm_pilot [POOL_DIR] "
          "[--pool-dir DIR] [--tcp HOST:PORT --nonce NONCE] "
          "[--idle-min MINUTES]")


def _parse_idle_min(text: str) -> float:
    value = float(text)
    if not (value >= 0.0 and value != float("inf")):
        raise ValueError(text)
    return value


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    pool_dir: Path | None = None
    tcp: str | None = None
    nonce: str | None = None
    idle_min: float | None = None
    position = 0
    while position < len(args):
        arg = args[position]
        if arg in ("-h", "--help"):
            print(_USAGE, file=sys.stderr)
            return 0
        if arg in ("--pool-dir", "--tcp", "--nonce", "--idle-min"):
            if position + 1 >= len(args):
                print(f"{arg} needs a value\n{_USAGE}", file=sys.stderr)
                return 2
            value = args[position + 1]
            position += 2
            if arg == "--pool-dir":
                if pool_dir is not None:
                    print(f"pool directory given twice\n{_USAGE}", file=sys.stderr)
                    return 2
                pool_dir = Path(value)
            elif arg == "--tcp":
                tcp = value
            elif arg == "--nonce":
                nonce = value
            else:
                try:
                    idle_min = _parse_idle_min(value)
                except ValueError:
                    print(f"invalid --idle-min {value!r}\n{_USAGE}",
                          file=sys.stderr)
                    return 2
            continue
        if arg.startswith("-"):
            print(f"unknown option {arg}\n{_USAGE}", file=sys.stderr)
            return 2
        if pool_dir is not None:
            print(f"pool directory given twice\n{_USAGE}", file=sys.stderr)
            return 2
        pool_dir = Path(arg)
        position += 1
    if pool_dir is None and tcp is None:
        print(_USAGE, file=sys.stderr)
        return 2
    if (tcp is None) != (nonce is None):
        print(f"--tcp and --nonce go together\n{_USAGE}", file=sys.stderr)
        return 2
    return run_pilot(pool_dir, tcp=tcp, nonce=nonce, idle_min=idle_min)


if __name__ == "__main__":
    raise SystemExit(main())

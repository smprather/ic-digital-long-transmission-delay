"""Run ngspice on a deck, check its measurements and retry with a longer stop time."""

import dataclasses
import hashlib
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import weakref
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN
from longhaul.deck import Deck
from longhaul.errors import Cancelled, ConfigError, MeasurementMissing, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.measure import check_measurements

_MEASURE = re.compile(r"^\s*(\w+)\s*=\s*(\S+)", re.I | re.M)
# Per-deck timeout defaults to spice.deck_timeout_min; see config.py.
# A tool that never answers `--version` must not hold startup open forever.
IDENTITY_TIMEOUT_S = 60.0
# How much of a tool's own complaint an error message carries.
STDERR_EXCERPT_CHARS = 2000


class CancelToken:
    """Cancels the ngspice processes it tracks, and wakes waiters at once.

    A token registers itself weakly with its parent, so cancelling an
    ancestor sets every live descendant's event (and, through them, their
    own descendants') without the parent keeping children alive.
    """

    def __init__(self, parent: "CancelToken | None" = None) -> None:
        self._parent = parent
        self._lock = threading.Lock()
        self._cancelled = False
        self._event = threading.Event()
        self._procs: set[subprocess.Popen] = set()
        self._children: weakref.WeakSet[CancelToken] = weakref.WeakSet()
        if parent is not None:
            with parent._lock:
                parent._children.add(self)
                parent_cancelled = parent._cancelled
            if parent_cancelled or self.cancelled:
                self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled or (self._parent is not None and self._parent.cancelled)

    def wait(self, timeout: float | None = None) -> bool:
        """Wait until this token (or an ancestor) is cancelled.

        Returns True immediately when already cancelled, and wakes at once
        when an ancestor cancels; False when `timeout` expires first.
        """
        if self.cancelled:
            return True
        return self._event.wait(timeout) or self.cancelled

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._event.set()
            procs = list(self._procs)
            children = list(self._children)
        for proc in procs:
            _kill(proc)
        for child in children:
            child._parent_cancelled()

    def _parent_cancelled(self) -> None:
        with self._lock:
            self._event.set()
            children = list(self._children)
        for child in children:
            child._parent_cancelled()

    def track(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.add(proc)
            cancelled = self._cancelled
        if self._parent is not None:
            self._parent.track(proc)
        if cancelled:
            _kill(proc)

    def untrack(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)
        if self._parent is not None:
            self._parent.untrack(proc)


def raise_if_cancelled(cancel: CancelToken | None) -> None:
    """The check every phase boundary makes before it starts the next tool."""
    if cancel is not None and cancel.cancelled:
        raise Cancelled("cancelled")


def _kill(proc: subprocess.Popen) -> None:
    """Kill the process's whole group: the wrapper script and whatever it started.

    A process that has already been reaped is skipped: its PID may have been
    reused, and killpg would then take an unrelated process group with it.
    """
    # Polling here reaps a wrapper that exited while its children still own
    # the output pipes. Leave the leader unreaped until the group is killed.
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@dataclass(frozen=True)
class ToolOutput:
    """What one bounded tool run produced."""

    code: int
    stdout: str
    stderr: str
    seconds: float


_child_nice_local = threading.local()


def _current_child_nice() -> int:
    stack = getattr(_child_nice_local, "stack", None)
    return stack[-1] if stack else 10


@contextmanager
def child_nice(level: int) -> Generator[None]:
    """Run the block with this thread's children niced to `level`.

    Thread-local and nestable: the innermost active level wins, and 10
    (today's level for every child) applies when no override is active.
    """
    stack = getattr(_child_nice_local, "stack", None)
    if stack is None:
        stack = []
        _child_nice_local.stack = stack
    stack.append(level)
    try:
        yield
    finally:
        stack.pop()


def _lower_priority(proc: subprocess.Popen) -> None:
    """Nice the child's whole process group to the thread's child level, best effort.

    The level is 10 unless a `child_nice` override is active on this thread
    (a compute slot enters one with its client's level). Called after `Popen`
    (never via `preexec_fn`, which is unsafe beside threads): on a small VM
    the scheduler then preempts ngspice, spectre or magic in favour of the
    GUI and window server instead of the other way round. A process already
    gone, or one we may not renice, is left alone.
    """
    if os.name != "posix" or not hasattr(os, "setpriority"):
        return
    try:
        pid = proc.pid
    except AttributeError:
        return
    if not isinstance(pid, int) or pid < 0:
        return
    level = _current_child_nice()
    try:
        os.setpriority(os.PRIO_PGRP, pid, level)
        return
    except (OSError, OverflowError, TypeError, ValueError):
        pass
    try:
        os.setpriority(os.PRIO_PROCESS, pid, level)
    except (OSError, OverflowError, TypeError, ValueError):
        pass


def _write_log(log: Path | None, stdout: str, stderr: str, *,
               argv: Sequence[str] | None = None, cwd: Path | None = None,
               code: int | None = None, seconds: float | None = None,
               cancelled: bool = False) -> None:
    """Write one tool run's output to `log`, headed by what ran and how it ended
    when the caller supplies that metadata."""
    if log is None:
        return
    header = ""
    if argv is not None:
        header += f"argv: {shlex.join([str(a) for a in argv])}\n"
    if cwd is not None:
        header += f"cwd: {cwd}\n"
    if code is not None:
        header += f"exit_code: {code}{' (cancelled)' if cancelled else ''}\n"
    if seconds is not None:
        header += f"elapsed_s: {seconds:.3f}\n"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"{header}--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n")


def _decode_output(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


def _log_tool_run(argv: Sequence[str], cwd: Path | None, log: Path | None,
                  tool: str, phase: str, code: int | None, seconds: float,
                  stdout: str, stderr: str, *,
                  cancel: CancelToken | None = None) -> None:
    """Packrat one finished tool run (headered log) and say so at VERBOSE.

    A tool we killed because `cancel` was cancelled reads as cancelled, not as
    the failure its kill status looks like."""
    cancelled = (cancel is not None and cancel.cancelled
                 and code is not None and code < 0)
    _write_log(log, stdout, stderr, argv=argv, cwd=cwd, code=code, seconds=seconds,
               cancelled=cancelled)
    logger("tool").verbose(
        "%s %s: %s %.3f s (stdout %d chars, stderr %d chars%s)",
        tool or (str(argv[0]) if argv else "?"), phase,
        "cancelled after" if cancelled else f"exit {code} in", seconds,
        len(stdout), len(stderr), f"; log {log}" if log is not None else "")


def stderr_excerpt(text: str, limit: int = STDERR_EXCERPT_CHARS) -> str:
    """The tail of `text`, trimmed to `limit` characters: enough of a tool's own
    complaint to act on, never a whole log inside an error message."""
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def tool_version(exe: str, tool: str, cancel: CancelToken | None = None,
                 args: Sequence[str] = ("--version",), *,
                 banner: re.Pattern[str] | None = None) -> str:
    """`exe <args>` (a version probe), as a typed failure when the tool cannot be
    started, exits non-zero or does not answer in time.

    An optional banner pattern selects the first matching line from stdout or
    stderr. Otherwise the probe uses stdout, falling back to stderr.

    A run token kills the identity subprocess like any other tool run, so a
    cancelled startup never leaves a version probe behind."""
    joined = " ".join(args)
    try:
        out = run_tool([exe, *args], timeout_s=IDENTITY_TIMEOUT_S, tool=tool,
                       phase=f"startup ({joined})", cancel=cancel)
    except Cancelled:
        raise
    except SimulationFailed as e:
        logger("tool").verbose("%s %s: probe failed: %s", tool, joined, e)
        raise ConfigError(str(e)) from None
    logger("tool").verbose("%s %s: exit %d in %.3f s stdout=%r stderr=%r",
                           tool, joined, out.code, out.seconds,
                           out.stdout.strip(), out.stderr.strip())
    if out.code != 0:
        raise ConfigError(f"{tool} {joined} exited with status {out.code}: "
                          f"{stderr_excerpt(out.stderr or out.stdout)}; "
                          f"check the {tool} installation on PATH")
    if banner is not None:
        for stream in (out.stdout, out.stderr):
            for line in stream.splitlines():
                line = line.strip()
                if banner.match(line):
                    return line
    return out.stdout.strip() or out.stderr.strip()


def run_tool(argv: Sequence[str], *, cwd: Path | None = None,
             timeout_s: float | None = None, timeout_label: str | None = None,
             cancel: CancelToken | None = None,
             tool: str = "", phase: str = "", log: Path | None = None,
             env: Mapping[str, str] | None = None) -> ToolOutput:
    """Run one external tool with a deadline and a cancel token.

    Returns its exit code and captured output; `log` receives both streams —
    under an argv/cwd/exit-code/elapsed header — whether the run succeeded,
    timed out or was cancelled. The whole process group dies with the deadline
    or the token and is reaped before the typed error is raised.
    """
    raise_if_cancelled(cancel)
    start = time.monotonic()
    # Its own session, so a deadline or a cancel can kill whatever the tool started.
    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True,
                                env=dict(env) if env is not None else None)
    except OSError as e:
        _log_tool_run(argv, cwd, log, tool, phase, None, time.monotonic() - start,
                      "", str(e))
        raise ConfigError(f"cannot start {tool or argv[0]}: {e}") from None
    _lower_priority(proc)
    if cancel is not None:
        cancel.track(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill(proc)
        try:
            stdout, stderr = proc.communicate(timeout=0.5)
        except subprocess.TimeoutExpired as e:
            # A descendant that escaped the session can still own a pipe.
            stdout = _decode_output(e.stdout)
            stderr = _decode_output(e.stderr)
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except (OSError, ValueError):
                    pass
            proc.wait()
        _log_tool_run(argv, cwd, log, tool, phase, proc.returncode,
                      time.monotonic() - start, stdout, stderr)
        after = timeout_label if timeout_label is not None else f"{timeout_s:g} s"
        raise SimulationFailed(
            f"{tool or argv[0]} timed out after {after} during {phase}"
            + (f"; log {log}" if log is not None else "")) from None
    except BaseException:
        # Cancelled (or interrupted) mid-run: kill and reap, then packrat
        # whatever the pipes already hold before the error propagates, so an
        # interrupted run never loses its captured output.
        stdout = stderr = ""
        _kill(proc)
        try:
            stdout, stderr = proc.communicate(timeout=0.5)
        except subprocess.TimeoutExpired as e:
            stdout = _decode_output(e.stdout)
            stderr = _decode_output(e.stderr)
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except (OSError, ValueError):
                    pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        except (OSError, ValueError):
            try:
                proc.wait(timeout=0.5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        _log_tool_run(argv, cwd, log, tool, phase, proc.returncode,
                      time.monotonic() - start, stdout, stderr, cancel=cancel)
        raise
    finally:
        if cancel is not None:
            cancel.untrack(proc)
    elapsed = time.monotonic() - start
    _log_tool_run(argv, cwd, log, tool, phase, proc.returncode, elapsed, stdout, stderr,
                  cancel=cancel)
    if cancel is not None and cancel.cancelled:
        raise Cancelled("cancelled", [log] if log is not None else None)
    return ToolOutput(proc.returncode, stdout, stderr, elapsed)


@dataclass(frozen=True)
class RunOutput:
    values: dict[str, float]
    stdout: str
    seconds: float
    runs: int = 1


def parse_measurements(stdout: str, names: Sequence[str],
                       optional: Sequence[str] = ()) -> dict[str, float]:
    """The named measurements in ngspice's output.

    Raises MeasurementMissing if any required name is missing or not finite, and
    SimulationFailed if a transition time (`tr_*`) is not positive. Names in
    `optional` may be absent and are then left out.
    """
    found: dict[str, float] = {}
    for m in _MEASURE.finditer(stdout):
        try:
            value = float(m.group(2))
        except ValueError:
            continue
        if math.isfinite(value):
            found[m.group(1).lower()] = value
    return check_measurements(found, names, optional)


def run_deck(deck: Deck, workdir: Path, cancel: CancelToken | None,
             simulator_args: Sequence[str] = (),
             deck_timeout_min: float = DEFAULT_DECK_TIMEOUT_MIN) -> RunOutput:
    """Run `ngspice -b [simulator_args...] <edge>.sp` in `workdir`; output goes to `<edge>.log`.

    `deck_timeout_min` is the per-deck timeout in minutes; 0 means no timeout.
    """
    sp, log = workdir / f"{deck.edge}.sp", workdir / f"{deck.edge}.log"
    sp.write_text(deck.text)
    raise_if_cancelled(cancel)
    extra = tuple(simulator_args)
    log_it = logger("ngspice")
    log_it.verbose("%s: simulator start, tstop %.4g ns, step %s ps%s",
                   deck.edge, deck.tstop_s * 1e9,
                   "auto" if deck.tran_step_ps is None else f"{deck.tran_step_ps:.3g}",
                   f", args {shlex.join(extra)}" if extra else "")
    phase = f"the {deck.edge} deck"
    timeout_s = deck_timeout_min * 60.0 if deck_timeout_min > 0 else None
    timeout_label = (f"{deck_timeout_min:g} min (spice.deck_timeout_min; 0 = no limit)"
                     if timeout_s is not None else None)
    try:
        out = run_tool(["ngspice", "-b", *extra, sp.name], cwd=workdir, timeout_s=timeout_s,
                       timeout_label=timeout_label,
                       cancel=cancel, tool="ngspice", phase=phase, log=log)
    except SimulationFailed as e:
        if isinstance(e, Cancelled):
            raise
        raise type(e)(str(e), [log]) from None
    log_it.verbose("%s: simulator exit %d in %.2f s", deck.edge, out.code, out.seconds)
    text = out.stdout + out.stderr
    if out.code != 0:
        excerpt = stderr_excerpt(out.stderr or out.stdout)
        raise SimulationFailed(f"ngspice exited with status {out.code} in {phase}; "
                               f"log {log}" + (f"; stderr: {excerpt}" if excerpt else ""),
                               [log])
    try:
        values = parse_measurements(text, deck.names, deck.optional)
    except SimulationFailed as e:
        raise type(e)(str(e), [log]) from None
    return RunOutput(values, text, out.seconds)


def snapshot_attempt(workdir: Path, edge: str, attempt: int) -> None:
    """Keep one failed attempt's deck and logs as `<edge>.attempt<N>.*` beside
    the live files the next attempt is about to overwrite."""
    for suffix in ("sp", "log", "spectre.log"):
        source = workdir / f"{edge}.{suffix}"
        if source.is_file():
            shutil.copy2(source, workdir / f"{edge}.attempt{attempt}.{suffix}")


def run_with_retry(make_deck: Callable[[float | None], Deck], workdir: Path,
                   cancel: CancelToken | None, retries: int = 6,
                   deck_timeout_min: float = DEFAULT_DECK_TIMEOUT_MIN) -> tuple[Deck, RunOutput]:
    """Run the deck. While measurements are missing, rebuild it with twice the stop time, up
    to `retries` times (64x the estimate by default). Any other failure is raised at once."""
    import inspect

    deck = make_deck(None)
    for attempt in range(retries + 1):
        try:
            try:
                parameters = inspect.signature(run_deck).parameters
            except (TypeError, ValueError):
                parameters = {}
            accepts_timeout = (
                "deck_timeout_min" in parameters
                or any(p.kind is inspect.Parameter.VAR_KEYWORD
                       for p in parameters.values()))
            if accepts_timeout:
                out = run_deck(deck, workdir, cancel,
                               deck_timeout_min=deck_timeout_min)
            else:
                out = run_deck(deck, workdir, cancel)
        except MeasurementMissing as e:
            logger("ngspice").info("%s: a measurement is missing; retry %d with tstop %.4g ns",
                                   deck.edge, attempt + 1, deck.tstop_s * 2e9)
            if attempt == retries:
                raise MeasurementMissing(
                    f"{e} after {attempt + 1} runs, last stop time {deck.tstop_s:.3g} s",
                    e.log_paths) from None
            snapshot_attempt(workdir, deck.edge, attempt)
            deck = make_deck(deck.tstop_s * 2)
        else:
            return deck, dataclasses.replace(out, runs=attempt + 1)
    raise AssertionError("unreachable")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _spinit(exe_path: Path) -> Path | None:
    """The spinit ngspice reads: $SPICE_LIB_DIR/scripts/spinit when that is set, otherwise
    the one in the share directory beside the executable's bin directory."""
    candidates = []
    if os.environ.get("SPICE_LIB_DIR"):
        candidates.append(Path(os.environ["SPICE_LIB_DIR"]) / "scripts/spinit")
    for exe in (exe_path, exe_path.resolve()):
        candidates.append(exe.parent.parent / "share/ngspice/scripts/spinit")
    return next((p for p in candidates if p.is_file()), None)


def ngspice_identity(cancel: CancelToken | None = None) -> str:
    """`ngspice --version`, the sha256 of the PATH executable and, for a shell wrapper, of
    the `ngspice.bin` beside it, plus the sha256 of the spinit and of `~/.spiceinit` when
    they exist (both run before every deck)."""
    exe = shutil.which("ngspice")
    if exe is None:
        raise ConfigError("ngspice is not on the PATH; install ngspice or add it to PATH")
    exe_path = Path(exe)
    parts = [tool_version(exe, "ngspice", cancel=cancel), f"sha256={_sha256(exe_path)}"]
    with open(exe_path, "rb") as f:
        wrapper = f.read(2) == b"#!"
    binary = exe_path.parent / "ngspice.bin"
    if wrapper and binary.is_file():
        parts.append(f"ngspice.bin sha256={_sha256(binary)}")
    spinit = _spinit(exe_path)
    if spinit is not None:
        parts.append(f"spinit {spinit} sha256={_sha256(spinit)}")
    spiceinit = Path.home() / ".spiceinit"
    if spiceinit.is_file():
        parts.append(f".spiceinit {spiceinit} sha256={_sha256(spiceinit)}")
    return "\n".join(parts)

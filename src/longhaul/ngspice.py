"""Run ngspice on a deck, check its measurements and retry with a longer stop time."""

import dataclasses
import hashlib
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from longhaul.deck import Deck
from longhaul.logging_setup import logger
from longhaul.errors import Cancelled, ConfigError, MeasurementMissing, SimulationFailed

_MEASURE = re.compile(r"^\s*(\w+)\s*=\s*(\S+)", re.I | re.M)


class CancelToken:
    """Cancels the ngspice processes it tracks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._procs: list[subprocess.Popen] = []

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            procs = list(self._procs)
        for proc in procs:
            _kill(proc)

    def track(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs = [p for p in self._procs if p.poll() is None]
            self._procs.append(proc)
            cancelled = self._cancelled
        if cancelled:
            _kill(proc)


def _kill(proc: subprocess.Popen) -> None:
    """Kill the process's whole group: the wrapper script and whatever it started.

    A process that has already been reaped is skipped: its PID may have been
    reused, and killpg would then take an unrelated process group with it.
    """
    if proc.returncode is not None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@dataclass(frozen=True)
class RunOutput:
    values: dict[str, float]
    stdout: str
    seconds: float
    runs: int = 1


def parse_measurements(stdout: str, names: Sequence[str]) -> dict[str, float]:
    """The named measurements in ngspice's output.

    Raises MeasurementMissing if any is missing or not finite, and SimulationFailed if a
    transition time (`tr_*`) is not positive.
    """
    found: dict[str, float] = {}
    for m in _MEASURE.finditer(stdout):
        try:
            value = float(m.group(2))
        except ValueError:
            continue
        if math.isfinite(value):
            found[m.group(1).lower()] = value
    missing = [n for n in names if n.lower() not in found]
    if missing:
        raise MeasurementMissing(f"measurement missing or not finite: {', '.join(missing)}")
    values = {n: found[n.lower()] for n in names}
    bad = [n for n, v in values.items() if n.lower().startswith("tr_") and not v > 0]
    if bad:
        raise SimulationFailed(f"transition time not positive: {', '.join(bad)}")
    return values


def run_deck(deck: Deck, workdir: Path, cancel: CancelToken | None) -> RunOutput:
    """Run `ngspice -b <edge>.sp` in `workdir`; the output goes to `<edge>.log`."""
    sp, log = workdir / f"{deck.edge}.sp", workdir / f"{deck.edge}.log"
    sp.write_text(deck.text)
    if cancel is not None and cancel.cancelled:
        raise Cancelled("cancelled")
    start = time.monotonic()
    log_it = logger("ngspice")
    log_it.verbose("%s: ngspice start, tstop %.4g ns, step %s ps",
                   deck.edge, deck.tstop_s * 1e9,
                   "auto" if deck.tran_step_ps is None else f"{deck.tran_step_ps:.3g}")
    with open(log, "w") as log_file:
        # Its own session, so a cancel can kill the whole process group.
        proc = subprocess.Popen(["ngspice", "-b", sp.name], cwd=workdir, stdin=subprocess.DEVNULL,
                                stdout=log_file, stderr=subprocess.STDOUT,
                                start_new_session=True)
        if cancel is not None:
            cancel.track(proc)
        code = proc.wait()
    seconds = time.monotonic() - start
    log_it.verbose("%s: ngspice exit %d in %.2f s", deck.edge, code, seconds)
    if cancel is not None and cancel.cancelled:
        raise Cancelled("cancelled", [log])
    text = log.read_text(errors="replace")
    if code != 0:
        raise SimulationFailed(f"ngspice exited with status {code}", [log])
    try:
        values = parse_measurements(text, deck.names)
    except SimulationFailed as e:
        raise type(e)(str(e), [log]) from None
    return RunOutput(values, text, seconds)


def run_with_retry(make_deck: Callable[[float | None], Deck], workdir: Path,
                   cancel: CancelToken | None, retries: int = 6) -> tuple[Deck, RunOutput]:
    """Run the deck. While measurements are missing, rebuild it with twice the stop time, up
    to `retries` times (64x the estimate by default). Any other failure is raised at once."""
    deck = make_deck(None)
    for attempt in range(retries + 1):
        try:
            out = run_deck(deck, workdir, cancel)
        except MeasurementMissing as e:
            logger("ngspice").info("%s: a measurement is missing; retry %d with tstop %.4g ns",
                                   deck.edge, attempt + 1, deck.tstop_s * 2e9)
            if attempt == retries:
                raise MeasurementMissing(
                    f"{e} after {attempt + 1} runs, last stop time {deck.tstop_s:.3g} s",
                    e.log_paths) from None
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


def ngspice_identity() -> str:
    """`ngspice --version`, the sha256 of the PATH executable and, for a shell wrapper, of
    the `ngspice.bin` beside it, plus the sha256 of the spinit and of `~/.spiceinit` when
    they exist (both run before every deck)."""
    exe = shutil.which("ngspice")
    if exe is None:
        raise ConfigError("ngspice is not on the PATH")
    exe_path = Path(exe)
    version = subprocess.run([exe, "--version"], capture_output=True, text=True, check=True)
    parts = [version.stdout.strip(), f"sha256={_sha256(exe_path)}"]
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

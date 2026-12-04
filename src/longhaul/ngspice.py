"""Run ngspice on a deck, check its measurements and retry with a longer stop time."""

import dataclasses
import hashlib
import math
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from longhaul.deck import Deck
from longhaul.errors import ConfigError, SimulationFailed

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
    try:
        proc.kill()
    except ProcessLookupError:
        pass


@dataclass(frozen=True)
class RunOutput:
    values: dict[str, float]
    stdout: str
    seconds: float
    runs: int = 1


def parse_measurements(stdout: str, names: Sequence[str]) -> dict[str, float]:
    """The named measurements in ngspice's output; raise if any is missing or not finite."""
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
        raise SimulationFailed(f"measurement missing or not finite: {', '.join(missing)}")
    return {n: found[n.lower()] for n in names}


def run_deck(deck: Deck, workdir: Path, cancel: CancelToken | None) -> RunOutput:
    """Run `ngspice -b <edge>.sp` in `workdir`; the output goes to `<edge>.log`."""
    sp, log = workdir / f"{deck.edge}.sp", workdir / f"{deck.edge}.log"
    sp.write_text(deck.text)
    if cancel is not None and cancel.cancelled:
        raise SimulationFailed("cancelled")
    start = time.monotonic()
    with open(log, "w") as log_file:
        proc = subprocess.Popen(["ngspice", "-b", sp.name], cwd=workdir, stdin=subprocess.DEVNULL,
                                stdout=log_file, stderr=subprocess.STDOUT)
        if cancel is not None:
            cancel.track(proc)
        code = proc.wait()
    seconds = time.monotonic() - start
    if cancel is not None and cancel.cancelled:
        raise SimulationFailed("cancelled", [log])
    text = log.read_text(errors="replace")
    if code != 0:
        raise SimulationFailed(f"ngspice exited with status {code}", [log])
    try:
        values = parse_measurements(text, deck.names)
    except SimulationFailed as e:
        raise SimulationFailed(str(e), [log]) from None
    return RunOutput(values, text, seconds)


def run_with_retry(make_deck: Callable[[float | None], Deck], workdir: Path,
                   cancel: CancelToken | None, retries: int = 3) -> tuple[Deck, RunOutput]:
    """Run the deck; after a failure rebuild it with twice the stop time, `retries` times."""
    deck = make_deck(None)
    for attempt in range(retries + 1):
        try:
            out = run_deck(deck, workdir, cancel)
        except SimulationFailed as e:
            if (cancel is not None and cancel.cancelled) or str(e) == "cancelled" \
                    or attempt == retries:
                raise
            deck = make_deck(deck.tstop_s * 2)
        else:
            return deck, dataclasses.replace(out, runs=attempt + 1)
    raise AssertionError("unreachable")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ngspice_identity() -> str:
    """`ngspice --version`, the sha256 of the PATH executable and, for a shell wrapper, of
    the `ngspice.bin` beside it."""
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
    return "\n".join(parts)

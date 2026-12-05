"""LPE cell netlists: extract a standard cell's full RC network with Magic, reorder
its ports to the schematic order, and cache the result per cell.

The PDK ships no LPE netlists, so they are made at runtime. The flow mirrors
`~/SG13CMOS5L-custom-cells/scripts/magic_lpe.tcl`; the port reorder mirrors
`fix_lpe.py`. Neither is a dependency: the Tcl is generated here.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from longhaul.errors import ConfigError
from longhaul.magic_cap import _tech_digest

# Bumped whenever the generated Tcl changes, so cached netlists cannot outlive
# the flow that made them.
LPE_SCRIPT_VERSION = "1"
LPE_TIMEOUT_S = 120.0

_DEVICE = re.compile(r"^\s*X\S+\s+.*?\s+(sg13_\w+)\s", re.I)
_ELEMENT = re.compile(r"^\s*([RC])\S*\s", re.I)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def lpe_key(cell: str, gds: Path, magicrc: Path, magic_id: str) -> str:
    """Cache key of one cell's LPE netlist: everything that can change it."""
    payload = {
        "cell": cell,
        "gds": _sha256_file(gds) if gds.is_file() else "missing",
        "magicrc": _tech_digest(magicrc),
        "magic_id": magic_id,
        "script": LPE_SCRIPT_VERSION,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def count_elements(text: str) -> tuple[int, int, tuple[str, ...]]:
    """(resistors, capacitors, sorted device model names) in a SPICE netlist."""
    resistors = capacitors = 0
    devices: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("*", ".")):
            continue
        element = _ELEMENT.match(stripped)
        if element:
            if element.group(1).upper() == "R":
                resistors += 1
            else:
                capacitors += 1
            continue
        device = _DEVICE.match(stripped)
        if device:
            devices.add(device.group(1).lower())
    return resistors, capacitors, tuple(sorted(devices))


def reorder_subckt_ports(text: str, cell: str, ports: Sequence[str]) -> str:
    """Rewrite the `.subckt <cell>` line to `ports` in order, extra ports last.

    Safe because the body refers to internal nets by name. Raises ConfigError
    when the subckt is absent or a required port is missing from it.
    """
    canonical = [p for p in ports]
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.lower().lstrip().startswith(".subckt"):
            tokens = line.split()
            if len(tokens) < 2 or tokens[1].lower() != cell.lower():
                continue
            present = tokens[2:]
            missing = [p for p in canonical if p not in present]
            if missing:
                raise ConfigError(
                    f"LPE netlist for {cell} is missing ports {missing}; it has {present}")
            extra = [p for p in present if p not in canonical]
            lines[i] = ".subckt " + " ".join([tokens[1], *canonical, *extra])
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    raise ConfigError(f"LPE netlist has no .subckt {cell}")


def _script(gds: Path, cell: str, out: Path) -> str:
    """The Magic Tcl, with the paths inlined so no environment is needed."""
    return "\n".join([
        f"gds read {gds}",
        f"load {cell}",
        "select top cell",
        "extresist threshold 0",
        "extresist minres 0",
        "extresist mindelay 0",
        "extract do local",
        "extract do capacitance",
        "extract do resistance",
        "extract all",
        "ext2spice extresist on",
        "ext2spice rthresh 0",
        "ext2spice cthresh 0",
        "ext2spice subcircuit top on",
        "ext2spice format ngspice",
        f"ext2spice -o {out}",
        "quit -noprompt",
    ]) + "\n"


def _run_magic(gds: Path, cell: str, magicrc: Path, timeout_s: float, log: Path) -> str:
    """Run the LPE flow, returning the raw netlist text.

    Magic's output goes to `log`, next to the cached netlist, so the log an
    error names still exists after the scratch directory is removed.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="longhaul-lpe-"))
    try:
        out = work / f"{cell}.spice"
        script = work / "lpe.tcl"
        script.write_text(_script(gds, cell, out))
        # Its own session, so a timeout can kill whatever the magic wrapper started.
        proc = subprocess.Popen(
            ["magic", "-dnull", "-noconsole", "-rcfile", str(magicrc), str(script)],
            cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
            log.write_text(f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n")
            raise ConfigError(
                f"LPE extraction of {cell} timed out after {timeout_s:g} s; "
                f"log {log}") from None
        log.write_text(f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n")
        if proc.returncode != 0 or not out.exists():
            raise ConfigError(
                f"LPE extraction of {cell} failed (exit {proc.returncode}); log {log}")
        return out.read_text()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _read_cached(netlist: Path, sidecar: Path) -> str | None:
    """The cached netlist text, or None when either file is missing or unreadable."""
    try:
        json.loads(sidecar.read_text())
        return netlist.read_text()
    except (OSError, ValueError):
        return None


def extract_cell_lpe(cell: str, gds: Path, magicrc: Path, cache_dir: Path, magic_id: str,
                     ports: Sequence[str],
                     timeout_s: float = LPE_TIMEOUT_S) -> Path:
    """Extract `cell` to `cache_dir/lpe/<key>.spice`, with ports reordered.

    A cache hit returns at once. Everything that changes the netlist is in the
    key, so a Magic upgrade or a script change invalidates it.
    """
    gds = Path(gds).expanduser()
    if not gds.is_file():
        raise ConfigError(f"LPE source GDS not found: {gds} (spice.lpe.gds)")
    key = lpe_key(cell, gds, magicrc, magic_id)
    netlist = cache_dir / "lpe" / f"{key}.spice"
    sidecar = cache_dir / "lpe" / f"{key}.json"
    cached = _read_cached(netlist, sidecar)
    if cached is not None:
        return netlist

    raw = _run_magic(gds, cell, Path(magicrc).expanduser(), timeout_s,
                     cache_dir / "lpe" / f"{key}.log")
    text = reorder_subckt_ports(raw, cell, ports)
    resistors, capacitors, devices = count_elements(text)
    _atomic_write(netlist, text)
    _atomic_write(sidecar, json.dumps({
        "cell": cell, "resistors": resistors, "capacitors": capacitors,
        "devices": list(devices), "script": LPE_SCRIPT_VERSION,
        "magic_id": magic_id, "timestamp": datetime.now(UTC).isoformat(),
    }, indent=2, sort_keys=True))
    return netlist

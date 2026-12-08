"""Wire capacitance per um, extracted at runtime with Magic."""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from longhaul.config import magic_path
from longhaul.errors import Cancelled, ConfigError, SimulationFailed

if TYPE_CHECKING:  # the deck's model imports this module, so the import must be deferred
    from longhaul.ngspice import CancelToken

LENGTHS_UM = (100, 200)
MAGIC_TIMEOUT_S = 60.0  # bounds a hung extraction
_SUFFIX_TO_FF = {"f": 1.0, "a": 1e-3, "p": 1e3, "": 1e15}
# ext2spice appends "**FLOATING" to the capacitors of a node that has only capacitive
# connections, which is every node of a wire with no coupling partner.
_CAP_LINE = re.compile(r"^C\d+\s+(\S+)\s+(\S+)\s+([-+0-9.eE]+)([fap]?)\s*(?:\*\*.*)?$")
# In the cache key: a parser fix must re-extract what the old parser misread.
# 2: "**FLOATING" capacitors are counted (version 1 read such a wire as 0 F/um).
PARSER_VERSION = 2
_RECORD_FIELDS = ("couple_af", "down_af", "up_af", "sub_af")


@dataclass(frozen=True)
class CapGeometry:
    layer: str
    width_um: float
    spacing_um: float
    below: str | None
    above: str | None
    variant: str


@dataclass(frozen=True)
class CapPerUm:
    couple_af: float
    down_af: float
    up_af: float
    sub_af: float

    @property
    def total_af(self) -> float:
        return self.couple_af + self.down_af + self.up_af + self.sub_af


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@functools.cache
def _cached_magic_version(exe: str) -> str:
    """The version probe without a run token; the token is never a cache key."""
    from longhaul.ngspice import tool_version

    return tool_version(exe, "magic")


def magic_identity(cancel=None) -> str:
    """The `magic --version` text plus the sha256 of the resolved executable.

    With a cancel token the version probe is uncached and cancellable: the token
    is not part of any identity cache key."""
    from longhaul.ngspice import tool_version

    exe = shutil.which("magic")
    if exe is None:
        raise ConfigError("magic is not on the PATH; install Magic or add it to PATH")
    version = (tool_version(exe, "magic", cancel=cancel) if cancel is not None
               else _cached_magic_version(exe))
    return f"{version} sha256={_sha256_file(Path(exe))}"


def reset_magic_identity() -> None:
    """Forget the cached, token-free version probe before a new logical run."""
    _cached_magic_version.cache_clear()


def technology_files(magicrc: Path) -> list[Path]:
    return [magicrc] + sorted(
        (p for p in magicrc.parent.iterdir() if p.suffix in (".tech", ".tcl")),
        key=lambda p: p.name,
    )


def _tech_digest(magicrc: Path) -> str:
    digest = hashlib.sha256()
    for path in technology_files(magicrc):
        digest.update(path.name.encode() + b"\0" + _sha256_file(path).encode() + b"\0")
    return digest.hexdigest()


def _read_cached(path: Path) -> CapPerUm | None:
    """The published record, or None when it is missing, malformed, incomplete
    or carries a value that is not a finite number. Such a record is a cache
    miss, never a silent zero or a NaN reaching the wire model."""
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or set(record) != set(_RECORD_FIELDS):
        return None
    values = {}
    for name in _RECORD_FIELDS:
        value = record[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value):
            return None
        values[name] = float(value)
    return CapPerUm(**values)


def _rounded(geom: CapGeometry) -> CapGeometry:
    return CapGeometry(geom.layer, round(geom.width_um, 3), round(geom.spacing_um, 3),
                       geom.below, geom.above, geom.variant)


def _cache_key(geom: CapGeometry, magicrc: Path, style: str, magic_id: str) -> str:
    payload = {"geometry": asdict(geom), "style": style, "magic_id": magic_id,
               "tech": _tech_digest(magicrc), "parser": PARSER_VERSION}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _script(geom: CapGeometry, length_um: int, style: str) -> str:
    w, s, layer = geom.width_um, geom.spacing_um, geom.layer
    lines = ["drc off", "load capt -silent"]

    def rect(x0: float, y0: float, x1: float, y1: float, lyr: str) -> None:
        lines.append(f"box {x0:.4f}um {y0:.4f}um {x1:.4f}um {y1:.4f}um; paint {lyr}")

    def label(x0: float, y0: float, x1: float, y1: float, name: str, lyr: str) -> None:
        lines.append(f"box {x0:.4f}um {y0:.4f}um {x1:.4f}um {y1:.4f}um; label {name} c {lyr}")

    wires = [("sig", 0.0, w), ("nl", -s - w, -s), ("nr", w + s, 2 * w + s)]
    for name, x0, x1 in wires:
        rect(x0, 0, x1, length_um, layer)
        label(x0, 0, x1, length_um, name, layer)
    for name, lyr in (("gp", geom.below), ("op", geom.above)):
        if lyr is not None:
            rect(-20 - s - w, -20, 20 + 2 * w + s, length_um + 20, lyr)
            label(-20, -20, -19, -19, name, lyr)
    lines += ["save capt", f"extract style {style}({geom.variant})", "extract all",
              "ext2spice cthresh 0", "ext2spice rthresh 0", "ext2spice", "quit -noprompt"]
    return "\n".join(lines) + "\n"


def _parse_spice(text: str) -> dict[str, float]:
    """Sum the capacitance in fF from `sig` to each other node.

    A wire always has capacitance to something, so a netlist with no capacitor on
    `sig` is an error (ValueError), never a zero."""
    buckets = {"couple": 0.0, "down": 0.0, "up": 0.0, "sub": 0.0}
    found = False
    for line in text.splitlines():
        m = _CAP_LINE.match(line.strip())
        if m is None:
            continue
        a, b, number, suffix = m.groups()
        if a == "sig":
            other = b
        elif b == "sig":
            other = a
        else:
            continue
        found = True
        value = float(number) * _SUFFIX_TO_FF[suffix]
        bucket = {"nl": "couple", "nr": "couple", "gp": "down", "op": "up"}.get(other, "sub")
        buckets[bucket] += value
    if not found:
        raise ValueError("no capacitor on sig in the extracted netlist")
    return buckets


def _run_magic(geom: CapGeometry, length_um: int, magicrc: Path, style: str,
               cancel: CancelToken | None = None) -> dict[str, float]:
    from longhaul.ngspice import run_tool, stderr_excerpt

    tmp = Path(tempfile.mkdtemp(prefix="longhaul-magic-"))
    script = tmp / "ext.tcl"
    script.write_text(_script(geom, length_um, style))
    log = tmp / "magic.log"
    try:
        out = run_tool(
            ["magic", "-dnull", "-noconsole", "-rcfile", str(magic_path(magicrc)),
             str(script)],
            cwd=tmp, timeout_s=MAGIC_TIMEOUT_S, cancel=cancel, tool="magic",
            phase="capacitance extraction", log=log)
    except SimulationFailed as e:
        if isinstance(e, Cancelled):
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        raise ConfigError(f"Magic capacitance extraction timed out after {MAGIC_TIMEOUT_S:g} s; "
                          f"work directory kept at {tmp}, log {log}") from None
    spice = tmp / "capt.spice"
    if out.code != 0 or not spice.exists():
        excerpt = stderr_excerpt(out.stderr or out.stdout)
        raise ConfigError(f"Magic capacitance extraction failed (exit {out.code}); "
                          f"work directory kept at {tmp}, log {log}"
                          + (f"; stderr: {excerpt}" if excerpt else ""))
    try:
        buckets = _parse_spice(spice.read_text())
    except ValueError as e:
        raise ConfigError(f"Magic capacitance extraction: {e}; work directory kept at {tmp}, "
                          f"log {log}") from None
    shutil.rmtree(tmp)
    return buckets


def extract_cap_per_um(geom: CapGeometry, magicrc: Path, style: str, cache_dir: Path,
                       magic_id: str, cancel: CancelToken | None = None) -> CapPerUm:
    from longhaul.ngspice import raise_if_cancelled

    geom = _rounded(geom)
    cache_file = cache_dir / "magic" / f"{_cache_key(geom, magicrc, style, magic_id)}.json"
    cached = _read_cached(cache_file)
    if cached is not None:
        return cached
    raise_if_cancelled(cancel)
    short = _run_magic(geom, LENGTHS_UM[0], magicrc, style, cancel)
    raise_if_cancelled(cancel)  # the second length is a separate Magic run
    long = _run_magic(geom, LENGTHS_UM[1], magicrc, style, cancel)
    span = LENGTHS_UM[1] - LENGTHS_UM[0]
    # fF/um -> aF/um is a factor of 1000.
    values = {key: (long[key] - short[key]) / span * 1000.0 for key in short}
    cap = CapPerUm(couple_af=values["couple"], down_af=values["down"], up_af=values["up"],
                   sub_af=values["sub"])
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=cache_file.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(cap), f)
        os.replace(tmp_name, cache_file)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return cap

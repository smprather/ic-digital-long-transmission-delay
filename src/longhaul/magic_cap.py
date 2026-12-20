"""Wire capacitance per um, extracted at runtime with Magic."""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from longhaul.config import magic_path
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.run_dir import current_run_paths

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
# 3: below/above metal layers use on-track orthogonal stripes with density pattern.
# 4: same-layer neighbors use their own width (signal = victim, shield = min width).
PARSER_VERSION = 4
MAX_PATTERN_PERIOD = 20
PATTERN_REL_TOL = 0.05
_RECORD_FIELDS = ("couple_af", "down_af", "up_af", "sub_af")


def density_pattern(density: float, *, rel_tol: float = PATTERN_REL_TOL,
                    max_period: int = MAX_PATTERN_PERIOD) -> tuple[int, ...]:
    """Periodic binary on-track occupancy pattern (1=drawn, 0=skipped) for `density`.

    `density` is normalized to 1.0 = every track populated at min width on track
    pitch. Chooses the shortest period `q <= max_period` whose fraction `p / q`
    lands within `rel_tol` (default 5% relative) of `density`, then distributes
    the `p` populated tracks as evenly as possible across the `q` slots.
    """
    if not math.isfinite(density) or density <= 0.0 or density > 1.0:
        raise ValueError(f"density must be in (0, 1], got {density!r}")
    if density >= 1.0 - 1e-12:
        return (1,)
    best: tuple[float, int, int] | None = None
    chosen: tuple[int, int] | None = None
    for q in range(1, max_period + 1):
        p = max(1, min(q, round(density * q)))
        err = abs(p / q - density)
        if err <= 1e-9:
            chosen = (p, q)
            break
        if best is None or err < best[0] - 1e-12:
            best = (err, q, p)
    if chosen is None:
        for q in range(1, max_period + 1):
            p = max(1, min(q, round(density * q)))
            if abs(p / q - density) <= rel_tol * density + 1e-12:
                chosen = (p, q)
                break
    p, q = chosen if chosen is not None else (best[2], best[1])
    return tuple(((k + 1) * p + q - 1) // q - (k * p + q - 1) // q for k in range(q))


@dataclass(frozen=True)
class CapGeometry:
    layer: str
    width_um: float
    spacing_um: float
    below: str | None
    above: str | None
    variant: str
    below_width_um: float | None = None
    below_pitch_um: float | None = None
    below_density: float = 1.0
    above_width_um: float | None = None
    above_pitch_um: float | None = None
    above_density: float = 1.0
    neighbor_width_um: float | None = None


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
    below_w = None if geom.below is None or geom.below_width_um is None else round(geom.below_width_um, 4)
    below_p = None if geom.below is None or geom.below_pitch_um is None else round(geom.below_pitch_um, 4)
    below_d = 1.0 if geom.below is None else round(geom.below_density, 4)
    above_w = None if geom.above is None or geom.above_width_um is None else round(geom.above_width_um, 4)
    above_p = None if geom.above is None or geom.above_pitch_um is None else round(geom.above_pitch_um, 4)
    above_d = 1.0 if geom.above is None else round(geom.above_density, 4)
    neighbor_w = (None if geom.neighbor_width_um is None
                  else round(geom.neighbor_width_um, 4))
    return CapGeometry(
        geom.layer, round(geom.width_um, 3), round(geom.spacing_um, 3),
        geom.below, geom.above, geom.variant,
        below_width_um=below_w, below_pitch_um=below_p, below_density=below_d,
        above_width_um=above_w, above_pitch_um=above_p, above_density=above_d,
        neighbor_width_um=neighbor_w,
    )


def _extraction_lengths(geom: CapGeometry) -> tuple[float, float]:
    """(L1, L2) for differential extraction, snapped to the coarser stripe period."""
    l1 = float(LENGTHS_UM[0])
    base_span = float(LENGTHS_UM[1] - LENGTHS_UM[0])
    periods: list[float] = []
    for lyr, pitch, density in ((geom.below, geom.below_pitch_um, geom.below_density),
                                (geom.above, geom.above_pitch_um, geom.above_density)):
        if lyr is not None and pitch is not None and pitch > 0:
            periods.append(len(density_pattern(density)) * pitch)
    if not periods:
        return l1, float(LENGTHS_UM[1])
    max_period = max(periods)
    span = math.ceil(base_span / max_period - 1e-9) * max_period
    return l1, round(l1 + span, 4)


def _cache_key(geom: CapGeometry, magicrc: Path, style: str, magic_id: str) -> str:
    payload = {"geometry": asdict(geom), "style": style, "magic_id": magic_id,
               "tech": _tech_digest(magicrc), "parser": PARSER_VERSION}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _script(geom: CapGeometry, length_um: float, style: str) -> str:
    w, s, layer = geom.width_um, geom.spacing_um, geom.layer
    nw = w if geom.neighbor_width_um is None else geom.neighbor_width_um
    lines = ["drc off", "load capt -silent"]

    def rect(x0: float, y0: float, x1: float, y1: float, lyr: str) -> None:
        lines.append(f"box {x0:.4f}um {y0:.4f}um {x1:.4f}um {y1:.4f}um; paint {lyr}")

    def label(x0: float, y0: float, x1: float, y1: float, name: str, lyr: str) -> None:
        lines.append(f"box {x0:.4f}um {y0:.4f}um {x1:.4f}um {y1:.4f}um; label {name} c {lyr}")

    # Both same-layer neighbors use their own width: signal neighbors match
    # the victim, a shield is a minimum-width wire.
    wires = [("sig", 0.0, w), ("nl", -s - nw, -s), ("nr", w + s, w + s + nw)]
    for name, x0, x1 in wires:
        rect(x0, 0, x1, length_um, layer)
        label(x0, 0, x1, length_um, name, layer)
    x0 = -20.0 - s - nw
    x1 = 20.0 + w + s + nw
    y_lo, y_hi = -20.0, length_um + 20.0
    neighbors = (
        ("gp", geom.below, geom.below_width_um, geom.below_pitch_um, geom.below_density),
        ("op", geom.above, geom.above_width_um, geom.above_pitch_um, geom.above_density),
    )
    for name, lyr, track_w, track_p, density in neighbors:
        if lyr is None:
            continue
        if track_w is None or track_p is None:
            rect(x0, y_lo, x1, y_hi, lyr)
            label(-20, -20, -19, -19, name, lyr)
            continue
        pat = density_pattern(density)
        q = len(pat)
        k_start = math.floor(y_lo / track_p)
        k_end = math.ceil(y_hi / track_p)
        first_y0: float | None = None
        last_y1: float | None = None
        for k in range(k_start, k_end + 1):
            if pat[k % q]:
                sy0 = k * track_p
                sy1 = sy0 + track_w
                rect(x0, sy0, x1, sy1, lyr)
                if first_y0 is None:
                    first_y0 = sy0
                last_y1 = sy1
        if first_y0 is not None and last_y1 is not None:
            # Tie all orthogonal stripes into one connected net via a busbar at
            # the far edge (20 um outside the outer neighbor wire, beyond fringe).
            spine_w = max(track_w, 1.0)
            rect(x0, first_y0, x0 + spine_w, last_y1, lyr)
            label(x0, first_y0, x0 + spine_w, first_y0 + track_w, name, lyr)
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


def _accepts_keyword(fn, keyword: str) -> bool:
    """Whether `fn` can be called with `keyword=...` (a parameter or **kwargs)."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    named = parameters.get(keyword)
    if named is not None and named.kind is not inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values())


def _preserve_failed(tmp: Path, log: Path, failed_dir: Path | None) -> Path:
    """Copy a failed extraction's scratch tree (and its log) aside.

    Returns the log path to name in the error: the preserved copy when
    `failed_dir` was given, else the log itself (its scratch tree stays).
    """
    if failed_dir is None:
        return log
    failed_dir = Path(failed_dir)
    failed_dir.mkdir(parents=True, exist_ok=True)
    for entry in tmp.iterdir():
        destination = failed_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, destination, dirs_exist_ok=True)
        elif entry.is_file() and not destination.exists():
            shutil.copy2(entry, destination)
    preserved = failed_dir / "magic.log"
    if log.is_file() and log != preserved:
        shutil.copy2(log, preserved)
    return preserved


def _run_magic(geom: CapGeometry, length_um: float, magicrc: Path, style: str,
               cancel: CancelToken | None = None, *, tmp_dir: Path | None = None,
               log: Path | None = None, failed_dir: Path | None = None,
               assets_dir: Path | None = None) -> dict[str, float]:
    from longhaul.ngspice import run_tool, stderr_excerpt

    base_tmp = Path(tmp_dir) if tmp_dir is not None else current_run_paths().tmp_dir
    base_tmp.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="longhaul-magic-", dir=base_tmp))
    script = tmp / "ext.tcl"
    script.write_text(_script(geom, length_um, style))
    log_path = Path(log) if log is not None else tmp / "magic.log"
    try:
        out = run_tool(
            ["magic", "-dnull", "-noconsole", "-rcfile",
             str(magic_path(magicrc, assets_dir=assets_dir)),
             str(script)],
            cwd=tmp, timeout_s=MAGIC_TIMEOUT_S, cancel=cancel, tool="magic",
            phase="capacitance extraction", log=log_path)
    except SimulationFailed as e:
        if isinstance(e, Cancelled):
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        kept_log = _preserve_failed(tmp, log_path, failed_dir)
        kept = failed_dir if failed_dir is not None else tmp
        if failed_dir is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        raise ConfigError(f"Magic capacitance extraction timed out after {MAGIC_TIMEOUT_S:g} s; "
                          f"work directory kept at {kept}, log {kept_log}") from None
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    spice = tmp / "capt.spice"
    if out.code != 0 or not spice.exists():
        excerpt = stderr_excerpt(out.stderr or out.stdout)
        kept_log = _preserve_failed(tmp, log_path, failed_dir)
        kept = failed_dir if failed_dir is not None else tmp
        if failed_dir is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        raise ConfigError(f"Magic capacitance extraction failed (exit {out.code}); "
                          f"work directory kept at {kept}"
                          + (f"; stderr: {excerpt}" if excerpt else "")
                          + f"; log {kept_log}")
    try:
        buckets = _parse_spice(spice.read_text())
    except ValueError as e:
        kept_log = _preserve_failed(tmp, log_path, failed_dir)
        kept = failed_dir if failed_dir is not None else tmp
        if failed_dir is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        raise ConfigError(f"Magic capacitance extraction: {e}; work directory kept at {kept}, "
                          f"log {kept_log}") from None
    shutil.rmtree(tmp)
    return buckets


def extract_cap_per_um(geom: CapGeometry, magicrc: Path, style: str, cache_dir: Path,
                       magic_id: str, cancel: CancelToken | None = None, *,
                       tmp_dir: Path | None = None,
                       assets_dir: Path | None = None) -> CapPerUm:
    from longhaul.ngspice import raise_if_cancelled

    geom = _rounded(geom)
    key = _cache_key(geom, magicrc, style, magic_id)
    cache_file = cache_dir / "magic" / f"{key}.json"
    cached = _read_cached(cache_file)
    if cached is not None:
        return cached
    raise_if_cancelled(cancel)
    l1, l2 = _extraction_lengths(geom)

    def run_one(length_um: float, label: str) -> dict[str, float]:
        # Only pass the packrat locations when this _run_magic accepts them,
        # so a plain (geom, length, magicrc, style, cancel) double still works.
        kwargs = {}
        if _accepts_keyword(_run_magic, "tmp_dir"):
            kwargs["tmp_dir"] = tmp_dir
        if _accepts_keyword(_run_magic, "log"):
            kwargs["log"] = cache_dir / "magic" / f"{key}-{label}.log"
        if _accepts_keyword(_run_magic, "failed_dir"):
            kwargs["failed_dir"] = (cache_dir / "magic" / "failed"
                                    / f"{key}-{label}-{uuid.uuid4().hex[:8]}")
        if _accepts_keyword(_run_magic, "assets_dir"):
            kwargs["assets_dir"] = assets_dir
        return _run_magic(geom, length_um, magicrc, style, cancel, **kwargs)

    short = run_one(l1, "short")
    raise_if_cancelled(cancel)  # the second length is a separate Magic run
    long = run_one(l2, "long")
    span = l2 - l1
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

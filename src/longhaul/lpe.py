"""LPE cell netlists: extract a standard cell's full RC network with Magic, reorder
its ports to the schematic order, and cache the result per cell.

The PDK ships no LPE netlists, so they are made at runtime. The flow mirrors
`~/SG13CMOS5L-custom-cells/scripts/magic_lpe.tcl`; the port reorder mirrors
`fix_lpe.py`. Neither is a dependency: the Tcl is generated here.
"""

import hashlib
import inspect
import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from longhaul.config import UNSAFE_IN_TCL_BRACES, magic_path, tcl_token
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.magic_cap import _tech_digest
from longhaul.ngspice import CancelToken, raise_if_cancelled, run_tool
from longhaul.run_dir import current_run_paths

# Bumped whenever the generated Tcl or the identity in the key changes, so a
# cached netlist cannot outlive the flow that made it. 2: the requested port
# order is part of the key.
LPE_SCRIPT_VERSION = "2"
LPE_TIMEOUT_S = 120.0

_DEVICE = re.compile(r"^\s*X\S+\s+.*?\s+(sg13_\w+)\s", re.I)
_ELEMENT = re.compile(r"^\s*([RC])\S*\s", re.I)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def lpe_key(cell: str, gds: Path, magicrc: Path, magic_id: str,
            ports: Sequence[str]) -> str:
    """Cache key of one cell's LPE netlist: everything that can change it.

    The requested port order is part of it: the `.subckt` line the deck wires by
    position is rewritten to that order, so one order must never be served for
    another.
    """
    payload = {
        "cell": cell,
        "gds": _sha256_file(gds) if gds.is_file() else "missing",
        "magicrc": _tech_digest(magicrc),
        "magic_id": magic_id,
        "ports": list(ports),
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


_HEADER_MARK = re.compile(r"\"[^\"]*\"|'[^']*'|(?P<comment>\$|;)")


def _header_tokens(line: str) -> tuple[list[str], str]:
    for match in _HEADER_MARK.finditer(line):
        if match.lastgroup == "comment":
            return line[:match.start()].split(), line[match.start():]
    return line.split(), ""


def reorder_subckt_ports(text: str, cell: str, ports: Sequence[str]) -> str:
    """Rewrite the `.subckt <cell>` line to `ports` in order, extra ports last.

    Ports match regardless of case, and the rewritten header keeps the
    netlist's own spelling of each port. Safe because the body refers to
    internal nets by name. Raises ConfigError when the subckt is absent, a
    required port is missing from it, or a required port matches two of its
    ports (names differing only in case).
    """
    canonical = [p for p in ports]
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.lower().lstrip().startswith(".subckt"):
            tokens, comment = _header_tokens(line)
            if len(tokens) < 2 or tokens[0].lower() != ".subckt" or tokens[1].lower() != cell.lower():
                continue
            after = i + 1
            continuation_comments = []
            while after < len(lines) and (follow := lines[after].lstrip()).startswith("+"):
                more, tail = _header_tokens(follow[1:])
                tokens.extend(more)
                if tail:
                    continuation_comments.append(f"* {tail}")
                after += 1
            first_parameter = next(
                (j for j in range(2, len(tokens))
                 if tokens[j].lower() == "params:" or "=" in tokens[j]), len(tokens))
            present = tokens[2:first_parameter]
            lowered = [t.lower() for t in present]
            matched: list[str] = []
            missing: list[str] = []
            used: set[int] = set()
            for p in canonical:
                hits = [j for j, low in enumerate(lowered) if low == p.lower()]
                if len(hits) > 1:
                    raise ConfigError(
                        f"LPE netlist for {cell} is ambiguous: catalog port {p} matches "
                        f"both {present[hits[0]]} and {present[hits[1]]}")
                if hits:
                    matched.append(present[hits[0]])
                    used.add(hits[0])
                else:
                    missing.append(p)
            if missing:
                raise ConfigError(
                    f"LPE netlist for {cell} is missing ports {missing}; it has {present}")
            extra = [t for j, t in enumerate(present) if j not in used]
            new_header = ".subckt " + " ".join(
                [tokens[1], *matched, *extra, *tokens[first_parameter:]])
            if comment:
                new_header += " " + comment
            lines[i:after] = [new_header, *continuation_comments]
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    raise ConfigError(f"LPE netlist has no .subckt {cell}")


def _script(gds: Path, cell: str, out: Path, *,
            assets_dir: Path | None = None) -> str:
    """The Magic Tcl, with the paths inlined so no environment is needed.

    The output is named by its bare filename, never through `asset_alias`:
    Magic runs with ``cwd`` at the output's directory, and the file does not
    exist yet, so aliasing it would send Magic's output into an alias tree
    while the caller looks beside the script. A filename containing a
    Tcl-brace-unsafe character cannot be braced safely and is refused.
    """
    out_name = Path(out).name
    if UNSAFE_IN_TCL_BRACES.search(out_name):
        raise ConfigError(
            f"LPE output filename {out_name!r} contains Tcl-unsafe characters; "
            "cannot name it safely in the Magic script")
    return "\n".join([
        f"gds read {tcl_token(gds, assets_dir=assets_dir)}",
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
        f"ext2spice -o {{{out_name}}}",
        "quit -noprompt",
    ]) + "\n"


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


def _preserve_failed(work: Path, log: Path, failed_dir: Path | None) -> None:
    """Copy a failed extraction's scratch tree (and a copy of its log) aside."""
    if failed_dir is None:
        return
    failed_dir = Path(failed_dir)
    failed_dir.mkdir(parents=True, exist_ok=True)
    for entry in work.iterdir():
        destination = failed_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, destination, dirs_exist_ok=True)
        elif entry.is_file() and not destination.exists():
            shutil.copy2(entry, destination)
    if log.is_file():
        destination = failed_dir / log.name
        if destination != log:
            shutil.copy2(log, destination)


def _run_magic(gds: Path, cell: str, magicrc: Path, timeout_s: float, log: Path,
               cancel: CancelToken | None = None, *, tmp_dir: Path | None = None,
               failed_dir: Path | None = None,
               assets_dir: Path | None = None) -> str:
    """Run the LPE flow, returning the raw netlist text.

    Magic's output goes to `log`, next to the cached netlist, so the log an
    error names still exists after the scratch directory is removed. On
    failure (not cancellation) the scratch tree is preserved at `failed_dir`
    when given; the scratch tree itself is always removed.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    base_tmp = Path(tmp_dir) if tmp_dir is not None else current_run_paths().tmp_dir
    base_tmp.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="longhaul-lpe-", dir=base_tmp))
    kept = f"kept at {failed_dir}; " if failed_dir is not None else ""
    try:
        out = work / f"{cell}.spice"
        script = work / "lpe.tcl"
        script.write_text(_script(gds, cell, out, assets_dir=assets_dir))
        try:
            run = run_tool(
                ["magic", "-dnull", "-noconsole", "-rcfile",
                 str(magic_path(magicrc, assets_dir=assets_dir)),
                 str(script)],
                cwd=work, timeout_s=timeout_s, cancel=cancel, tool="magic",
                phase=f"LPE extraction of {cell}", log=log)
        except SimulationFailed as e:
            if isinstance(e, Cancelled):
                raise
            _preserve_failed(work, log, failed_dir)
            raise ConfigError(
                f"LPE extraction of {cell} timed out after {timeout_s:g} s; "
                f"{kept}log {log}") from None
        if run.code != 0 or not out.exists():
            _preserve_failed(work, log, failed_dir)
            raise ConfigError(
                f"LPE extraction of {cell} failed (exit {run.code}); {kept}log {log}")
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


def _read_cached(netlist: Path, sidecar: Path, identity: dict) -> str | None:
    """The cached netlist text, or None when either file is missing, unreadable
    or was written for another cell, port order, script or Magic build."""
    try:
        record = json.loads(sidecar.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or any(record.get(k) != v for k, v in identity.items()):
        return None
    try:
        return netlist.read_text()
    except OSError:
        return None


def extract_cell_lpe(cell: str, gds: Path, magicrc: Path, cache_dir: Path, magic_id: str,
                     ports: Sequence[str],
                     timeout_s: float = LPE_TIMEOUT_S,
                     cancel: CancelToken | None = None, *,
                     tmp_dir: Path | None = None,
                     assets_dir: Path | None = None) -> Path:
    """Extract `cell` to `cache_dir/lpe/<key>.spice`, with ports reordered.

    A cache hit returns at once. Everything that changes the netlist is in the
    key, so a Magic upgrade or a script change invalidates it.
    """
    gds = Path(gds).expanduser()
    if not gds.is_file():
        raise ConfigError(f"LPE source GDS not found: {gds} (spice.lpe.gds)")
    ports = tuple(ports)
    key = lpe_key(cell, gds, magicrc, magic_id, ports)
    netlist = cache_dir / "lpe" / f"{key}.spice"
    sidecar = cache_dir / "lpe" / f"{key}.json"
    identity = {"cell": cell, "ports": list(ports), "script": LPE_SCRIPT_VERSION,
                "magic_id": magic_id}
    cached = _read_cached(netlist, sidecar, identity)
    if cached is not None:
        return netlist

    raise_if_cancelled(cancel)
    kwargs = {}
    if _accepts_keyword(_run_magic, "tmp_dir"):
        kwargs["tmp_dir"] = tmp_dir
    if _accepts_keyword(_run_magic, "failed_dir"):
        kwargs["failed_dir"] = (cache_dir / "lpe" / "failed"
                                / f"{key}-{uuid.uuid4().hex[:8]}")
    if _accepts_keyword(_run_magic, "assets_dir"):
        kwargs["assets_dir"] = assets_dir
    raw = _run_magic(gds, cell, Path(magicrc).expanduser(), timeout_s,
                     cache_dir / "lpe" / f"{key}.log", cancel, **kwargs)
    raise_if_cancelled(cancel)  # a cancelled extraction publishes nothing
    text = reorder_subckt_ports(raw, cell, ports)
    resistors, capacitors, devices = count_elements(text)
    _atomic_write(netlist, text)
    _atomic_write(sidecar, json.dumps({
        "cell": cell, "ports": list(ports), "resistors": resistors,
        "capacitors": capacitors, "devices": list(devices),
        "script": LPE_SCRIPT_VERSION, "magic_id": magic_id,
        "timestamp": datetime.now(UTC).isoformat(),
    }, indent=2, sort_keys=True))
    return netlist

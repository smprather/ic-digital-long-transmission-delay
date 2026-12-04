"""Cache keys, input file closure, atomic publish and append-only stores."""

import dataclasses
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

import longhaul
from longhaul.config import Config
from longhaul.errors import ConfigError
from longhaul.liberty import find_libraries
from longhaul.model import RouteInputs

if TYPE_CHECKING:
    from longhaul.tech import Tech

_PATH = r"""(?:"([^"]+)"|'([^']+)'|(\S+))"""
_INCLUDE = re.compile(rf"^\s*\.(?:include|inc)\s+{_PATH}", re.I)
# `.lib <file> <section>` has two arguments; `.lib <name>` is a section header.
_LIB = re.compile(rf"^\s*\.lib\s+{_PATH}\s+\S+", re.I)


def _includes(path: Path) -> list[Path]:
    found = []
    for line in path.read_text(errors="replace").splitlines():
        if line.lstrip().startswith("*"):
            continue
        m = _INCLUDE.match(line) or _LIB.match(line)
        if m:
            name = next(g for g in m.groups() if g)
            found.append((path.parent / name).resolve())
    return found


def file_closure(paths: Iterable[Path]) -> list[Path]:
    """The given files plus every file they include, recursively, sorted.

    Includes are followed in every section. An included file that does not
    exist is listed but not read.
    """
    seen: set[Path] = set()
    todo = [Path(p).resolve() for p in paths]
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            todo.extend(_includes(path))
    return sorted(seen)


def _sha256(path: Path) -> str:
    if not path.is_file():
        return "missing"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def configured_files(cfg: Config) -> list[Path]:
    """Every file the config names that a simulation or extraction reads."""
    return [*cfg.lef_files, *cfg.netlists, *(m.path for m in cfg.models), *cfg.osdi,
            cfg.magic_tech, cfg.magicrc]


def check_configured_files(cfg: Config) -> None:
    for path in configured_files(cfg):
        if not path.is_file():
            raise ConfigError(f"configured file does not exist: {path}")


def input_file_hashes(cfg: Config) -> dict[str, str]:
    """sha256 of every file a simulation reads, keyed by absolute path."""
    check_configured_files(cfg)
    files = [p for p, _vth in find_libraries(cfg)]
    files += cfg.lef_files + cfg.osdi + (cfg.magic_tech, cfg.magicrc)
    files += file_closure([*cfg.netlists, *(m.path for m in cfg.models)])
    return {str(p): _sha256(p) for p in sorted({Path(f).resolve() for f in files})}


def probe_key(tech: "Tech", route: RouteInputs, n_stages: int) -> str:
    """Cache key of a probe. The max-transition limit is not part of it."""
    cfg = tech.cfg
    payload = {
        "route": dataclasses.asdict(route),
        "n_stages": n_stages,
        "pull_ohms": cfg.pull_ohms,
        "delay_target_swing_pct": cfg.delay_target_swing_pct,
        "max_pi_segment_um": cfg.max_pi_segment_um,
        "tran_step_ps": cfg.tran_step_ps,
        "rc_corner": cfg.rc_corner,
        "magic_style": cfg.magic_style,
        "pvt": dataclasses.asdict(tech.pvt),
        "file_hashes": tech.file_hashes,
        "ngspice_id": tech.ngspice_id,
        "magic_id": tech.magic_id,
        "version": longhaul.__version__,
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def publish_atomic(staging: Path, final: Path) -> bool:
    """Rename `staging` to `final`. False (staging removed) if final exists."""
    if staging.parent != final.parent:
        raise ValueError(f"staging {staging} must be a sibling of {final}")
    try:
        os.rename(staging, final)
    except OSError as e:
        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
        shutil.rmtree(staging)
        return False
    return True


def append_jsonl(path: Path, record: dict) -> None:
    """Append one JSON line under an exclusive lock."""
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)

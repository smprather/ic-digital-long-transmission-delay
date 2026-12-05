"""Driving the vendored spice-subckt-rc-reduce over an LPE cell netlist.

The reducer is a Rust binary under `vendor/spice-subckt-rc-reduce`, built with
cargo. Its identity is the sha256 of the binary, which is also part of the
cache key, so a new build invalidates cached reductions on its own.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from longhaul.errors import ConfigError, SimulationFailed

REDUCE_TIMEOUT_S = 120.0
_BUILD_COMMAND = ("cargo build --release --manifest-path "
                  "vendor/spice-subckt-rc-reduce/Cargo.toml")


@dataclass(frozen=True)
class ReduceSettings:
    """The `[spice.lpe.reduce]` table. `tau` and `max_fill` apply to ticer,
    `r_threshold` to merge; lump ignores all three."""

    algorithm: str
    tau: float
    max_fill: int
    r_threshold: float
    short_body_to_rail: bool


def reducer_id(binary: Path) -> str:
    """The reducer's identity: the sha256 of the binary itself (it has no --version)."""
    return hashlib.sha256(Path(binary).read_bytes()).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def reduce_key(src: Path, settings: ReduceSettings, reducer: str) -> str:
    """Cache key of one reduced netlist: the source, the settings and the binary."""
    payload = {"source": _sha256_file(src), "settings": vars(settings), "reducer": reducer}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _argv(binary: Path, algorithm: str, settings: ReduceSettings, src: Path,
          dst: Path) -> list[str]:
    argv = [str(binary), str(src), "-o", str(dst), "-a", algorithm]
    if algorithm == "ticer":
        argv += ["--tau", f"{settings.tau:g}", "--max-fill", str(settings.max_fill)]
    elif algorithm == "merge":
        argv += ["--r-threshold", f"{settings.r_threshold:g}"]
    if settings.short_body_to_rail:
        argv.append("--short-body-to-rail")
    return argv


def _describe(proc: subprocess.CompletedProcess) -> str:
    lines = (proc.stderr or proc.stdout or "").strip().splitlines()
    return f": {lines[-1]}" if lines else ""


def reduce_netlist(binary: Path, algorithm: str, settings: ReduceSettings, src: Path,
                   dst: Path, timeout_s: float = REDUCE_TIMEOUT_S) -> Path:
    """Reduce `src` into `dst` with `algorithm`. Raises rather than half-writing."""
    binary, src, dst = Path(binary), Path(src), Path(dst)
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        raise ConfigError(
            f"the RC reducer is missing or not executable: {binary} "
            f"(spice.lpe.reduce.binary); build it with `{_BUILD_COMMAND}`")
    if not src.is_file():
        raise ConfigError(f"cannot reduce a missing netlist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(_argv(binary, algorithm, settings, src, dst),
                              capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise SimulationFailed(
            f"reducing {src.name} timed out after {timeout_s:g} s") from None
    if proc.returncode != 0 or not dst.is_file():
        raise SimulationFailed(
            f"reducing {src.name} failed (exit {proc.returncode}){_describe(proc)}")
    return dst


def _read_cached(path: Path) -> Path | None:
    return path if path.is_file() else None


def reduced_cell_netlist(cfg, cache_dir: Path, src: Path) -> Path:
    """The reduced form of `src`, cached under `cache_dir/lpe_reduced/`.

    `algorithm == "none"` returns the source untouched and never looks at the
    binary, so a config that does not reduce needs no cargo build.
    """
    algorithm = cfg.reduce_algorithm
    if algorithm == "none":
        return Path(src)
    binary = Path(cfg.reduce_binary)
    identity = reducer_id(binary) if binary.is_file() else "missing"
    settings = ReduceSettings(algorithm, cfg.reduce_tau, cfg.reduce_max_fill,
                              cfg.reduce_r_threshold, cfg.reduce_short_body_to_rail)
    key = reduce_key(Path(src), settings, identity)
    final = Path(cache_dir) / "lpe_reduced" / f"{key}.spice"
    cached = _read_cached(final)
    if cached is not None:
        return cached

    final.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_name = tempfile.mkstemp(dir=final.parent, suffix=".tmp")
    os.close(fd)
    staging = Path(staging_name)
    try:
        reduce_netlist(binary, algorithm, settings, Path(src), staging)
        os.replace(staging, final)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise
    return final

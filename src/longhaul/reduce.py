"""Driving the vendored spice-subckt-rc-reduce over an LPE cell netlist.

The Rust reducer ships under `longhaul/demo/bin`, built from the upstream
source pinned under `vendor/spice-subckt-rc-reduce`. Its identity is the sha256 of the binary, which is also part of the
cache key, so a new build invalidates cached reductions on its own.
"""

import hashlib
import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from longhaul.cache import file_closure, spice_file_reference
from longhaul.config import reduce_merge_overrides, spice_include, spice_token
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.ngspice import CancelToken, raise_if_cancelled, run_tool
from longhaul.spice_read import parse_spice, spice_references

REDUCE_TIMEOUT_S = 120.0
# The reduced artifact now preserves access to the original relative includes.
_REDUCTION_VERSION = 2
_BUILD_COMMAND = ("cargo build --release --manifest-path "
                  "vendor/spice-subckt-rc-reduce/Cargo.toml")


@dataclass(frozen=True)
class ReduceSettings:
    """The `[spice.lpe.reduce]` table. `tau` and `max_fill` apply to ticer,
    `r_threshold` to merge."""

    algorithm: str
    tau: float
    max_fill: int
    r_threshold: float
    short_body_to_rail: bool
    merge_devices: bool | None = None
    merge_key_params: tuple[str, ...] = ()
    merge_bucket: int = 0
    merge_sort_param: str = ""

    def merge_overrides(self, algorithm: str) -> dict:
        return reduce_merge_overrides(algorithm, merge_devices=self.merge_devices,
                                      merge_key_params=self.merge_key_params,
                                      merge_bucket=self.merge_bucket,
                                      merge_sort_param=self.merge_sort_param)


def reducer_id(binary: Path) -> str:
    """The reducer's identity: the sha256 of the binary itself (it has no --version)."""
    return hashlib.sha256(Path(binary).read_bytes()).hexdigest()


def _source_digest(path: Path) -> str:
    path = Path(path)
    return parse_spice(path).digest if path.is_file() else "missing"


def reduce_key(src: Path, settings: ReduceSettings, reducer: str) -> str:
    """Cache key of one reduced netlist: the source and every file it includes,
    the settings and the binary.

    A prebuilt source may include other files, which ngspice reads through the
    reduced artifact. Their content and source-relative paths belong in the key.
    """
    sources = {str(path): _source_digest(path)
               for path in file_closure([Path(src)])}
    reduction = {"algorithm": settings.algorithm, "tau": settings.tau,
                 "max_fill": settings.max_fill, "r_threshold": settings.r_threshold,
                 "short_body_to_rail": settings.short_body_to_rail,
                 **settings.merge_overrides(settings.algorithm)}
    payload = {"sources": sources, "settings": reduction, "reducer": reducer,
               "version": _REDUCTION_VERSION}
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
    options = settings.merge_overrides(algorithm)
    if "merge_devices" in options:
        argv.append("--merge-devices" if options["merge_devices"] else "--no-merge-devices")
    if settings.merge_key_params:
        argv += ["--merge-key-params", ",".join(settings.merge_key_params)]
    if settings.merge_bucket:
        argv += ["--merge-bucket", str(settings.merge_bucket)]
    if settings.merge_sort_param:
        argv += ["--merge-sort-param", settings.merge_sort_param]
    return argv


def _describe(run) -> str:
    lines = (run.stderr or run.stdout or "").strip().splitlines()
    return f": {lines[-1]}" if lines else ""


def _rebase_references(src: Path, dst: Path) -> None:
    """Keep preserved include cards relative to their original source file."""
    source_dir = src.parent.resolve()
    if source_dir == dst.parent.resolve():
        return
    text = dst.read_text()
    lines = []
    for line in text.splitlines(keepends=True):
        ref = spice_file_reference(line)
        if ref is not None:
            directive, path, (start, end) = ref
            if not path.is_absolute():
                formatter = spice_token if directive == "lib" else spice_include
                line = line[:start] + formatter(source_dir / path) + line[end:]
        lines.append(line)
    rebased = "".join(lines)
    if rebased != text:
        dst.write_text(rebased)


def reduce_netlist(binary: Path, algorithm: str, settings: ReduceSettings, src: Path,
                   dst: Path, timeout_s: float = REDUCE_TIMEOUT_S,
                   cancel: CancelToken | None = None, log: Path | None = None) -> Path:
    """Reduce `src` into `dst` with `algorithm`. Raises rather than half-writing."""
    binary, src, dst = Path(binary), Path(src), Path(dst)
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        raise ConfigError(
            f"the RC reducer is missing or not executable: {binary} "
            f"(spice.lpe.reduce.binary); build it with `{_BUILD_COMMAND}`")
    if not src.is_file():
        raise ConfigError(f"cannot reduce a missing netlist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    raise_if_cancelled(cancel)
    try:
        run = run_tool(_argv(binary, algorithm, settings, src, dst), timeout_s=timeout_s,
                       cancel=cancel, tool=binary.name, phase=f"reducing {src.name}",
                       log=log)
    except SimulationFailed as e:
        if isinstance(e, Cancelled):
            raise
        raise SimulationFailed(
            f"{binary.name} timed out reducing {src.name} after {timeout_s:g} s") from None
    if run.code != 0 or not dst.is_file():
        raise SimulationFailed(
            f"reducing {src.name} failed (exit {run.code}){_describe(run)}")
    _rebase_references(src, dst)
    return dst


def _read_cached(path: Path) -> Path | None:
    """The cached reduced netlist, or None when it (or anything it
    references) is gone.

    A cached artifact's `.include`/`.lib` references were rebased to the
    producing run's source paths — under a space-containing root those can
    be alias symlinks into a per-process temp fallback that its owner's
    exit removed. Serving such a file would hand the simulator a dangling
    path, so a missing reference is a cache miss and the netlist is
    regenerated cleanly.
    """
    if not path.is_file():
        return None
    try:
        references = spice_references(parse_spice(path))
    except (OSError, ValueError, ConfigError):
        return None
    for reference in references:
        target = Path(reference)
        if not target.is_absolute():
            target = path.parent / target
        if not target.exists():
            return None
    return path


def reduced_cell_netlist(cfg, cache_dir: Path, src: Path,
                         cancel: CancelToken | None = None) -> Path:
    """The reduced form of `src`, cached under `cache_dir/lpe_reduced/`.

    `algorithm == "none"` returns the source untouched and never looks at the
    binary, so a config that does not reduce needs no cargo build.
    """
    algorithm = cfg.reduce_algorithm
    if algorithm == "none":
        return Path(src)
    if cfg.reduce_binary is None:
        raise ConfigError(
            "reduction needs a reducer binary: set spice.lpe.reduce.binary or "
            "$LONGHAUL_REDUCER, or algorithm = \"none\"")
    binary = Path(cfg.reduce_binary)
    identity = reducer_id(binary) if binary.is_file() else "missing"
    settings = ReduceSettings(algorithm, cfg.reduce_tau, cfg.reduce_max_fill,
                              cfg.reduce_r_threshold, cfg.reduce_short_body_to_rail,
                              **cfg.reduce_merge_options())
    key = reduce_key(Path(src), settings, identity)
    final = Path(cache_dir) / "lpe_reduced" / f"{key}.spice"
    cached = _read_cached(final)
    if cached is not None:
        return cached

    raise_if_cancelled(cancel)
    final.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_name = tempfile.mkstemp(dir=final.parent, suffix=".tmp")
    os.close(fd)
    staging = Path(staging_name)
    fd, staging_log_name = tempfile.mkstemp(dir=final.parent, prefix=".staging-",
                                            suffix=".log")
    os.close(fd)
    staging_log = Path(staging_log_name)
    try:
        reduce_netlist(binary, algorithm, settings, Path(src), staging,
                       cancel=cancel, log=staging_log)
        raise_if_cancelled(cancel)  # nothing half-reduced is ever published
        os.replace(staging, final)
        os.replace(staging_log, final.parent / f"{key}.log")
    except Cancelled:
        staging.unlink(missing_ok=True)
        staging_log.unlink(missing_ok=True)
        raise
    except SimulationFailed as e:
        staging.unlink(missing_ok=True)
        failed_log = (final.parent / "failed"
                      / f"{key}-{uuid.uuid4().hex[:8]}.log")
        try:
            failed_log.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging_log, failed_log)
            e.log_paths.append(failed_log)
        except OSError:
            staging_log.unlink(missing_ok=True)
        raise
    except BaseException:
        staging.unlink(missing_ok=True)
        staging_log.unlink(missing_ok=True)
        raise
    return final

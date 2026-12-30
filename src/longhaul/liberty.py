"""Find and load Liberty sources; check PVT and threshold agreement."""

import contextvars
import os
import re
import threading
import warnings
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING

import liberty_tools

from longhaul.config import DEFAULT_LIBERTY_SKIP_KINDS, Config
from longhaul.errors import ConfigError
from longhaul.load_progress import LibertyFile, LoadProgress
from longhaul.logging_setup import logger

if TYPE_CHECKING:
    from longhaul.ngspice import CancelToken

_TOL = 1e-9
_TIME_UNITS = {"1ns": 1e-9, "1ps": 1e-12}
_CAP_UNITS = {"ff": 1e-15, "pf": 1e-12}

# Thresholds field -> Liberty header attribute.
_THRESHOLD_ATTRS = {
    "slew_lower_rise": "slew_lower_threshold_pct_rise",
    "slew_upper_rise": "slew_upper_threshold_pct_rise",
    "slew_lower_fall": "slew_lower_threshold_pct_fall",
    "slew_upper_fall": "slew_upper_threshold_pct_fall",
    "input_rise": "input_threshold_pct_rise",
    "input_fall": "input_threshold_pct_fall",
    "output_rise": "output_threshold_pct_rise",
    "output_fall": "output_threshold_pct_fall",
}


@dataclass(frozen=True)
class Pvt:
    corner: str
    voltage: float
    temperature: float


@dataclass(frozen=True)
class Thresholds:
    slew_lower_rise: float
    slew_upper_rise: float
    slew_lower_fall: float
    slew_upper_fall: float
    slew_derate: float
    input_rise: float
    input_fall: float
    output_rise: float
    output_fall: float
    time_unit_s: float


@dataclass(eq=False)
class LoadedLibrary:
    path: Path
    vth: str
    doc: liberty_tools.LibertyDocument


def find_libraries(cfg: Config) -> list[tuple[Path, str]]:
    sources = [(re.compile(s.regex), s.vth) for s in cfg.liberty_sources]
    found: dict[Path, str] = {}
    for root in cfg.liberty_search_paths:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            for rx, vth in sources:
                if rx.search(str(path)):
                    found.setdefault(path, vth)
                    break
    return sorted(found.items())


def _number(path: Path, doc, key: str) -> float:
    text = doc.get(key)
    if text is None:
        raise ConfigError(f"{path}: missing Liberty attribute {key}")
    try:
        return float(text)
    except ValueError as exc:
        raise ConfigError(f"{path}: {key} is not a number: {text!r}") from exc


def _time_unit_s(path: Path, doc) -> float:
    unit = doc.get("time_unit")
    if unit is None:
        raise ConfigError(f"{path}: missing Liberty attribute time_unit")
    unit = unit.strip().strip('"')
    if unit not in _TIME_UNITS:
        raise ConfigError(f"{path}: unsupported time_unit {unit!r}")
    return _TIME_UNITS[unit]


def library_units(lib: LoadedLibrary) -> tuple[float, float]:
    """(seconds per Liberty time unit, farads per Liberty capacitance unit)."""
    unit, multiplier = lib.doc.capacitive_load_unit, lib.doc.capacitive_load_multiplier
    if unit is None or multiplier is None:
        raise ConfigError(f"{lib.path}: missing Liberty attribute capacitive_load_unit")
    if unit.strip().lower() not in _CAP_UNITS:
        raise ConfigError(f"{lib.path}: unsupported capacitive_load_unit {unit!r}")
    return _time_unit_s(lib.path, lib.doc), multiplier * _CAP_UNITS[unit.strip().lower()]


def _thresholds(path: Path, doc) -> Thresholds:
    time_unit_s = _time_unit_s(path, doc)
    derate = doc.get("slew_derate_from_library")
    values = {f: _number(path, doc, a) for f, a in _THRESHOLD_ATTRS.items()}
    return Thresholds(
        slew_derate=1.0 if derate is None else _number(
            path, doc, "slew_derate_from_library"),
        time_unit_s=time_unit_s,
        **values,
    )


def _pvt(cfg: Config, path: Path, doc) -> Pvt:
    m = re.search(cfg.pvt_regex, doc.library_name)
    if m is None:
        raise ConfigError(
            f"{path}: library name {doc.library_name!r} does not match "
            f"pvt_regex {cfg.pvt_regex!r}")
    corner = m.group("corner")
    if corner not in cfg.corner_names:
        raise ConfigError(f"{path}: corner {corner!r} not in liberty.corner_names")
    voltage = float(m.group("voltage").replace("p", "."))
    temp_text = m.group("temperature")
    temperature = -float(temp_text[1:]) if temp_text.startswith("m") else float(temp_text)
    for label, named, nominal in (
        ("nom_voltage", voltage, doc.nom_voltage),
        ("nom_temperature", temperature, doc.nom_temperature),
    ):
        if nominal is None or abs(named - nominal) > _TOL:
            raise ConfigError(
                f"{path}: library name {doc.library_name!r} says {named} but "
                f"{label} is {nominal}")
    return Pvt(cfg.corner_names[corner], voltage, temperature)


@dataclass(frozen=True)
class FilePeak:
    """One Liberty file's estimated parse memory, beyond what the process holds.

    `upper` sizes the pool (errs high); `floor` is what a whole-file parse
    holds whatever cells.regex selects: the decompressed text, plus the
    compressed bytes for gzip (liberty_tools.input_info, exact for plain
    and gzip input). A file whose floor cannot fit streams instead
    (memory="auto"), keeping only the selected cells.
    """

    path: Path
    upper: int
    floor: int


@dataclass(frozen=True)
class PoolPlan:
    """How many Liberty files to parse at once, and the process ceiling.

    `pool` files at a time; `ceiling` is the whole-process RSS ceiling handed
    to every parse: the RSS `held` when planning plus 90% of `available`
    (None when memory cannot be read). `largest_peak` is the largest file's
    estimated (upper) peak; `fitted` is the pool memory alone would allow,
    even when a pin overrides it. `streamed` lists the files whose floor
    exceeds the growth the ceiling allows: they stream through a window
    (liberty_tools memory="low") instead of being held whole.
    """

    pool: int
    largest_peak: int
    available: int | None
    ceiling: int | None
    held: int = 0
    fitted: int | None = None
    files: tuple[FilePeak, ...] = ()
    streamed: tuple[FilePeak, ...] = ()

    @property
    def growth(self) -> int | None:
        """Bytes one parse may add before the ceiling stops it."""
        return None if self.ceiling is None else max(0, self.ceiling - self.held)


# Parse peak above the process baseline, as a multiple of the decompressed
# size, measured 2026-12-17 (liberty_tools 2026.12.16, fresh process, VmHWM):
#                         ASAP7 CCS .gz   synth 500 MB   synth 500 MB .gz
#   full parse                2.06x           3.27x           3.45x
#   default skip_kinds (old)  1.40x           2.44x           2.62x
#   + regex selecting ~0      1.26x           1.00x           1.19x
# 2026-12-20, duplicated SG13 Liberty copies (68.4 MB text, fresh process):
#   keeping cell_delay         2.18x (148.8 MB)
#   skipping cell_delay        1.76x (120.7 MB), ratio 0.81
# Scaling the old 2.7 fallback by that ratio gives the current 2.2 factor.
# The floor is the decompressed text (plus the compressed bytes for gzip),
# held whole while the cells parse, so cells.regex trims only what lies
# above it. The text size comes from liberty_tools.input_info (the gzip
# trailer, exact); the factors already include the gzip buffer. The default
# skip list always includes cell_delay and transition; ocv_sigma is read
# whenever the library carries it unless listed explicitly.
_PEAK_FULL = 3.6        # no or partial skip_kinds
_PEAK_SKIPPING = 2.2    # the default skip_kinds (or more), every cell selected
_GZ_RATIO_UPPER = 8     # only when input_info cannot size the text


def _file_peak(path: Path, skip_kinds: tuple[str, ...] = ()) -> FilePeak:
    """`path`'s estimated parse peak: upper for pool sizing, floor for streaming.

    The upper estimate cannot see what share of cells `cells.regex` selects,
    so it assumes every cell (the selection moves the peak by at most ~1.4x
    of the decompressed size, measured). Skipping at least the default table
    kinds (cell_delay and transition included) lowers it from 3.6x to 2.2x
    of the decompressed size; skipping ocv_sigma as well is not added on top.
    """
    skipping = set(DEFAULT_LIBERTY_SKIP_KINDS) <= set(skip_kinds)
    factor = _PEAK_SKIPPING if skipping else _PEAK_FULL
    try:
        info = liberty_tools.input_info(path)
    except (OSError, ValueError):
        info = None
    if info is not None and info.text_bytes is not None and info.floor_bytes is not None:
        return FilePeak(path, int(factor * info.text_bytes), info.floor_bytes)
    try:
        size = path.stat().st_size
    except OSError:
        return FilePeak(path, 0, 0)
    # A custom opener (or an unreadable header): size from the file alone.
    upper_size = size * _GZ_RATIO_UPPER if str(path).endswith(".gz") else size
    return FilePeak(path, int(factor * upper_size), size)


def _process_rss() -> int:
    """This process's resident memory (VmRSS), 0 when unreadable.

    The parser's ceiling counts the whole process, while MemAvailable and
    cgroup headroom leave out what it already holds: the ceiling adds it back.
    """
    try:
        text = Path("/proc/self/status").read_text()
    except OSError:
        return 0
    match = re.search(r"^VmRSS:\s+(\d+)\s+kB", text, re.MULTILINE)
    return int(match.group(1)) * 1024 if match else 0


def _mem_available_bytes(text: str) -> int | None:
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", text, re.MULTILINE)
    return int(match.group(1)) * 1024 if match else None


def _cgroup_headroom_bytes(limit_text: str, current_text: str) -> int | None:
    if limit_text.strip() == "max":
        return None
    try:
        return max(0, int(limit_text) - int(current_text))
    except ValueError:
        return None


def _ancestors(start: Path, root: Path) -> list[Path]:
    """`start` and each parent up to and including `root` (never above it)."""
    chain = [start]
    current = start
    while current != root and root in current.parents:
        current = current.parent
        chain.append(current)
    return chain


def _read_text_or_none(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _cgroup_headroom(proc_cgroup: Path | str = "/proc/self/cgroup",
                     cgroup_root: Path | str = "/sys/fs/cgroup") -> int | None:
    """The tightest memory headroom any ancestor cgroup leaves this process.

    Parses ``/proc/self/cgroup``: for cgroup v2 (``0::/<rel>``) walks from
    ``<cgroup_root>/<rel>`` up to the root reading ``memory.max`` /
    ``memory.current``; for cgroup v1 (``...memory...:/<rel>``) walks
    ``<cgroup_root>/memory/<rel>`` up to ``<cgroup_root>/memory`` reading
    ``memory.limit_in_bytes`` / ``memory.usage_in_bytes`` (sentinels at or
    above 2**60 are unlimited). The minimum headroom across constrained
    ancestors, or None when unconstrained or unreadable. Both paths are
    injectable so tests can build a fake cgroup tree.
    """
    root = Path(cgroup_root)
    try:
        lines = Path(proc_cgroup).read_text().splitlines()
    except OSError:
        return None
    headrooms: list[int] = []
    for line in lines:
        if line.count(":") < 2:
            continue  # blank/malformed: never read as a cgroup v2 root entry
        _hierarchy, subsystems, relative = line.split(":", 2)
        rel = relative.strip("/").strip()
        if not subsystems:
            # cgroup v2: the unified hierarchy.
            start = root / rel if rel else root
            for directory in _ancestors(start, root):
                limit = _read_text_or_none(directory / "memory.max")
                if limit is None or limit == "max":
                    continue
                current = _read_text_or_none(directory / "memory.current")
                if current is None:
                    continue
                headroom = _cgroup_headroom_bytes(limit, current)
                if headroom is not None:
                    headrooms.append(headroom)
        elif "memory" in subsystems.split(","):
            # cgroup v1: the memory controller's own subtree.
            base = root / "memory"
            start = base / rel if rel else base
            for directory in _ancestors(start, base):
                limit_text = _read_text_or_none(directory / "memory.limit_in_bytes")
                usage_text = _read_text_or_none(directory / "memory.usage_in_bytes")
                if limit_text is None or usage_text is None:
                    continue
                try:
                    limit, usage = int(limit_text), int(usage_text)
                except ValueError:
                    continue
                if limit >= 1 << 60:
                    continue  # the "unlimited" sentinel
                headrooms.append(max(0, limit - usage))
    return min(headrooms) if headrooms else None


def available_memory() -> int | None:
    """Bytes available to this process: MemAvailable, lowered by a cgroup v2 limit.

    None when either figure cannot be read (no /proc, an unusual cgroup
    layout): callers fall back to sizing by CPU count, as before.
    """
    try:
        text = Path("/proc/meminfo").read_text()
    except OSError:
        return None
    available = _mem_available_bytes(text)
    if available is None:
        return None
    headroom = _cgroup_headroom()
    return available if headroom is None else min(available, headroom)


def liberty_pool_plan(paths: list[Path], pinned: int | None,
                      skip_kinds: tuple[str, ...] = ()) -> PoolPlan:
    """The parse pool for `paths`: pinned, memory-fitted, or CPU-sized.

    Automatic (pinned None or 0): the largest number of estimated peaks
    fitting in 80% of available memory, at least 1 — parsing more in
    parallel than memory holds is what OOM-aborted large libraries. When
    memory cannot be read, the old CPU-count limit. A positive pin wins.
    The ceiling is the RSS held now plus 90% of available memory: the
    parser's limit counts the whole process. A file whose floor exceeds the
    growth that ceiling allows is listed in `streamed`: memory="auto" makes
    the parser stream it rather than hold it whole.
    """
    files = tuple(_file_peak(path, skip_kinds) for path in paths)
    peaks = sorted((f.upper for f in files), reverse=True)
    largest = peaks[0] if peaks else 0
    available = available_memory()
    held = 0
    if available is None:
        ceiling = None  # unknown memory: no ceiling can be derived
    else:
        held = _process_rss()
        # Known to be exhausted (e.g. a cgroup at its limit), the ceiling
        # stays at what is held: minimal, never unbounded.
        ceiling = max(1, held + int(max(0, available) * 0.9))
    fitted: int | None = None
    if paths and available is not None:
        budget = int(available * 0.8)
        fitted, total = 0, 0
        for peak in peaks:
            if fitted and total + peak > budget:
                break
            total += peak
            fitted += 1
        fitted = max(1, fitted)
    if not paths:
        pool = 0
    elif pinned:
        pool = max(1, min(len(paths), pinned))
    elif fitted is not None:
        pool = fitted
    else:
        pool = min(len(paths), os.cpu_count() or 1)
    streamed: tuple[FilePeak, ...] = ()
    if ceiling is not None:
        growth = max(0, ceiling - held)
        streamed = tuple(f for f in files if f.floor > growth)
    return PoolPlan(pool=pool, largest_peak=largest, available=available,
                    ceiling=ceiling, held=held, fitted=fitted, files=files,
                    streamed=streamed)


# `warnings.catch_warnings` mutates process-global filter/showwarning state
# and is not thread-safe: one parse at a time may hold it (see _parse_files).
_WARNINGS_LOCK = threading.Lock()


def _parse_files(
    paths: list[Path], workers: int | None, progress: LoadProgress | None = None,
    cancel: CancelToken | None = None, cell_regex: str | None = None,
    skip_kinds: tuple[str, ...] = (), index_dir: Path | None = None,
) -> list[liberty_tools.LibertyDocument]:
    # liberty_tools.parse_file releases the GIL and shares a bounded native
    # thread pool across concurrent calls, so a thread pool overlaps file I/O,
    # decompression, and header scans across multiple libraries without
    # oversubscribing cores. With a progress observer, each file reports
    # started/progress/done from its parse thread; results keep path order.
    # The callback also carries cancellation: raising Cancelled from it
    # stops the native parse mid-file, and the token stops the other files'
    # parses at their next report. `cell_regex` makes the native parser skip
    # unselected cell bodies. Look-around groups are widened by the parser
    # itself (a UserWarning, over-selecting: the catalog's exact match is the
    # final filter); that warning is captured here and logged once per load
    # through the Longhaul logger instead of printing raw. Any other pattern
    # its Rust engine rejects falls back to an unfiltered parse with one
    # warning per load. The pool is memory-sized (see liberty_pool_plan) and
    # every parse gets the whole-process memory ceiling, so a wrong estimate
    # ends as a MemoryError we name, not an OOM abort. Under a ceiling the
    # parser picks its mode (memory="auto"): a file whose text cannot fit
    # beside what the process holds at that moment streams through a window,
    # keeping only the selected cells. With `index_dir`, filtered parses keep
    # a cell-range index there, so a later parse with another pattern reads
    # only the cells it selects.
    plan = liberty_pool_plan(paths, workers or None, skip_kinds)
    ceiling = plan.ceiling
    for f in plan.streamed:
        logger("liberty").info(
            "%s streams: its whole-file floor of %d bytes exceeds the %d bytes "
            "this process may still grow, so only the selected cells are held",
            f.path, f.floor, plan.growth)
    if not workers and plan.available is not None:
        cpu_limit = min(len(paths), os.cpu_count() or 1)
        if plan.pool < cpu_limit:
            logger("liberty").warning(
                "Liberty parse pool lowered to %d by available memory "
                "(largest estimated peak %d bytes, available %d bytes)",
                plan.pool, plan.largest_peak, plan.available)
    elif workers and plan.fitted is not None and plan.pool > plan.fitted:
        logger("liberty").warning(
            "[liberty] workers pins %d parallel Liberty parses, but only %d fit "
            "in available memory (largest estimated peak %d bytes, available "
            "%d bytes); they share one process ceiling, so a pin cannot raise it",
            plan.pool, plan.fitted, plan.largest_peak, plan.available)
    warn_lock = threading.Lock()
    warned = False

    def parse(path: Path, pattern: str | None) -> liberty_tools.LibertyDocument:
        if (progress is None and cancel is None and pattern is None
                and ceiling is None and not skip_kinds):
            return liberty_tools.parse_file(path)

        def report(done: int, total: int) -> None:
            if cancel is not None:
                from longhaul.ngspice import raise_if_cancelled

                raise_if_cancelled(cancel)
            if progress is not None:
                progress.liberty_file_progress(path, done, total)

        kwargs: dict = {"progress": report}
        if pattern is not None:
            kwargs["cell_regex"] = pattern
        if ceiling is not None:
            kwargs["max_memory_bytes"] = ceiling
            kwargs["memory"] = "auto"
        if pattern is not None and index_dir is not None:
            kwargs["index_dir"] = index_dir
        if skip_kinds:
            kwargs["skip_kinds"] = list(skip_kinds)
        return liberty_tools.parse_file(path, **kwargs)

    def parse_one(path: Path) -> liberty_tools.LibertyDocument:
        nonlocal warned
        if progress is not None:
            progress.liberty_file_started(path)
        try:
            try:
                if cell_regex is None:
                    return parse(path, None)
                try:
                    return parse(path, cell_regex)
                except ValueError as exc:
                    with warn_lock:
                        first = not warned
                        warned = True
                    if first:
                        logger("liberty").warning(
                            "cells.regex %r is not supported by the Liberty parser "
                            "(%s); parsing every cell unfiltered", cell_regex, exc)
                    return parse(path, None)
            except MemoryError as exc:
                where = (f"the process memory ceiling of {ceiling} bytes "
                         f"({plan.held} held + 90% of {plan.available} available)"
                         if ceiling is not None else "the available process memory")
                if plan.pool > 1:
                    remedy = (f"lower [liberty] workers (the pool parsed {plan.pool} "
                              "files at once), narrow cells.regex, or run on a host "
                              "with more memory")
                else:
                    remedy = ("[liberty] workers cannot help: this file alone does "
                              "not fit, even streamed (a file too large to hold "
                              "whole keeps only the cells cells.regex selects); "
                              "narrow cells.regex or run on a host with more "
                              "memory")
                raise ConfigError(
                    f"{path}: Liberty parse exceeded {where}; {remedy}"
                ) from exc
        finally:
            if progress is not None:
                progress.liberty_file_done(path)

    def run_all() -> list[liberty_tools.LibertyDocument]:
        if plan.pool <= 1:
            return [parse_one(path) for path in paths]
        with ThreadPoolExecutor(max_workers=plan.pool) as pool:
            # A fresh context copy per task: pool threads otherwise lose the
            # caller's contextvars (study log tags), and sharing one Context
            # across threads raises RuntimeError.
            futures = [pool.submit(contextvars.copy_context().run, parse_one, path)
                       for path in paths]
            return [future.result() for future in futures]

    caught_records: list[warnings.WarningMessage] = []
    result: list[liberty_tools.LibertyDocument] | None = None
    error: BaseException | None = None
    # Serialised: catch_warnings mutates global state, so two concurrent
    # parses must not hold it at once. The filter is narrow (look-around
    # only) instead of process-wide "always", and non-look-around warnings
    # are re-emitted below, outside both the lock and the context, so they
    # reach the caller's handlers as if never caught (never inside, which
    # would recurse).
    with _WARNINGS_LOCK, warnings.catch_warnings(record=True) as caught:
        warnings.filterwarnings(
            "always", message=".*look-around.*", category=UserWarning)
        try:
            result = run_all()
        except BaseException as exc:  # noqa: BLE001 - re-raised after re-emission below
            error = exc
        finally:
            caught_records = list(caught)
    logged = False
    for warning in caught_records:
        if (issubclass(warning.category, UserWarning)
                and "look-around" in str(warning.message)):
            if not logged:
                logger("liberty").warning("%s", warning.message)
                logged = True
        else:
            # Captured only so look-around can be deduplicated;
            # anything else belongs to the caller, as if never caught.
            warnings.warn_explicit(warning.message, warning.category,
                                   warning.filename, warning.lineno)
    if error is not None:
        raise error
    assert result is not None
    return result


def _strip_named_groups(pattern: str) -> str:
    """Turn `(?P<name>...)` into `(?:...)` so combined patterns never duplicate group names."""
    return re.sub(r"\(\?P<[^>]+>", "(?:", pattern)


def liberty_cell_pattern(cfg: Config, cells: Sequence[str] | None = None) -> str:
    """The parser's cell regex: catalog matches full names, the parser searches."""
    if cells is None:
        if cfg.boundary_regex:
            a = _strip_named_groups(cfg.cell_regex)
            b = _strip_named_groups(cfg.boundary_regex)
            return f"^(?:(?:{a})|(?:{b}))$"
        return f"^(?:{cfg.cell_regex})$"
    if not cells:
        return r"^$"
    return "^(?:" + "|".join(re.escape(name) for name in cells) + ")$"


class LibertyCache:
    """Parsed Liberty documents memoized by file identity and cell pattern.

    The key per file is (resolved path, cell pattern, skip kinds) against the file's
    (st_dev, st_ino, st_size, st_mtime_ns) — the make/ninja standard, so
    content is never hashed to decide reuse: a touched file (new mtime or
    size), or a changed `cells.regex`, is re-parsed. A filtered document is
    never served for a different pattern. An entry a load does not request is
    dropped, so the cache holds only the current library set and pattern. One
    lock guards the whole parse: misses still run in parallel through
    `_parse_files`, but two loads cannot interleave.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._docs: dict[tuple[Path, str | None, tuple[str, ...]],
                         tuple[tuple[int, int, int, int],
                               liberty_tools.LibertyDocument]] = {}

    def parse(self, paths: list[Path], workers: int | None,
              progress: LoadProgress | None = None,
              cancel: CancelToken | None = None,
              cell_regex: str | None = None,
              skip_kinds: tuple[str, ...] = (),
              index_dir: Path | None = None,
              ) -> list[liberty_tools.LibertyDocument]:
        with self._lock:
            resolved = [path.resolve() for path in paths]
            identities: dict[Path, tuple[int, int, int, int]] = {}
            misses: list[Path] = []
            for path in resolved:
                st = path.stat()
                identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                identities[path] = identity
                entry = self._docs.get((path, cell_regex, skip_kinds))
                if entry is None or entry[0] != identity:
                    misses.append(path)
            if progress is not None:
                miss_set = set(misses)
                progress.liberty_started([
                    LibertyFile(path, identities[path][2], path not in miss_set)
                    for path in resolved])
            parsed = (_parse_files(misses, workers, progress, cancel, cell_regex,
                                   skip_kinds, index_dir)
                      if misses else [])
            for path, doc in zip(misses, parsed):
                self._docs[(path, cell_regex, skip_kinds)] = (identities[path], doc)
            self._docs = {key: entry for key, entry in self._docs.items()
                          if key[0] in identities and key[1] == cell_regex
                          and key[2] == skip_kinds}
            return [self._docs[(path, cell_regex, skip_kinds)][1]
                    for path in resolved]


def load_libraries(
    cfg: Config, workers: int | None = None, cache: LibertyCache | None = None,
    progress: LoadProgress | None = None, cancel: CancelToken | None = None,
    index_dir: Path | None = None, cells: Sequence[str] | None = None,
) -> tuple[list[LoadedLibrary], Pvt, Thresholds]:
    """Parse the configured libraries and check they agree on PVT/thresholds.

    `index_dir` keeps liberty_tools cell-range indexes (a run's
    `cache/liberty-index`): a reload with a different cells.regex then reads
    only the cells it selects instead of the whole library.
    """
    found = find_libraries(cfg)
    if not found:
        raise ConfigError(
            "no Liberty file matches liberty.sources under "
            + ", ".join(str(p) for p in cfg.liberty_search_paths))
    paths = [path for path, _ in found]
    cell_regex = liberty_cell_pattern(cfg, cells=cells)
    pinned = workers if workers else (cfg.liberty_workers or None)
    if cache is not None:
        docs = cache.parse(paths, pinned, progress, cancel, cell_regex,
                           cfg.liberty_skip_kinds, index_dir)
    else:
        if progress is not None:
            progress.liberty_started([
                LibertyFile(path, path.stat().st_size, False) for path in paths])
        docs = _parse_files(paths, pinned, progress, cancel, cell_regex,
                            cfg.liberty_skip_kinds, index_dir)
    libs: list[LoadedLibrary] = []
    pvts: list[Pvt] = []
    ths: list[Thresholds] = []
    for (path, vth), doc in zip(found, docs):
        libs.append(LoadedLibrary(path, vth, doc))
        pvts.append(_pvt(cfg, path, doc))
        ths.append(_thresholds(path, doc))

    if any(p != pvts[0] for p in pvts):
        detail = "; ".join(f"{l.path}: {p}" for l, p in zip(libs, pvts))
        raise ConfigError(f"Liberty libraries disagree on PVT: {detail}")
    bad = [
        f.name for f in fields(Thresholds)
        if any(getattr(t, f.name) != getattr(ths[0], f.name) for t in ths)
    ]
    if bad:
        detail = "; ".join(
            f"{name}: " + ", ".join(
                f"{l.path}={getattr(t, name)}" for l, t in zip(libs, ths))
            for name in bad)
        raise ConfigError(f"Liberty libraries disagree on thresholds: {detail}")
    return libs, pvts[0], ths[0]

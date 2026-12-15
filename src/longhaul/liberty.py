"""Find and load Liberty sources; check PVT and threshold agreement."""

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING

import liberty_tools

from longhaul.config import Config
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


def _parse_files(
    paths: list[Path], workers: int | None, progress: LoadProgress | None = None,
    cancel: CancelToken | None = None, cell_regex: str | None = None,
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
    # final filter); any other pattern its Rust engine rejects falls back to
    # an unfiltered parse with one warning per load.
    warn_lock = threading.Lock()
    warned = False

    def parse(path: Path, pattern: str | None) -> liberty_tools.LibertyDocument:
        if progress is None and cancel is None and pattern is None:
            return liberty_tools.parse_file(path)

        def report(done: int, total: int) -> None:
            if cancel is not None:
                from longhaul.ngspice import raise_if_cancelled

                raise_if_cancelled(cancel)
            if progress is not None:
                progress.liberty_file_progress(path, done, total)

        if pattern is not None:
            return liberty_tools.parse_file(path, progress=report,
                                            cell_regex=pattern)
        return liberty_tools.parse_file(path, progress=report)

    def parse_one(path: Path) -> liberty_tools.LibertyDocument:
        nonlocal warned
        if progress is not None:
            progress.liberty_file_started(path)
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
        finally:
            if progress is not None:
                progress.liberty_file_done(path)

    limit = min(len(paths), max(1, workers) if workers else (os.cpu_count() or 1))
    if limit <= 1:
        return [parse_one(path) for path in paths]
    with ThreadPoolExecutor(max_workers=limit) as pool:
        return list(pool.map(parse_one, paths))


def liberty_cell_pattern(cfg: Config) -> str:
    """The parser's cell regex: catalog matches full names, the parser searches."""
    return f"^(?:{cfg.cell_regex})$"


class LibertyCache:
    """Parsed Liberty documents memoized by file identity and cell pattern.

    The key per file is (resolved path, cell pattern) against the file's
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
        self._docs: dict[tuple[Path, str | None],
                         tuple[tuple[int, int, int, int],
                               liberty_tools.LibertyDocument]] = {}

    def parse(self, paths: list[Path], workers: int | None,
              progress: LoadProgress | None = None,
              cancel: CancelToken | None = None,
              cell_regex: str | None = None,
              ) -> list[liberty_tools.LibertyDocument]:
        with self._lock:
            resolved = [path.resolve() for path in paths]
            identities: dict[Path, tuple[int, int, int, int]] = {}
            misses: list[Path] = []
            for path in resolved:
                st = path.stat()
                identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                identities[path] = identity
                entry = self._docs.get((path, cell_regex))
                if entry is None or entry[0] != identity:
                    misses.append(path)
            if progress is not None:
                miss_set = set(misses)
                progress.liberty_started([
                    LibertyFile(path, identities[path][2], path not in miss_set)
                    for path in resolved])
            parsed = (_parse_files(misses, workers, progress, cancel, cell_regex)
                      if misses else [])
            for path, doc in zip(misses, parsed):
                self._docs[(path, cell_regex)] = (identities[path], doc)
            self._docs = {key: entry for key, entry in self._docs.items()
                          if key[0] in identities and key[1] == cell_regex}
            return [self._docs[(path, cell_regex)][1] for path in resolved]


def load_libraries(
    cfg: Config, workers: int | None = None, cache: LibertyCache | None = None,
    progress: LoadProgress | None = None, cancel: CancelToken | None = None,
) -> tuple[list[LoadedLibrary], Pvt, Thresholds]:
    found = find_libraries(cfg)
    if not found:
        raise ConfigError(
            "no Liberty file matches liberty.sources under "
            + ", ".join(str(p) for p in cfg.liberty_search_paths))
    paths = [path for path, _ in found]
    cell_regex = liberty_cell_pattern(cfg)
    if cache is not None:
        docs = cache.parse(paths, workers, progress, cancel, cell_regex)
    else:
        if progress is not None:
            progress.liberty_started([
                LibertyFile(path, path.stat().st_size, False) for path in paths])
        docs = _parse_files(paths, workers, progress, cancel, cell_regex)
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

"""Memoized SPICE parses through spice_tools, once per file per process."""

import functools
from pathlib import Path

import spice_tools

from longhaul.errors import ConfigError


@functools.lru_cache(maxsize=4096)
def _parse_cached(path: Path, stamp: tuple[int, ...]) -> spice_tools.SpiceFile:
    return spice_tools.parse(path)


def parse_spice(path: Path) -> spice_tools.SpiceFile:
    """Parse `path` through spice_tools, memoized on its resolved path and stat stamp.

    `OSError` propagates unchanged; a `ValueError` from spice_tools becomes a
    `ConfigError` naming the file.
    """
    # Deferred: cache imports model, model imports catalog, catalog imports this.
    from longhaul.cache import _stamp

    resolved = Path(path).resolve()
    stamp = _stamp(resolved)
    try:
        return _parse_cached(resolved, stamp)
    except ValueError as exc:
        raise ConfigError(f"cannot read SPICE file {path}: {exc}") from exc


def spice_references(doc: spice_tools.SpiceFile) -> list[str]:
    """The netlist file paths referenced by `.include`/`.inc`, two-arg `.lib`,
    and Spectre `include` cards, in line order.

    Backed by `spice_tools.SpiceFile.references()`; quotes are stripped by the
    parser, and non-netlist leaves (`pre_osdi`, waveforms, vectors) are excluded.
    """
    return [ref.path for ref in doc.references() if ref.kind == "netlist"]


def first_subckt(doc: spice_tools.SpiceFile, name: str) -> spice_tools.Subckt | None:
    """The first subckt in `doc` named `name`, case-insensitively, or None.

    `SpiceFile.subckt()` returns the last matching declaration; callers that
    wire a cell by position need the first.
    """
    wanted = name.lower()
    for sub in doc.subckts():
        if sub.name.lower() == wanted:
            return sub
    return None

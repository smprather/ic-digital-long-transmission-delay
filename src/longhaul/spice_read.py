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


def _reference_arg(directive: spice_tools.Directive) -> str | None:
    args = directive.args
    if directive.name in ("include", "inc"):
        if not args:
            return None
        raw = args[0]
    elif directive.name == "lib":
        if len(args) < 2:
            return None
        raw = args[0]
    else:
        return None
    if len(raw) >= 2 and raw[0] in "'\"" and raw[-1] == raw[0]:
        raw = raw[1:-1]
    return raw


def spice_references(doc: spice_tools.SpiceFile) -> list[str]:
    """The file arguments of every `.include`/`.inc` and two-arg `.lib` card.

    Top-level directives come first, then each subckt's directives, in order.
    One pair of matching quotes around a file name is stripped.
    """
    refs = []
    for directive in doc.directives():
        ref = _reference_arg(directive)
        if ref is not None:
            refs.append(ref)
    for subckt in doc.subckts():
        for directive in subckt.directives():
            ref = _reference_arg(directive)
            if ref is not None:
                refs.append(ref)
    return refs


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

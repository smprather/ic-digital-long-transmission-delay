"""Clock/data roles and reader discovery for timing-data sources.

A *backend* reads one source file and supplies the role for each net, pin
or instance it describes: ``c`` clock network, ``d`` data, ``u`` unconstrained,
``z`` never switches. It can also supply clock domain names.

Built-in backends:

``otd``    OTD, this project's open timing-data format (``docs/otd.md``).
``names``  A list of clock-tree instance names.

External readers register by name through any of:

* the ``open_eda_file_tools.clock_data`` entry-point group of an installed
  package (``name = "package.module:reader"``);
* the ``OPEN_EDA_CLOCK_DATA_BACKENDS`` environment variable, a comma-separated
  list of ``name=package.module:reader``, for builds without package metadata;
* ``register_backend(name, reader)`` from Python.

A backend that is not installed is an error, never an empty answer.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import Literal

from liberty_tools._text_input import open_text

ROLES = ("c", "d", "u", "z")
CLOCK_ROLE = "c"
ENTRY_POINT_GROUP = "open_eda_file_tools.clock_data"
BACKENDS_ENV = "OPEN_EDA_CLOCK_DATA_BACKENDS"

EXIT_BACKEND_MISSING = 3
EXIT_SOURCE_MALFORMED = 4

PinKey = tuple[str, str]
DomainKey = tuple[Literal["net", "instance"], str] | tuple[Literal["pin"], str, str]


class ClockDataError(Exception):
    """A clock-data source could not be turned into an answer."""

    exit_code = 1


class ClockDataBackendError(ClockDataError):
    """No backend is available for the requested source."""

    exit_code = EXIT_BACKEND_MISSING


class ClockDataFormatError(ClockDataError):
    """The backend ran, but the source is malformed or carries no answer."""

    exit_code = EXIT_SOURCE_MALFORMED


@dataclass(frozen=True)
class ClockData:
    """What a backend returns: a role for every object the source describes.

    An object appears once, with one role. A backend whose source holds
    several records per object must apply the precedence rule itself: any
    clock record makes the object ``c``.

    ``pins`` is keyed by ``(instance, pin)``; instance ``"-"`` is a top-level
    port. Consumers that join this data to other sources need matching names.

    ``domains`` is optional: the names of the clocks reaching an object, keyed
    by ("net", name), ("pin", instance, pin), or ("instance", name).
    A reader can omit the key when it has no domain information.
    """

    backend: str
    source: Path
    nets: Mapping[str, str] = field(default_factory=dict)
    pins: Mapping[PinKey, str] = field(default_factory=dict)
    instances: Mapping[str, str] = field(default_factory=dict)
    domains: Mapping[DomainKey, tuple[str, ...]] = field(default_factory=dict)

    def clock_nets(self) -> list[str]:
        return [name for name, role in self.nets.items() if role == CLOCK_ROLE]

    def clock_pins(self) -> list[PinKey]:
        return [key for key, role in self.pins.items() if role == CLOCK_ROLE]

    def clock_instances(self) -> list[str]:
        return [name for name, role in self.instances.items() if role == CLOCK_ROLE]


Backend = Callable[[Path], ClockData]


def _read_clock_cells(path: Path) -> set[str]:
    """Read clock-tree instance names: a JSON list or one name per line."""
    with open_text(path) as (source, _):
        text = source.read()
    stripped = text.lstrip()
    if stripped.startswith("["):
        return {str(value) for value in json.loads(stripped)}
    return {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _names_backend(path: Path) -> ClockData:
    names = _read_clock_cells(path)
    return ClockData("names", path, instances=dict.fromkeys(sorted(names), CLOCK_ROLE))


def _otd_backend(path: Path) -> ClockData:
    from .otd import read_otd

    parsed = read_otd(path)
    domains: dict[DomainKey, tuple[str, ...]] = {}
    for key in parsed.domains:
        domain_key = ("net", key) if isinstance(key, str) else ("pin", *key)
        domains[domain_key] = parsed.domain_names(key)
    return ClockData("otd", path, nets=parsed.nets, pins=parsed.pins, domains=domains)


_BUILTIN: dict[str, Backend] = {"names": _names_backend, "otd": _otd_backend}
_REGISTERED: dict[str, Backend] = {}
_BACKEND_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]+")


def register_backend(name: str, reader: Backend) -> None:
    """Register ``reader`` as backend ``name`` for this process.

    Built-in names cannot be replaced: two readers answering to one name
    would silently disagree.
    """
    if not _BACKEND_NAME.fullmatch(name):
        raise ValueError(f"invalid backend name: {name!r}")
    if name in _BUILTIN:
        raise ValueError(f"backend {name!r} is built in and cannot be replaced")
    _REGISTERED[name] = reader


def _external_backends() -> dict[str, Backend | EntryPoint]:
    readers: dict[str, Backend | EntryPoint] = {
        entry.name: entry for entry in entry_points(group=ENTRY_POINT_GROUP)
    }
    for item in os.environ.get(BACKENDS_ENV, "").split(","):
        item = item.strip()
        if not item:
            continue
        name, _, target = item.partition("=")
        module_name, _, attribute = target.partition(":")
        if not (_BACKEND_NAME.fullmatch(name) and module_name and attribute):
            raise ClockDataBackendError(
                f"{BACKENDS_ENV}: expected name=package.module:reader, got {item!r}"
            )
        readers[name] = EntryPoint(name, target, ENTRY_POINT_GROUP)
    readers.update(_REGISTERED)
    return readers


def backends() -> tuple[str, ...]:
    """Return the sorted backend names without importing their modules."""
    return tuple(sorted(_BUILTIN.keys() | _external_backends().keys()))


def _select_reader(name: str, path: Path) -> Backend:
    reader = _BUILTIN.get(name)
    if reader is not None:
        return reader
    readers = _external_backends()
    selected = readers.get(name)
    if selected is None:
        available = ", ".join(sorted(_BUILTIN.keys() | readers.keys()))
        raise ClockDataBackendError(
            f"{path}: no {name!r} clock-data backend is installed (available: {available})"
        )
    if isinstance(selected, EntryPoint):
        try:
            selected = selected.load()
        except Exception as exc:
            raise ClockDataBackendError(
                f"{path}: cannot load backend {name!r} from {selected.value}: {exc}"
            ) from exc
        if not callable(selected):
            raise ClockDataBackendError(f"{path}: backend {name!r} must be callable")
    return selected


def parse_source(spec: str | Path) -> tuple[str, Path]:
    """Split ``[BACKEND:]PATH``; without a prefix the suffix picks the backend."""
    text = str(spec)
    prefix, separator, rest = text.partition(":")
    if isinstance(spec, str) and separator and rest and _BACKEND_NAME.fullmatch(prefix):
        return prefix, Path(rest)
    if text.lower().endswith((".otd", ".otd.gz")):
        return "otd", Path(text)
    raise ClockDataBackendError(
        f"{text}: cannot tell the backend from the file name. "
        f"Use BACKEND:PATH (available: {', '.join(backends())})"
    )


def read_clock_data(spec: str | Path) -> ClockData:
    """Read a ``[BACKEND:]PATH`` source through its backend.

    Raises ``ClockDataBackendError`` when the backend is not installed and
    ``ClockDataFormatError`` when the source is malformed or describes no
    object; an unreadable file raises ``OSError``.
    """
    name, path = parse_source(spec)
    reader = _select_reader(name, path)
    try:
        data = reader(path)
    except ClockDataError:
        raise
    except ValueError as exc:
        raise ClockDataFormatError(str(exc)) from exc
    for kind, objects in (("net", data.nets), ("pin", data.pins), ("instance", data.instances)):
        for key, role in objects.items():
            if role not in ROLES:
                raise ClockDataFormatError(
                    f"{path}: backend `{name}` gave {kind} {key!r} the role {role!r}; "
                    f"roles are {', '.join(ROLES)}"
                )
    if not (data.nets or data.pins or data.instances) and name != "names":
        raise ClockDataFormatError(
            f"{path}: the source describes no net, pin or instance, so nothing can be "
            "classified"
        )
    return data

"""Split a multi-cell extracted library (DSPF or SPICE) into per-cell views.

A library holds many `.subckt` definitions plus top-level cards. A view for
one cell carries the cards a deck can use, the cell itself, and every helper
subcircuit from the same library that the cell (transitively) instantiates.
Subcircuit targets the library does not define, such as PDK device
subcircuits, pass through untouched: the model includes define those.
"""

import hashlib
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import spice_tools

from longhaul.config import dealias_text, spice_include, spice_token
from longhaul.errors import ConfigError
from longhaul.lpe import reorder_subckt_ports
from longhaul.spice_read import parse_spice


@dataclass
class _Definition:
    name: str  # as defined in the library
    header_tokens: list[str]  # tokens after the name, parameters included
    line_no: int  # first physical line of the header
    body: list[str] = field(default_factory=list)  # raw physical lines
    targets: list[str] = field(default_factory=list)  # X subcircuit names, as written


def _absolute(library: Path, ref: str) -> Path:
    path = Path(ref.strip().strip("\"'")).expanduser()
    if not path.is_absolute():
        path = library.parent / path
    return path.resolve()


class CellLibrary:
    """One multi-cell extracted library, parsed once by `read_library`."""

    def __init__(self, path: Path, carried: list[str],
                 definitions: dict[str, list[_Definition]]) -> None:
        self.path = Path(path)
        self._carried = carried
        self._definitions = definitions

    def defines(self, name: str) -> bool:
        """True when the library defines `name` (case-insensitive), even twice."""
        return name.lower() in self._definitions

    def _one(self, name: str, display: str | None = None) -> _Definition:
        found = self._definitions.get(name.lower(), [])
        if not found:
            raise ConfigError(f"{self.path}: {name} is not defined in {self.path}")
        if len(found) > 1:
            lines = ", ".join(str(d.line_no) for d in found)
            raise ConfigError(
                f"{self.path}: {display or found[0].name} defined {len(found)} times "
                f"at lines {lines}")
        return found[0]

    def view(self, cell: str, ports: Sequence[str]) -> str:
        """The per-cell view text: carried cards, the cell, then its helpers."""
        target = self._one(cell)
        helpers: list[_Definition] = []
        seen = {target.name.lower()}
        queue = list(target.targets)
        while queue:
            name = queue.pop(0)
            key = name.lower()
            if key in seen or key not in self._definitions:
                continue  # already placed, or a pass-through device subcircuit
            helper = self._one(name, display=name)
            seen.add(key)
            helpers.append(helper)
            queue.extend(helper.targets)
        lines = [f"* longhaul view of {target.name} from {self.path}", *self._carried]
        lines += _definition_lines(target, ports)
        for helper in helpers:
            lines += _definition_lines(helper, None)
        return "\n".join(lines) + "\n"


def _definition_lines(definition: _Definition, ports: Sequence[str] | None) -> list[str]:
    header = ".subckt " + definition.name
    if definition.header_tokens:
        header += " " + " ".join(definition.header_tokens)
    if ports is not None:
        declared = [t for t in definition.header_tokens if "=" not in t]
        lowered = [t.lower() for t in declared]
        wanted = [p.lower() for p in ports]
        ambiguous = any(lowered.count(w) > 1 for w in wanted)
        if lowered[:len(ports)] != wanted or ambiguous:
            header = reorder_subckt_ports(header, definition.name, ports).rstrip("\n")
    return [header, *definition.body, f".ends {definition.name}"]


def read_library(path: Path) -> CellLibrary:
    """Parse one library file. Structural problems raise ConfigError naming it."""
    path = Path(path)
    doc = parse_spice(path)
    if doc.title is not None and doc.title.split():
        # The parser consumes the first content line as a title, so a bare
        # top-level element there is not an instance record. A library has
        # no bare title (it was refused as a top-level element before), so
        # refuse it the same way, naming its first token and physical line.
        title_line = next(
            (no for no, ln in enumerate(doc.source.splitlines(), start=1)
             if ln.strip() and doc.title.startswith(ln.strip())),
            1)
        raise ConfigError(
            f"{path}: top-level element {doc.title.split()[0]} at line {title_line}; "
            f"a library holds only .subckt definitions and carried cards")
    carried: list[str] = []
    definitions: dict[str, list[_Definition]] = {}
    # Top-level cards and elements in file order, so the first structural
    # problem in the file is the one reported, as before.
    top_level: list[tuple[int, spice_tools.Directive | spice_tools.Instance]] = [
        *((d.line, d) for d in doc.directives()),
        *((i.line, i) for i in doc.instances()),
    ]
    for _line_no, record in sorted(top_level, key=lambda event: event[0]):
        if isinstance(record, spice_tools.Directive):
            if record.name in ("include", "inc") and len(record.args) >= 1:
                carried.append(
                    f".{record.name} {spice_include(_absolute(path, record.args[0]))}")
            elif record.name == "lib" and len(record.args) >= 2:
                carried.append(
                    f".lib {spice_token(_absolute(path, record.args[0]))} "
                    f"{' '.join(record.args[1:])}")
            elif record.name in ("param", "global", "model"):
                carried.append(record.source.rstrip("\n"))
            elif record.name == "end":
                continue
            else:
                raise ConfigError(
                    f"{path}: unsupported top-level card .{record.name} "
                    f"at line {record.line}; "
                    f"a per-cell view can carry only .include, .lib <file> <section>, "
                    f".param, .global and .model cards")
        else:
            raise ConfigError(
                f"{path}: top-level element {record.name} at line {record.line}; "
                f"a library holds only .subckt definitions and carried cards")
    for sub in doc.subckts():
        # The parser lets a subckt run to EOF; a truncated library must not
        # become a cell that ends wherever the file stopped.
        if sub.ends_line is None:
            raise ConfigError(
                f"{path}: .subckt {sub.name} at line {sub.line} has no .ends")
        definition = _Definition(
            name=sub.name,
            header_tokens=[
                *sub.ports,
                *(f"{p.name}={p.value}" for p in sub.params),
            ],
            line_no=sub.line,
            body=[ln for stmt in sub.statements() for ln in stmt.source.splitlines()],
            targets=[
                inst.model_or_value
                for inst in sub.instances()
                if inst.kind == "X" and inst.model_or_value is not None
            ],
        )
        definitions.setdefault(sub.name.lower(), []).append(definition)
    return CellLibrary(path, carried, definitions)


def find_cell(libraries: Sequence[CellLibrary], cell: str) -> CellLibrary | None:
    """The one library defining `cell`, None when none does; ambiguity raises."""
    hits = [library for library in libraries if library.defines(cell)]
    if len(hits) > 1:
        paths = ", ".join(str(library.path) for library in hits)
        raise ConfigError(f"{cell}: defined in more than one library: {paths}")
    return hits[0] if hits else None


def write_view(library: CellLibrary, cell: str, ports: Sequence[str],
               cache_dir: Path) -> Path:
    """Write `cell`'s view under `cache_dir/lpe_views/`, keyed by its content.

    The digest is taken over the dealiased text: carried `.include`/`.lib`
    cards name per-run alias paths, and two runs sharing one `cache_dir`
    must land on the same view file (rewritten atomically below when the
    active run's alias path differs from what is on disk).
    """
    text = library.view(cell, ports)
    directory = Path(cache_dir) / "lpe_views"
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(dealias_text(text).encode()).hexdigest()[:16]
    target = directory / f"{cell}-{digest}.spice"
    if target.is_file() and target.read_text() == text:
        return target
    fd, staging = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.replace(staging, target)
    except BaseException:
        Path(staging).unlink(missing_ok=True)
        raise
    return target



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

from longhaul.config import spice_include, spice_token
from longhaul.errors import ConfigError
from longhaul.lpe import reorder_subckt_ports


@dataclass
class _Definition:
    name: str  # as defined in the library
    header_tokens: list[str]  # tokens after the name, parameters included
    line_no: int  # first physical line of the header
    body: list[str] = field(default_factory=list)  # raw physical lines
    targets: list[str] = field(default_factory=list)  # X subcircuit names, as written


@dataclass
class _Logical:
    line_no: int  # first physical line
    text: str  # inline comments stripped, continuations joined
    raw: list[str]
    last_no: int  # last physical line


def _strip_inline(text: str) -> str:
    """`text` before its inline comment: a `;` or `$` at the start or after whitespace.

    Inside a token the character is part of a name: extracted nodes such as
    `n$1` are common, and cutting there would hide the line's subcircuit.
    """
    for at, char in enumerate(text):
        if char in ";$" and (at == 0 or text[at - 1].isspace()):
            return text[:at]
    return text


def _logical_lines(physical: list[str]) -> list[_Logical]:
    lines: list[_Logical] = []
    for no, raw in enumerate(physical, start=1):
        stripped = raw.lstrip()
        if stripped.startswith("+") and lines:
            segment = _strip_inline(stripped[1:]).strip()
            if segment:
                lines[-1].text = f"{lines[-1].text} {segment}" if lines[-1].text else segment
            lines[-1].raw.append(raw)
            lines[-1].last_no = no
        else:
            text = raw.strip() if stripped.startswith("*") else _strip_inline(raw).strip()
            lines.append(_Logical(no, text, [raw], no))
    return lines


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
    physical = path.read_text().splitlines()
    carried: list[str] = []
    definitions: dict[str, list[_Definition]] = {}
    current: _Definition | None = None
    header_last = 0
    for line in _logical_lines(physical):
        tokens = line.text.split()
        if not tokens or line.text.startswith("*"):
            continue
        directive = tokens[0].lower() if tokens[0].startswith(".") else ""
        if directive == ".end" and current is None:
            break  # the file's own end: nothing after it is read
        if current is not None:
            if directive == ".subckt":
                nested = tokens[1] if len(tokens) > 1 else "?"
                raise ConfigError(
                    f"{path}: nested .subckt {nested} inside {current.name} "
                    f"at line {line.line_no}")
            if directive == ".ends":
                current.body = physical[header_last:line.line_no - 1]
                definitions.setdefault(current.name.lower(), []).append(current)
                current = None
            elif tokens[0][0] in "xX" and len(tokens) >= 2:
                target = next((t for t in reversed(tokens) if "=" not in t), None)
                if target is not None:
                    current.targets.append(target)
            continue
        if directive == ".subckt":
            if len(tokens) < 2:
                raise ConfigError(f"{path}: .subckt at line {line.line_no} has no name")
            current = _Definition(tokens[1], tokens[2:], line.line_no)
            header_last = line.last_no
        elif directive in (".include", ".inc") and len(tokens) >= 2:
            carried.append(f"{tokens[0]} {spice_include(_absolute(path, tokens[1]))}")
        elif directive == ".lib" and len(tokens) >= 3:
            carried.append(
                f"{tokens[0]} {spice_token(_absolute(path, tokens[1]))} "
                f"{' '.join(tokens[2:])}")
        elif directive in (".param", ".global", ".model"):
            carried.append(line.text)
        elif directive:
            raise ConfigError(
                f"{path}: unsupported top-level card {tokens[0]} at line {line.line_no}; "
                f"a per-cell view can carry only .include, .lib <file> <section>, "
                f".param, .global and .model cards")
        else:
            raise ConfigError(
                f"{path}: top-level element {tokens[0]} at line {line.line_no}; "
                f"a library holds only .subckt definitions and carried cards")
    if current is not None:
        raise ConfigError(
            f"{path}: .subckt {current.name} at line {current.line_no} has no .ends")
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
    """Write `cell`'s view under `cache_dir/lpe_views/`, keyed by its content."""
    text = library.view(cell, ports)
    directory = Path(cache_dir) / "lpe_views"
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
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



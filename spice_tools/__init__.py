"""Structural SPICE netlist reader.

Reads one plain or gzipped SPICE-family file into title, dialect,
subcircuits (ports and default parameters), top-level instances, and
directives. Both SPICE dot-card subcircuits (``.subckt`` / ``.ends``) and
Spectre keyword subcircuits (``[inline] subckt`` / ``ends``, including
parenthesized ports, backslash continuations, and ``parameters`` lines) are
recognized, and ``simulator lang=spice`` / ``simulator lang=spectre`` lines
switch the dialect per section. This is a view over the local
``spice-netlist-syntax`` parser in ``crates/spice-netlist-syntax``, not an
interpretation layer. Use ``fingerprint`` for a run key or
``fingerprint_manifest`` to inspect the resolved file graph. The
grammar itself lives in that crate, not in this package.
"""

from __future__ import annotations

from os import PathLike
from typing import NamedTuple

from liberty_tools._native import SpiceDirective as _NativeDirective
from liberty_tools._native import SpiceFile as _NativeSpiceFile
from liberty_tools._native import SpiceInstance as _NativeInstance
from liberty_tools._native import SpiceParam as _NativeParam
from liberty_tools._native import SpiceSubckt as _NativeSubckt
from liberty_tools._native import highlight_spice_tokens as _highlight_spice_tokens
from liberty_tools._native import parse_spice as _parse_spice

from .command import Argument, Command, UnknownFileOption, parse_command
from .fingerprint import FingerprintError, fingerprint, fingerprint_manifest
from .version import get_version

__version__ = get_version()

__all__ = [
    "Argument",
    "Command",
    "Directive",
    "FileReference",
    "FingerprintError",
    "HighlightToken",
    "Instance",
    "Param",
    "SpiceFile",
    "Subckt",
    "UnknownFileOption",
    "__version__",
    "fingerprint",
    "fingerprint_manifest",
    "get_version",
    "highlight_tokens",
    "parse",
    "parse_command",
]

_StrPath = str | PathLike[str]


def _ascii_lower(value: str) -> str:
    """Lowercase ASCII A-Z only, matching the Rust side's comparisons."""
    return "".join(
        chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in value
    )


class Param:
    """One ``name=value`` parameter; both sides exactly as written."""

    __slots__ = ("_native",)

    def __init__(self, native: _NativeParam) -> None:
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def value(self) -> str:
        return self._native.value

    def __repr__(self) -> str:
        return f"Param({self.name!r}={self.value!r})"


class Instance:
    """One element/subcircuit instance card (``R1 ...``, ``M1 ...``)."""

    __slots__ = ("_native",)

    def __init__(self, native: _NativeInstance) -> None:
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def kind(self) -> str:
        """Uppercased first letter of the instance name."""
        return self._native.kind

    @property
    def positional(self) -> list[str]:
        """Every token after the name, before the first ``name=value``."""
        return list(self._native.positional)

    @property
    def nodes(self) -> list[str]:
        """Spectre terminals or SPICE node tokens by the shared parser's per-element heuristic."""
        return list(self._native.nodes)

    @property
    def model_or_value(self) -> str | None:
        return self._native.model_or_value

    @property
    def params(self) -> list[Param]:
        return [Param(param) for param in self._native.params()]

    @property
    def line(self) -> int:
        """1-based line of the card's first physical line."""
        return self._native.line

    @property
    def end_line(self) -> int:
        """1-based line of the record's last physical line."""
        return self._native.end_line

    @property
    def source(self) -> str:
        """Verbatim decoded record text, including its line endings."""
        return self._native.source

    def __repr__(self) -> str:
        return f"Instance({self.name!r}, line={self.line})"


class Directive:
    """One Spectre statement or dot-card directive (``.model``, ``.param``, ``.include``, ...)."""

    __slots__ = ("_native",)

    def __init__(self, native: _NativeDirective) -> None:
        self._native = native

    @property
    def name(self) -> str:
        """Directive name without the dot, lowercased."""
        return self._native.name

    @property
    def label(self) -> str | None:
        """Identifier of a named Spectre statement, preserving case."""
        return self._native.label

    @property
    def args(self) -> list[str]:
        return list(self._native.args)

    @property
    def params(self) -> list[Param]:
        return [Param(param) for param in self._native.params()]

    @property
    def line(self) -> int:
        return self._native.line

    @property
    def end_line(self) -> int:
        """1-based line of the record's last physical line."""
        return self._native.end_line

    @property
    def source(self) -> str:
        """Verbatim decoded record text, including its line endings."""
        return self._native.source

    def __repr__(self) -> str:
        return f"Directive({self.name!r}, line={self.line})"


class Subckt:
    """One ``.subckt``/Spectre ``subckt`` declaration and its body statements."""

    __slots__ = ("_native",)

    def __init__(self, native: _NativeSubckt) -> None:
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def ports(self) -> list[str]:
        return list(self._native.ports)

    @property
    def params(self) -> list[Param]:
        """Default parameters from the header or Spectre ``parameters`` lines."""
        return [Param(param) for param in self._native.params()]

    @property
    def ends_name(self) -> str | None:
        """Name on a mismatching ``ends <name>`` line, when present."""
        return self._native.ends_name

    @property
    def ends_line(self) -> int | None:
        """1-based first line of the closing ``.ends``/``ends`` card, if present."""
        return self._native.ends_line

    @property
    def line(self) -> int:
        """1-based line of the ``.subckt``/``subckt`` header."""
        return self._native.line

    @property
    def end_line(self) -> int:
        """1-based line of the record's last physical line."""
        return self._native.end_line

    @property
    def source(self) -> str:
        """Verbatim decoded record text, including its line endings."""
        return self._native.source

    def instances(self) -> list[Instance]:
        """Instances directly in the body, in file order."""
        return [Instance(inst) for inst in self._native.instances()]

    def directives(self) -> list[Directive]:
        """Directives directly in the body, in file order."""
        return [Directive(d) for d in self._native.directives()]

    def statements(self) -> list[Instance | Directive]:
        """Body instances and directives merged in line order."""
        merged: list[Instance | Directive] = [*self.instances(), *self.directives()]
        merged.sort(key=lambda stmt: stmt.line)
        return merged

    def __repr__(self) -> str:
        return f"Subckt({self.name!r}, line={self.line})"


class FileReference(NamedTuple):
    """Unresolved input or search directory, in source order."""

    line: int
    kind: str
    path: str
    section: str | None


class HighlightToken(NamedTuple):
    """One syntax-highlighting token span over decoded source text.

    ``start`` and ``end`` are 0-based Python string character offsets
    (``text[tok.start:tok.end]``). ``kind`` is one of ``"variable"``,
    ``"type"``, ``"function"``, ``"keyword"``, ``"property"``, ``"string"``,
    ``"number"``, ``"comment"``, or ``"operator"``.
    """

    start: int
    end: int
    kind: str


class SpiceFile:
    """One parsed SPICE-family file: the structural model."""

    __slots__ = ("_native",)

    def __init__(self, native: _NativeSpiceFile) -> None:
        self._native = native

    @property
    def source(self) -> str:
        """The complete decoded input, with its original line endings."""
        return self._native.source

    @property
    def digest(self) -> str:
        """BLAKE3 digest of the file bytes as stored on disk."""
        return self._native.digest

    @property
    def title(self) -> str | None:
        """First-line title, when the first content statement is not code."""
        return self._native.title

    @property
    def dialect(self) -> str:
        """``"hspice"``, ``"ngspice"``, ``"spectre"``, or ``"ltspice"``."""
        return self._native.dialect

    def references(self) -> list[FileReference]:
        """Direct references including subcircuit bodies, without opening files."""
        return [FileReference(*entry) for entry in self._native.references()]

    def highlight_tokens(self) -> list[HighlightToken]:
        """Sorted, non-overlapping syntax-highlighting spans over ``self.source``."""
        return [HighlightToken(*entry) for entry in self._native.highlight_tokens()]

    def subckts(self) -> list[Subckt]:
        """Every ``.subckt``/``subckt`` declaration, in file order (duplicates kept)."""
        return [Subckt(sub) for sub in self._native.subckts()]

    def subckt(self, name: str) -> Subckt:
        """Last declaration named `name` (ASCII case-insensitive).

        Raises:
            KeyError: No subckt with that name.
        """
        found: Subckt | None = None
        for sub in self.subckts():
            if _ascii_lower(sub.name) == _ascii_lower(name):
                found = sub
        if found is None:
            raise KeyError(name)
        return found

    def instances(self) -> list[Instance]:
        """Top-level instances only (subckt bodies are on the subckt)."""
        return [Instance(inst) for inst in self._native.instances()]

    def directives(self) -> list[Directive]:
        """Top-level directives only (for example ``.model``, ``.end``)."""
        return [Directive(d) for d in self._native.directives()]

    def __repr__(self) -> str:
        return f"SpiceFile(dialect={self.dialect!r}, title={self.title!r})"


def highlight_tokens(text: str, dialect: str = "auto") -> list[HighlightToken]:
    """Classify SPICE/Spectre text into sorted, non-overlapping highlight spans.

    Args:
        text: Decoded SPICE or Spectre netlist text (a full file or snippet).
        dialect: ``"auto"`` (detect), ``"hspice"``, ``"ngspice"``,
            ``"spectre"``, or ``"ltspice"`` (aliases ``hsp``/``ng``/``lt``/``specter``).

    Returns:
        ``list[HighlightToken]`` with 0-based Python character offsets
        ``(start, end, kind)`` such that ``text[tok.start:tok.end]`` is the
        exact token substring. Raises ``ValueError`` for an unknown dialect.
    """
    native_dialect = None if _ascii_lower(dialect) == "auto" else dialect
    return [
        HighlightToken(*entry)
        for entry in _highlight_spice_tokens(text, native_dialect)
    ]


def parse(path: _StrPath, dialect: str = "auto") -> SpiceFile:
    """Parse a plain or gzipped SPICE-family netlist file.

    Args:
        path: Path to ``.sp``, ``.cdl``, ``.net``, ``.cir``, ``.dspf``, or
            ``.scs`` (plain/gzip).
        dialect: ``"auto"`` (detect), ``"hspice"``, ``"ngspice"``,
            ``"spectre"``, or ``"ltspice"``.

    Native .scs decks can start directly with code. For SPICE, the first
    content statement is the title unless its first physical
    line starts with ``.``, ``*``, ``//``, ``+``, ``simulator lang=``,
    ``subckt``, ``inline subckt``, or ``parameters``;
    ``.control``/``.endc`` and ``.protect``/``.unprotect`` interiors are
    skipped, and a top-level ``.end`` stops the file. ``simulator
    lang=spice``/``spectre`` headers switch dialect per section. Raises
    ``OSError`` for an unreadable file and ``ValueError`` for an unknown
    dialect. Input is decoded as UTF-8, or entirely as Latin-1 if UTF-8
    decoding fails.
    """
    native_dialect = None if _ascii_lower(dialect) == "auto" else dialect
    return SpiceFile(_parse_spice(path, native_dialect))

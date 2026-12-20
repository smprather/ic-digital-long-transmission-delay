"""Portable request inputs for TCP pilots.

A request prepared for a pilot keeps every file the deck references at its
absolute path.  Files under the run root are snapshotted into the request
payload (keyed by their path relative to the run root), while files outside
the run root (PDK models, library collateral) stay referenced by their
absolute path and must be readable on the execution host.  The pilot
materializes the payload under its local temporary directory and rewrites the
references from the old run-root prefix to that directory.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from longhaul.cache import spice_file_reference

# Companion sidecars a library file may name relative to itself anywhere on a
# line (copied from lsf.py's scanner so this module stays import-cycle free).
_COMPANION_OPTION = re.compile(
    r"\b(tmiInput|tmipath|etmiUsrInput|tmi_?cfg|agePath)\s*=\s*"
    r"(?:\"([^\"]+)\"|'([^']+)'|([^\s;),]+))", re.IGNORECASE)
_PRE_OSDI = re.compile(r"^(\s*pre_osdi\s+)(\S+)(.*)$", re.IGNORECASE)


def _resolve(path: Path, base: Path) -> Path:
    absolute = path if path.is_absolute() else base / path
    return Path(os.path.normpath(absolute))


def line_references(line: str) -> list[tuple[int, int, Path, bool]]:
    """(start, end, path, follow includes) of every file a deck line names."""
    out: list[tuple[int, int, Path, bool]] = []
    reference = spice_file_reference(line)
    if reference is not None:
        _directive, path, (start, end) = reference
        out.append((start, end, path, True))
    match = _PRE_OSDI.match(line)
    if match is not None:
        out.append((match.start(2), match.end(2), Path(match.group(2)), False))
    return out


def _replacement(token: str, target: Path | str) -> str:
    if len(token) >= 2 and token[0] in "\"'" and token[-1] == token[0]:
        return f"{token[0]}{target}{token[-1]}"
    return str(target)


class PortableCollector:
    """Rewrites one request's deck references and snapshots run-root files."""

    def __init__(self, run_root: Path | str) -> None:
        self.run_root = Path(os.path.abspath(run_root))
        self.files: dict[str, bytes] = {}
        self.external: set[str] = set()
        self._seen_files: set[str] = set()
        self._scanned_external: set[str] = set()
        self._companions_seen: set[Path] = set()

    def prepare_deck(self, text: str, base: Path | None = None) -> str:
        return self._rewrite(text, Path.cwd() if base is None else Path(base))

    def _inside(self, path: Path) -> tuple[bool, str | None]:
        for root in (self.run_root, Path(os.path.realpath(self.run_root))):
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            return True, rel.as_posix()
        # A path through a symlinked ancestor can still canonically lie inside.
        canonical = Path(os.path.realpath(path))
        root = Path(os.path.realpath(self.run_root))
        try:
            return True, canonical.relative_to(root).as_posix()
        except ValueError:
            return False, None

    def _rewrite(self, text: str, base: Path,
                 *, rewrite: bool = True) -> str:
        lines = []
        for line in text.splitlines(keepends=True):
            pieces: list[str] = []
            cursor = 0
            for start, end, path, follow in line_references(line):
                resolved = _resolve(path, base)
                self._record(resolved, follow)
                pieces.append(line[cursor:start])
                if rewrite:
                    pieces.append(_replacement(line[start:end], resolved))
                else:
                    pieces.append(line[start:end])
                cursor = end
            pieces.append(line[cursor:])
            lines.append("".join(pieces))
        result = "".join(lines)
        self._companions(result, base)
        return result

    def _record(self, path: Path, follow: bool) -> None:
        inside, relative = self._inside(path)
        if inside and relative is not None:
            if relative in self._seen_files:
                return
            self._seen_files.add(relative)
            if not path.is_file():
                return
            try:
                data = path.read_bytes()
            except OSError:
                return
            if b"\0" in data:
                self.files[relative] = data
                return
            text = data.decode("latin-1")
            rewritten = self._rewrite(text, path.parent)
            self.files[relative] = rewritten.encode("latin-1")
            return
        external = str(path)
        self.external.add(external)
        if not follow:
            return
        canonical = os.path.realpath(path)
        if canonical in self._scanned_external:
            return
        self._scanned_external.add(canonical)
        try:
            data = path.read_bytes()
        except OSError:
            return
        if b"\0" in data:
            return
        text = data.decode("latin-1")
        # External files are not copied; scan them only to discover the
        # collateral closure and companion sidecars the pilot must see.
        self._rewrite(text, path.parent, rewrite=False)

    def _companions(self, text: str, base: Path) -> None:
        for match in _COMPANION_OPTION.finditer(text):
            value = next(group for group in match.groups()[1:] if group is not None)
            if "$" in value or Path(value).is_absolute():
                continue
            companion = _resolve(Path(value), base)
            if companion in self._companions_seen:
                continue
            self._companions_seen.add(companion)
            if companion.is_dir():
                # A companion directory stays where it is on the execution
                # host; list it for the readable check.
                if not self._inside(companion)[0]:
                    self.external.add(str(companion))
                continue
            self._record(companion, False)


def portable_inputs(texts: Mapping[str, str] | list[str] | tuple[str, ...],
                    run_root: Path | str, *,
                    base: Path | None = None) -> tuple[list[str] | dict[str, str],
                                                     dict[str, bytes],
                                                     tuple[str, ...]]:
    """Prepare one or more deck texts and their run-root file payload.

    Accepts a mapping (keys preserved) or a sequence of deck texts and returns
    rewritten texts in the same shape, the payload files keyed by their path
    relative to `run_root`, and the sorted external collateral paths.
    """
    collector = PortableCollector(run_root)
    if isinstance(texts, Mapping):
        rewritten: list[str] | dict[str, str] = {
            key: collector.prepare_deck(text, base) for key, text in texts.items()}
    else:
        rewritten = [collector.prepare_deck(text, base) for text in texts]
    return rewritten, dict(collector.files), tuple(sorted(collector.external))


def relocate_text(text: str, *, old_root: Path | str, new_root: Path | str,
                  base: Path | None = None) -> str:
    """Point every reference under `old_root` at the same path under `new_root`."""
    old = Path(os.path.abspath(old_root))
    new = Path(os.path.abspath(new_root))
    origin = old if base is None else Path(base)
    lines = []
    for line in text.splitlines(keepends=True):
        pieces: list[str] = []
        cursor = 0
        for start, end, path, _follow in line_references(line):
            resolved = _resolve(path, origin)
            target: Path = resolved
            try:
                relative = resolved.relative_to(old)
            except ValueError:
                pass
            else:
                target = new / relative
            pieces.append(line[cursor:start])
            pieces.append(_replacement(line[start:end], target))
            cursor = end
        pieces.append(line[cursor:])
        lines.append("".join(pieces))
    return "".join(lines)

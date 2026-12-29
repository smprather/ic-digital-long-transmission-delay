"""Run keys for the statically discoverable inputs of a simulator deck."""

from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
import stat
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, NamedTuple

from liberty_tools._native import _spice_hash, _spice_hash_file, _spice_scan

from .command import Command, parse_command

type PathArg = str | os.PathLike[str]
type Reference = tuple[int, str, str, str | None]
type Stamp = tuple[int, int, int, int, int]
_SCHEMA = "spice-inputs-1"
_VARIABLE = re.compile(r"\$(?:\{(\w+)\}|\((\w+)\)|([a-zA-Z_]\w*))")
_HDL = re.compile(
    r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|' r'`include\b[ \t]*("[^"\n]*")?', re.S
)


class FingerprintError(ValueError):
    """A dependency could not be accounted for."""


def _hash(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return _spice_hash(encoded.encode("ascii"))


class _Scan(NamedTuple):
    dialect: str
    digest: str | None
    references: list[Reference]
    sections: list[tuple[int, int, str]]


def _stamp(path: str) -> Stamp:
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise FingerprintError(f"expected a regular file: {path}")
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino)


def _hdl(path: str, checksum: bool) -> _Scan:
    raw = Path(path).read_bytes()
    data = gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw
    code = data.decode("utf-8", errors="surrogateescape")
    refs: list[Reference] = []
    start, line = 0, 1
    for match in _HDL.finditer(code):
        if not match[0].startswith("`include"):
            continue
        line += code.count("\n", start, match.start())
        start = match.start()
        if not match[1]:
            raise FingerprintError(f"unresolved HDL include at line {line}")
        refs.append((line, "verilog", match[1][1:-1], None))
    return _Scan("verilog", _spice_hash(raw) if checksum else None, refs, [])


def _read(path: str, kind: str, dialect: str, checksum: bool) -> _Scan:
    if kind == "leaf":
        return _Scan("leaf", _spice_hash_file(path) if checksum else None, [], [])
    if kind == "verilog":
        return _hdl(path, checksum)
    return _Scan(*_spice_scan(path, dialect, checksum))


# The memory and SQLite stores keep the same unresolved information.
# Keys never include environment values or the outcome of path lookup.
_recent: OrderedDict[tuple[str, str, str, str], tuple[Stamp, _Scan]] = OrderedDict()
_recent_lock = Lock()


class _Inputs:
    """Cache only unresolved statements. Re-run lookup on every walk."""

    def __init__(self, mode: str, cache: sqlite3.Connection | None) -> None:
        self.mode = mode
        self.cache = cache
        self.files: dict[str, dict[str, Any]] = {}
        self.scans: dict[tuple[str, str, str], _Scan] = {}
        if cache is not None:
            cache.execute(
                "CREATE TABLE IF NOT EXISTS spice_scans "
                "(identity TEXT PRIMARY KEY, stamp TEXT, scan TEXT)"
            )

    def _scan(self, path: str, kind: str, dialect: str, stamp: Stamp) -> _Scan:
        checksum = self.mode == "checksum"
        if kind == "leaf":
            return _read(path, kind, dialect, checksum)
        key = (self.mode, path, kind, dialect)
        previous = None
        if self.cache is None:
            with _recent_lock:
                cached = _recent.get(key)
                if cached and cached[0] == stamp:
                    _recent.move_to_end(key)
                    previous = cached[1]
        else:
            identity = _hash([_SCHEMA, *key])
            signature = json.dumps(stamp)
            row = self.cache.execute(
                "SELECT scan FROM spice_scans WHERE identity=? AND stamp=?",
                (identity, signature),
            ).fetchone()
            if row:
                previous = _Scan(*json.loads(row[0]))
        # Full mode reads every byte even on a stat hit. A cold scan
        # discovers references and computes the input digest in one pass.
        if previous is not None and (
            not checksum or previous.digest == _spice_hash_file(path)
        ):
            return previous
        scan = _read(path, kind, dialect, checksum)
        if stamp != _stamp(path):
            raise FingerprintError(f"file changed while scanning {path}")
        if self.cache is None:
            with _recent_lock:
                _recent[key] = stamp, scan
                if len(_recent) > 4096:
                    _recent.popitem(last=False)
        else:
            self.cache.execute(
                "INSERT OR REPLACE INTO spice_scans VALUES (?, ?, ?)",
                (identity, signature, json.dumps(scan)),
            )
        return scan

    def load(self, path: str, kind: str, dialect: str) -> _Scan:
        key = (path, kind, dialect)
        if key in self.scans:
            return self.scans[key]
        stamp = _stamp(path)
        scan = self._scan(path, kind, dialect, stamp)
        if self.mode == "checksum":
            if stamp != _stamp(path):
                raise FingerprintError(f"file changed while reading {path}")
            identity = {"digest": scan.digest}
        else:
            identity = {"size": stamp[0], "mtime_ns": stamp[1]}
        self.files[path] = {"path": path, **identity}
        self.scans[key] = scan
        return scan


@dataclass(frozen=True)
class _Request:
    path: str
    kind: str
    parent: str | None = None
    parent_dir: str | None = None
    line: int | None = None
    section: str | None = None


class _PathAliaser:
    """Rewrite configured directory or file prefixes to portable logical tokens."""

    def __init__[P: PathArg](self, aliases: Mapping[P, str], cwd: str) -> None:
        explicit: dict[str, str] = {}
        derived: dict[str, str] = {}
        for raw_prefix, raw_token in aliases.items():
            prefix_text = (
                raw_prefix if isinstance(raw_prefix, str) else os.fspath(raw_prefix)
            )
            if not prefix_text:
                raise ValueError("path alias prefix must not be empty")
            if not raw_token:
                raise ValueError("path alias token must not be empty")
            token = raw_token.rstrip("/\\") or raw_token
            normalized = os.path.normpath(os.path.join(cwd, prefix_text))
            explicit[normalized] = token
            real = os.path.realpath(normalized)
            if real != normalized:
                derived.setdefault(real, token)
        combined = {**derived, **explicit}
        self._rules: list[tuple[str, str]] = sorted(
            combined.items(), key=lambda item: len(item[0]), reverse=True
        )

    def _match(self, candidate: str) -> str | None:
        for prefix, token in self._rules:
            if candidate == prefix:
                return token
            if prefix == os.sep:
                if candidate.startswith(os.sep):
                    rel = candidate[len(os.sep) :]
                    return f"{token}/{rel.replace(os.sep, '/')}"
                continue
            if candidate.startswith(prefix + os.sep):
                rel = candidate[len(prefix) + len(os.sep) :]
                return f"{token}/{rel.replace(os.sep, '/')}"
        return None

    def alias_path(self, value: str) -> str:
        matched = self._match(value)
        if matched is not None:
            return matched
        if os.path.isabs(value):
            normalized = os.path.normpath(value)
            if normalized != value:
                matched = self._match(normalized)
                if matched is not None:
                    return matched
            real = os.path.realpath(normalized)
            if real != normalized:
                matched = self._match(real)
                if matched is not None:
                    return matched
        return value

    def alias_token(self, token: str) -> str:
        aliased = self.alias_path(token)
        if aliased != token:
            return aliased
        eq = token.find("=", 1)
        if eq > 0:
            rhs = token[eq + 1 :]
            aliased_rhs = self.alias_path(rhs)
            if aliased_rhs != rhs:
                return f"{token[: eq + 1]}{aliased_rhs}"
        if token.startswith("-") and not token.startswith("--") and len(token) > 2:
            tail = token[2:]
            aliased_tail = self.alias_path(tail)
            if aliased_tail != tail:
                return f"{token[:2]}{aliased_tail}"
        return token


def _selected(scan: _Scan, section: str | None) -> Iterable[Reference]:
    if section is None:
        yield from scan.references
        return
    if not any(name.lower() == section.lower() for _, _, name in scan.sections):
        raise FingerprintError(f"missing library section {section!r}")
    for ref in scan.references:
        if all(
            name.lower() == section.lower()
            for first, last, name in scan.sections
            if first <= ref[0] <= last
        ):
            yield ref


class _Walk:
    def __init__(self, inputs: _Inputs, env: Mapping[str, str], cwd: str) -> None:
        self.inputs = inputs
        self.cwd = cwd
        self.env = env
        self.used: dict[str, str | None] = {}
        self.search: list[str] = []
        self.edges: list[dict[str, Any]] = []
        self.seen: set[tuple[str, str, str, str | None]] = set()
        self.resolved: dict[str, tuple[str, str]] = {}
        self.dialect = "auto"

    def variable(self, name: str) -> str:
        value = self.env.get(name)
        self.used[name] = value
        if value is None:
            raise FingerprintError(f"unset environment variable {name!r}")
        return value

    def expand(self, value: str) -> str:
        if value.startswith("~/"):
            value = self.variable("HOME") + value[1:]
        return _VARIABLE.sub(
            lambda match: self.variable(next(g for g in match.groups() if g)), value
        )

    def resolve(self, request: _Request) -> str:
        name = self.expand(request.path)
        if not name or name == "-":
            raise FingerprintError(f"expected a file path, got {name!r}")
        if os.path.isabs(name):
            return name
        if request.parent is None:
            return os.path.join(self.cwd, name)
        base = (
            request.parent_dir
            if request.parent_dir is not None
            else os.path.dirname(request.parent)
        )
        for directory in (base, *self.search, self.cwd):
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                return candidate
        raise FingerprintError(
            f"cannot resolve {name!r} in {[base, *self.search, self.cwd]!r}"
        )

    def walk(self, requests: list[_Request], dialect: str) -> None:
        # Iterative DFS keeps search cards in expansion order even on deep stacks.
        pending = list(reversed(requests))
        while pending:
            request = pending.pop()
            context = (
                f"{request.parent}:{request.line}" if request.parent else "command line"
            )
            try:
                if request.kind == "search":
                    base = (
                        request.parent_dir
                        if request.parent_dir is not None
                        else (
                            os.path.dirname(request.parent)
                            if request.parent
                            else self.cwd
                        )
                    )
                    directory = os.path.join(base, self.expand(request.path))
                    self.search.append(directory)
                    continue
                resolved = self.resolve(request)
                if resolved not in self.resolved:
                    real = os.path.realpath(resolved, strict=True)
                    logical_dir = os.path.realpath(
                        os.path.dirname(resolved), strict=True
                    )
                    self.resolved[resolved] = (real, logical_dir)
                path, logical_dir = self.resolved[resolved]
                section = self.expand(request.section) if request.section else None
                self.edges.append(
                    {
                        "parent": request.parent,
                        "line": request.line,
                        "kind": request.kind,
                        "path": path,
                        "section": section,
                    }
                )
                key = (path, logical_dir, request.kind, section)
                if key in self.seen:
                    continue
                self.seen.add(key)
                scan = self.inputs.load(path, request.kind, dialect)
                if len(self.edges) == 1:
                    self.dialect = scan.dialect
                    if dialect == "auto":
                        dialect = scan.dialect
                    if self.dialect == "ngspice" and self.env.get("NGSPICE_INPUT_DIR"):
                        self.search.append(
                            os.path.join(self.cwd, self.variable("NGSPICE_INPUT_DIR"))
                        )
                if scan.references or section is not None:
                    children = [
                        _Request(child, kind, path, logical_dir, line, corner)
                        for line, kind, child, corner in _selected(scan, section)
                    ]
                    pending.extend(reversed(children))
            except (ValueError, OSError) as exc:
                raise FingerprintError(f"{context} -> {request.path}: {exc}") from exc


def fingerprint_manifest[P: PathArg](
    path: PathArg,
    *,
    dialect: str = "auto",
    mode: str = "checksum",
    command: Command | str | Sequence[str] | None = None,
    search_paths: Sequence[PathArg] = (),
    env: Mapping[str, str] | None = None,
    env_vars: Sequence[str] = (),
    simulator_version: str | None = None,
    cwd: PathArg | None = None,
    cache: PathArg | None = None,
    path_aliases: Mapping[P, str] | None = None,
) -> dict[str, Any]:
    """Resolve direct and nested file references and return a deterministic manifest.

    Resolve top-level arguments against cwd, which defaults to the current
    directory. Relative directives inside a file reached through a symlink
    resolve beside the symlink's parent directory while content identity and
    deduplication use the resolved target path. An explicit environment mapping
    replaces the process environment. env_vars adds scalar variables to track
    even if they never occur in a path. The optional SQLite cache stores
    unresolved references and section boundaries, independent of lookup order.
    path_aliases maps directory or file prefixes to logical tokens (longest
    prefix first) before building the manifest and computing the digest, so
    cross-run and cross-machine cache keys stay portable.
    """
    if mode not in ("checksum", "metadata"):
        raise ValueError(f"unknown fingerprint mode {mode!r}")
    if command is not None and not isinstance(command, Command):
        command = parse_command(command)
    dialect = {
        "hsp": "hspice",
        "ng": "ngspice",
        "specter": "spectre",
        "lt": "ltspice",
    }.get(dialect.lower(), dialect.lower())
    if command:
        if dialect not in ("auto", command.simulator):
            raise ValueError(
                f"dialect {dialect!r} conflicts with {command.simulator} profile"
            )
        dialect = command.simulator
    environment = dict(os.environ if env is None else env)
    cwd = os.path.abspath(cwd) if cwd is not None else os.getcwd()
    aliaser = _PathAliaser(path_aliases, cwd) if path_aliases else None
    with closing(sqlite3.connect(cache)) if cache is not None else nullcontext() as db:
        inputs = _Inputs(mode, db)
        walk = _Walk(inputs, environment, cwd)
        for name in env_vars:
            walk.used[name] = environment.get(name)
        walk.search.extend(
            os.path.join(cwd, walk.expand(os.fspath(d))) for d in search_paths
        )
        top = os.fspath(path)
        roots = [_Request(top, "netlist")]
        if command:
            for arg in command.arguments:
                if arg.value is None:
                    continue
                # Variables in a macro or scalar setting can change a run
                # even if no literal include uses them.
                if arg.role in {"define", "setting", "unknown"} and "$" in arg.value:
                    walk.expand(arg.value)
                if arg.role == "search":
                    walk.search.append(os.path.join(cwd, walk.expand(arg.value)))
                elif arg.role in {"netlist", "verilog", "leaf"}:
                    roots.append(_Request(arg.value, arg.role))
        walk.walk(roots, dialect)
        if db:
            db.commit()
        profile = command.profile if command else None
        if profile is None and walk.dialect in {"ngspice", "hspice", "spectre"}:
            profile = parse_command([], simulator=walk.dialect).profile
        if aliaser is None:
            command_argv = command.argv if command else None
            working_directory = cwd if command else None
            used_env = walk.used
            search_dirs = walk.search
            files = sorted(inputs.files.values(), key=lambda item: item["path"])
            references = walk.edges
        else:
            command_argv = (
                tuple(aliaser.alias_token(tok) for tok in command.argv)
                if command
                else None
            )
            working_directory = aliaser.alias_path(cwd) if command else None
            used_env = {
                name: aliaser.alias_path(value) if value is not None else None
                for name, value in walk.used.items()
            }
            search_dirs = [aliaser.alias_path(d) for d in walk.search]
            files = sorted(
                (
                    {**item, "path": aliaser.alias_path(item["path"])}
                    for item in inputs.files.values()
                ),
                key=lambda item: (
                    item["path"],
                    item.get("digest", ""),
                    item.get("size", -1),
                    item.get("mtime_ns", -1),
                ),
            )
            references = [
                {
                    **edge,
                    "parent": (
                        aliaser.alias_path(edge["parent"])
                        if edge["parent"] is not None
                        else None
                    ),
                    "path": aliaser.alias_path(edge["path"]),
                }
                for edge in walk.edges
            ]
        manifest = {
            "schema": _SCHEMA,
            "mode": mode,
            "dialect": walk.dialect,
            "fallback": dialect,
            "profile": profile,
            "simulator_version": simulator_version,
            "command_digest": _hash(command_argv) if command_argv is not None else None,
            "working_directory": working_directory,
            "environment": {name: _hash(value) for name, value in used_env.items()},
            "search_paths": search_dirs,
            "files": files,
            "references": references,
        }
    return {"fingerprint": _hash(manifest), **manifest}


def fingerprint(path: PathArg, **options: Any) -> str:
    """Return a single BLAKE3 key. See fingerprint_manifest for keyword options."""
    return fingerprint_manifest(path, **options)["fingerprint"]

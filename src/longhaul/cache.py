"""Cache keys, input file closure, atomic publish and append-only stores."""

import dataclasses
import datetime
import errno
import fcntl
import functools
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import spice_tools

import longhaul
from longhaul.catalog import lef_cell_candidates
from longhaul.config import (
    Config, dealias_path, dealias_text, merges_devices_by_default, reduce_merge_overrides,
)
from longhaul.errors import ConfigError
from longhaul.lef_read import lef_digests, parse_lef_files
from longhaul.liberty import LibertyCache, find_libraries, liberty_cell_pattern
from longhaul.magic_cap import technology_files
from longhaul.measure import measure_to_json, signal_to_json
from longhaul.model import RouteInputs, WireModel, applied_vdd, end_spec
from longhaul.run_dir import current_run_paths, pinned_run_paths
from longhaul.spice_read import parse_spice, spice_references

if TYPE_CHECKING:
    from longhaul.tech import Tech

_PATH = r"""(?P<path>"[^"]+"|'[^']+'|\S+)"""
_INCLUDE = re.compile(rf"^\s*\.(?P<directive>include|inc)\s+{_PATH}", re.I)
# `.lib <file> <section>` has two arguments; `.lib <name>` is a section header.
_LIB = re.compile(rf"^\s*\.(?P<directive>lib)\s+{_PATH}\s+[^$;*\s]\S*", re.I)
_PRE_OSDI = re.compile(r"^(\s*pre_osdi\s+)(\S+)(.*)$", re.I)


def spice_file_reference(line: str) -> tuple[str, Path, tuple[int, int]] | None:
    """The directive, filename and span of the filename on a generated deck line.

    This scans longhaul's own deck text (for example to rewrite staged deck
    paths); collateral SPICE files are read through `spice_tools`, never here.
    """
    match = _INCLUDE.match(line) or _LIB.match(line)
    if match is None:
        return None
    filename = match["path"]
    if filename[0] in "\"'" and filename[-1] == filename[0]:
        filename = filename[1:-1]
    return match["directive"].lower(), Path(filename), match.span("path")


def _stamp(path: Path) -> tuple[int, ...]:
    """The identity a cached read is keyed on: any edit, replacement or
    metadata touch changes at least one field, so nothing stale survives."""
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def file_closure(paths: Iterable[Path]) -> list[Path]:
    """The given files plus every file they include, recursively, sorted.

    Include cards come from the `spice_tools` parse. An included file that
    does not exist is listed but not read; a symlink keeps its filename and
    directory while its content is followed.
    """
    seen: set[Path] = set()
    todo = [Path(p) for p in paths]
    while todo:
        source = todo.pop()
        # ngspice resolves a relative directive beside the path it opened, so
        # keep a symlink's filename and directory while following its content.
        path = source.parent.resolve() / source.name
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            doc = parse_spice(path)
            todo.extend(path.parent / ref for ref in spice_references(doc))
    return sorted(seen)


def _raw_digest(path: Path) -> str:
    try:
        info = path.stat()
    except FileNotFoundError:
        return "missing"
    if not stat.S_ISREG(info.st_mode):
        return "missing"
    stamp = _stamp(path)
    return "sha256:" + _file_digest(path, stamp)


@functools.lru_cache(maxsize=8192)
def _file_digest(path: Path, stamp: tuple[int, ...]) -> str:
    """Memoize raw content by identity so a run can recheck assets cheaply."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def configured_file_keys(cfg: Config, wire_rc_backend=None) -> list[tuple[Path, str]]:
    """Every file the config names that a simulation or extraction reads, with
    the config key that named it, so a missing file can say where it came from.

    The active wire-RC backend's `input_files()` join them, deduplicated by
    resolved path with the first role winning; no backend is built just to
    ask when `wire_rc_backend` is None."""
    keys = [
        *((p, "lef.files") for p in cfg.lef_files),
        *((p, "spice.netlists") for p in cfg.netlists),
        *((m.path, f"spice.models[{i}].path") for i, m in enumerate(cfg.models)),
        *((p, "spice.lpe.prebuilt_libraries") for p in cfg.lpe_prebuilt_libraries),
        *((p, "spice.osdi") for p in cfg.osdi),
    ]
    if cfg.magic_tech is not None:
        keys.append((cfg.magic_tech, "rc.magic_tech"))
    if cfg.magicrc is not None:
        keys.append((cfg.magicrc, "rc.magicrc"))
    if wire_rc_backend is not None:
        seen = {Path(p).resolve() for p, _key in keys}
        for path, key in wire_rc_backend.input_files():
            identity = Path(path).resolve()
            if identity in seen:
                continue
            seen.add(identity)
            keys.append((Path(path), key))
    return keys


def configured_files(cfg: Config, wire_rc_backend=None) -> list[Path]:
    """Every file the config names that a simulation or extraction reads."""
    return [path for path, _key in configured_file_keys(cfg, wire_rc_backend)]


def check_configured_files(cfg: Config, wire_rc_backend=None) -> None:
    for path, key in configured_file_keys(cfg, wire_rc_backend):
        if not path.is_file():
            raise ConfigError(f"configured file does not exist: {path} ({key})")


def prebuilt_sources(cfg: Config) -> list[Path]:
    """Every prebuilt SPICE source in the configured search directories.

    A cell is read from the first directory that holds `<cell>.spice`, so the
    directories' order is part of the identity even when the set of files is
    the same. A missing directory simply contributes no sources; extraction
    falls back to Magic.
    """
    return [path for directory in cfg.lpe_prebuilt
            for path in sorted(Path(directory).glob("*.spice")) if path.is_file()]


def input_file_hashes(cfg: Config, liberty_cache: LibertyCache | None = None,
                      workers: int | None = None,
                      wire_rc_backend=None,
                      liberty_index_dir: Path | None = None,
                      cancel=None) -> dict[str, str]:
    """Content digest of every file a simulation reads, keyed by absolute path.

    Liberty, LEF and SPICE collateral come from their parsers' BLAKE3 digests;
    everything else (OSDI, GDS, Magic tech files, the reducer binary) is hashed
    raw with sha256. Prebuilt LPE sources and everything they include are part
    of the snapshot: they replace an extraction, so changing one changes what a
    cell simulates. A fired `cancel` raises `Cancelled` between files.
    """
    from longhaul.ngspice import raise_if_cancelled

    check_configured_files(cfg, wire_rc_backend)
    cache = LibertyCache() if liberty_cache is None else liberty_cache
    found = find_libraries(cfg)
    liberty_paths = [path for path, _vth in found]
    pinned = workers if workers else (cfg.liberty_workers or None)
    candidates = lef_cell_candidates(cfg, parse_lef_files(cfg.lef_files))
    docs = cache.parse(liberty_paths, pinned, cancel=cancel,
                       cell_regex=liberty_cell_pattern(cfg, cells=candidates),
                       skip_kinds=cfg.liberty_skip_kinds,
                       index_dir=liberty_index_dir)
    hashes: dict[str, str] = {}
    seen: set[Path] = set()

    def add(path: Path, digest: str) -> None:
        identity = path.resolve()
        if identity in seen:
            return
        seen.add(identity)
        hashes[str(path)] = digest

    for path, doc in zip(liberty_paths, docs):
        add(Path(path).resolve(), doc.digest)
    for path, digest in lef_digests(cfg.lef_files).items():
        add(path, digest)
    closure = file_closure([*cfg.netlists, *(m.path for m in cfg.models),
                            *prebuilt_sources(cfg), *cfg.lpe_prebuilt_libraries])
    for path in closure:
        raise_if_cancelled(cancel)
        add(path, parse_spice(path).digest if path.is_file() else "missing")
    raw_files = list(cfg.osdi)
    if cfg.magic_tech is not None:
        raw_files.append(cfg.magic_tech)
    raw_files += [p for p in (cfg.lpe_gds,) if p is not None]
    if cfg.magicrc is not None:
        raw_files += technology_files(cfg.magicrc)
    if cfg.reduce_algorithm != "none" and cfg.reduce_binary is not None:
        raw_files.append(cfg.reduce_binary)
    if wire_rc_backend is not None:
        raw_files += [path for path, _key in wire_rc_backend.input_files()]
    for path in raw_files:
        raise_if_cancelled(cancel)
        resolved = Path(path).resolve()
        add(resolved, _raw_digest(resolved))
    return dict(sorted(hashes.items()))


def _digest(value) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _plain(value):
    """A JSON-ready copy of a TOML value: tables and lists recursively,
    dates/times as ISO text, paths as strings."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return value


def reduction_settings(cfg: Config) -> dict:
    """The cell-netlist reduction inputs: the probe key's `reduce` entry and the
    Tech's netlist memo key, so a variant with other settings builds its own."""
    return {"algorithm": cfg.reduce_algorithm, "tau": cfg.reduce_tau,
            "max_fill": cfg.reduce_max_fill, "r_threshold": cfg.reduce_r_threshold,
            "short_body_to_rail": cfg.reduce_short_body_to_rail,
            "binary": str(cfg.reduce_binary),
            **reduce_merge_overrides(cfg.reduce_algorithm, **cfg.reduce_merge_options())}


def _config_settings(tech: "Tech") -> dict:
    """The config-only settings and tool identities that change a simulation."""
    cfg = tech.cfg
    return {
        "below_scale": dataclasses.asdict(cfg.below_scale),
        "above_scale": dataclasses.asdict(cfg.above_scale),
        "shield_tap_um": cfg.shield_tap_um,
        "delay_target_swing_pct": cfg.delay_target_swing_pct,
        "mesh": cfg.mesh,
        "mesh_rc_fraction": {"default": cfg.mesh_rc_fraction.default,
                             "layers": dict(cfg.mesh_rc_fraction.layers)},
        "mesh_pieces": cfg.mesh_pieces,
        "accurate_mesh": cfg.accurate_mesh,
        "stimulus_ramp_ns": cfg.stimulus_ramp_ns,
        "tran_step_ps": cfg.tran_step_ps,
        "tran_step_auto": cfg.tran_step_auto,
        "tran_step_scale": cfg.tran_step_scale,
        "tran_step_divisor": {"default": cfg.tran_step_divisor.default,
                              "layers": dict(cfg.tran_step_divisor.layers)},
        "rc_corner": cfg.rc_corner,
        "rc_backend": cfg.rc_backend,
        "rc_options": _plain(cfg.rc_options),
        "magic_style": cfg.magic_style,
        "tc_reference_c": cfg.tc_reference_c,
        "tc1_ppm_per_k": dict(cfg.tc1_ppm_per_k),
        "magic_layers": dict(cfg.magic_layers),
        "magic_vias": dict(cfg.magic_vias),
        "end_load": {"family": cfg.end_load_family, "drive": cfg.end_load_drive},
        "polarity": {"policy": cfg.polarity_policy, "family": cfg.restore_family,
                     "drive": cfg.restore_drive, "fanout": cfg.restore_fanout},
        "decap_regex": cfg.decap_regex,
        # Load-time metadata: these reshape the catalog or the layer stack, so
        # the revision must move for begin_run() to reload them.
        "liberty_skip_kinds": sorted(set(cfg.liberty_skip_kinds)),
        "cell_regex": cfg.cell_regex,
        "boundary_regex": cfg.boundary_regex,
        "rail_pins": dict(sorted(cfg.rail_pins.items())),
        "lef_ignore_layers": sorted(set(cfg.lef_ignore_layers)),
        "ir_window_pct": [cfg.ir_window_start_pct, cfg.ir_window_end_pct],
        "lpe_gds": str(cfg.lpe_gds),
        "lpe_prebuilt": [str(Path(d).resolve()) for d in cfg.lpe_prebuilt],
        "lpe_prebuilt_libraries": [str(p) for p in cfg.lpe_prebuilt_libraries],
        "reduce": reduction_settings(cfg),
        # Resolved sections reach the key via the deck text; contents via file_hashes.
        "models": [{"path": str(m.path), "section": m.section,
                    "corners": list(m.corners), "vths": list(m.vths)} for m in cfg.models],
        "simulator_args": list(cfg.simulator_args),
        "deck_lines": list(cfg.deck_lines),
        "pvt": dataclasses.asdict(tech.pvt),
        "ngspice_id": tech.ngspice_id,
        "magic_id": tech.magic_id,
        "version": longhaul.__version__,
    }


def run_settings(tech: "Tech") -> dict:
    """The probe key's inputs other than the route, N and the deck digests, with the file
    hashes reduced to one digest, plus the config path. Recorded with every probe and solve."""
    backend = getattr(tech, "wire_rc_backend", None)
    settings = _config_settings(tech)
    policy = tech.cfg.reduce_merge_options()
    if policy["merge_devices"] is None:
        policy["merge_devices"] = merges_devices_by_default(tech.cfg.reduce_algorithm)
    policy["merge_key_params"] = list(policy["merge_key_params"])
    settings["reduce"].update(policy)
    return {**settings, "files_sha256": _digest(tech.file_hashes),
            "config": str(Path(tech.cfg.path).resolve()),
            "wire_rc_backend_identity": getattr(backend, "identity", None),
            "technology_revision": getattr(tech, "revision", None)}


# Bumped when what a technology revision covers changes, so a revision taken by
# an older longhaul can never be compared with one taken by a newer one.
TECH_REVISION_VERSION = 13  # mesh and step rule settings


def technology_revision(tech: "Tech") -> str:
    """The identity of the technology one logical run reads.

    It covers the content of every configured file with everything those files
    include, both tool builds, and the config-only settings that reach a
    simulation. A run keys every probe on the revision it started with, so a
    result is never published under an identity its inputs no longer have.
    """
    return _digest({
        "version": TECH_REVISION_VERSION,
        "files": tech.file_hashes,
        "ngspice_id": tech.ngspice_id,
        "magic_id": tech.magic_id,
        "wire_rc_backend": tech.wire_rc_backend.identity,
        "transient_backend": tech.transient_backend.identity,
        "settings": _config_settings(tech),
    })


def changed_inputs(tech: "Tech") -> tuple[str, ...]:
    """The files whose content no longer matches the snapshot the run's technology
    revision was taken from, transitive includes included. A file that appeared
    inside the closure counts as changed; so does one that left it."""
    # No compute `workers` here: input_file_hashes must honour [liberty]
    # workers and the memory-sized pool, not the study's width.
    cache_dir = getattr(tech, "cache_dir", None)
    live = input_file_hashes(
        tech.cfg, liberty_cache=getattr(tech, "liberty_cache", None),
        wire_rc_backend=getattr(tech, "wire_rc_backend", None),
        liberty_index_dir=(tech.cfg.liberty_index_dir
                           or (Path(cache_dir) / "liberty-index"
                               if cache_dir is not None else None)))
    frozen = tech.file_hashes
    changed = {path for path, digest in live.items() if frozen.get(path) != digest}
    changed |= {path for path in frozen if path not in live}
    return tuple(sorted(changed))


# Bumped when what a run fingerprint covers changes, so a fingerprint taken by an
# older longhaul is never compared with one taken by a newer one.
RUN_FINGERPRINT_VERSION = 8  # bumped for mesh and step rule keys


def run_fingerprint(tech: "Tech", *, sigma: float | None = None) -> str:
    """The identity of the resolved run inputs, recorded beside the probe identity.

    A probe key follows the decks a probe actually simulates. This covers what a
    run resolves its work from instead: how far the stage scan may go, the
    variation multiplier, the defaults and grids every route inherits, and the
    technology revision. A change here makes a recorded study a different
    experiment even when every probe it used is still valid and reusable.
    """
    cfg = tech.cfg
    return _digest({
        "version": RUN_FINGERPRINT_VERSION,
        "technology_revision": getattr(tech, "revision", None),
        "variation": {
            "sigma": cfg.variation_sigma if sigma is None else sigma,
        },
        "stage_scan": {
            "max_stages": cfg.max_stages,
            "default_max_tran_ns": cfg.default_max_tran_ns,
            "max_tran_step_ns": cfg.max_tran_step_ns,
            "max_tran_range_ns": list(cfg.max_tran_range_ns),
            "stimulus_ramp_ns": cfg.stimulus_ramp_ns,
        },
        "defaults": {
            "default_length_um": cfg.default_length_um,
            "default_family": cfg.default_family,
            "default_drive": cfg.default_drive,
            "layer": cfg.layer,
            "below_layer": cfg.below_layer,
            "above_layer": cfg.above_layer,
            "via_cuts_default": cfg.via_cuts_default,
            "end_load_enabled": cfg.end_load_enabled,
            "decap_default_cell": cfg.decap_default_cell,
            "decap_count_default": cfg.decap_count_default,
            "decap_neighbors_default": cfg.decap_neighbors_default,
        },
        "grid": {
            "length_step_um": cfg.length_step_um,
            "via_cut_choices": list(cfg.via_cut_choices),
            "width_factor": dataclasses.asdict(cfg.width_factor),
            "spacing_factor": dataclasses.asdict(cfg.spacing_factor),
            "below_scale": dataclasses.asdict(cfg.below_scale),
            "above_scale": dataclasses.asdict(cfg.above_scale),
            "below_density": dataclasses.asdict(cfg.below_density),
            "above_density": dataclasses.asdict(cfg.above_density),
            "supply_pin_ohms": dataclasses.asdict(cfg.supply_pin_ohms),
            "vdd_boost_pct": dataclasses.asdict(cfg.vdd_boost_pct),
            "decap_count_max": cfg.decap_count_max,
            "decap_pin_ohms": dataclasses.asdict(cfg.decap_pin_ohms),
        },
    })


# The decks are hashed with this stop time in place of the estimate, so a better estimate
# (or a retry's longer stop time) does not change the key.
_KEY_TSTOP_S = 1.0
# Bumped whenever what the probe key covers, or any post-processing code, changes.
PROBE_KEY_VERSION = 11  # measured coarse step/mesh rules

# Bumped whenever the measured-drive deck, its measured fields or the drive
# algorithm changes.
DRIVE_KEY_VERSION = 2


def deck_digest(text: str) -> str:
    """The sha256 of a deck with comment and blank lines removed.

    The title is a comment line too, so a reworded header, added notes or
    changed whitespace never changes the key; any element, card or `$&`
    substitution line stays in the digest.
    """
    lines = [line for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith("*")]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


_CELL_DIGESTS: dict[tuple[str, str], str] = {}
_CELL_DIGESTS_LOCK = threading.Lock()


def _jsonable(value):
    """A deterministic JSON-ready view of a cell field, dataclasses included."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name))
                for f in dataclasses.fields(value)}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        # Iteration order follows the hash seed; sorting keeps keys equal across processes.
        return sorted((_jsonable(item) for item in value), key=repr)
    if hasattr(value, "__dict__"):
        return {"type": type(value).__name__,
                **{key: _jsonable(item) for key, item in sorted(vars(value).items())}}
    # A repr can carry a memory address, which would change the key per process.
    raise TypeError(f"cannot key a cell field of type {type(value).__name__}")


def _cell_digest(cell, revision: str | None) -> str:
    """Digest of every field of a Cell, its variation tables included.

    Memoised per (technology revision, cell name); a stand-in with no revision
    computes it each time so a changed catalog is never hidden behind a stale
    memo entry.
    """
    if revision is None:
        return _digest(_jsonable(cell))
    key = (revision, cell.name)
    with _CELL_DIGESTS_LOCK:
        cached = _CELL_DIGESTS.get(key)
    if cached is not None:
        return cached
    digest = _digest(_jsonable(cell))
    with _CELL_DIGESTS_LOCK:
        _CELL_DIGESTS[key] = digest
    return digest


def _deck_paths(deck) -> tuple[list[Path], list[Path]]:
    """The deck's SPICE references and its raw pre_osdi binaries."""
    spice_paths = [Path(path) for path in deck.includes]
    spice_paths += [Path(model.path) for model in deck.models]
    osdi_paths = []
    for line in deck.text.splitlines():
        reference = spice_file_reference(line)
        if reference is not None:
            spice_paths.append(reference[1])
            continue
        match = _PRE_OSDI.match(line)
        if match is not None:
            token = match.group(2)
            if len(token) >= 2 and token[0] in "\"'" and token[-1] == token[0]:
                token = token[1:-1]
            osdi_paths.append(Path(token))
    return spice_paths, osdi_paths


def _deck_file_paths(deck) -> list[Path]:
    """Every file the deck text or its metadata names: includes, models, pre_osdi."""
    spice_paths, osdi_paths = _deck_paths(deck)
    return spice_paths + osdi_paths


def _deck_files_with_fingerprint(
    deck_text: str,
    *,
    dialect: str,
    cache_prefix: str | None,
) -> dict[str, str]:
    """Transitive input digests for `deck_text` via `spice_tools.fingerprint_manifest`.

    Uses section-aware `.lib`/Spectre `include` traversal, symlink parent
    preservation, ngspice `pre_osdi` detection, and `path_aliases` so cache-root
    paths canonicalize to `$LONGHAUL_CACHE`. Raises `FingerprintError` if a
    referenced file is missing or unparseable.
    """
    aliases = {cache_prefix: "$LONGHAUL_CACHE"} if cache_prefix is not None else None
    suffix = ".scs" if dialect == "spectre" else ".sp"
    with tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False) as tmp:
        tmp.write(deck_text)
        tmp_path = Path(tmp.name)
    try:
        resolved_tmp = str(tmp_path.resolve())
        aliased_tmp = resolved_tmp
        if cache_prefix is not None and resolved_tmp.startswith(cache_prefix + os.sep):
            aliased_tmp = "$LONGHAUL_CACHE" + resolved_tmp[len(cache_prefix):]
        manifest = spice_tools.fingerprint_manifest(
            tmp_path,
            dialect=dialect,
            mode="checksum",
            path_aliases=aliases,
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    return {
        item["path"]: item["digest"]
        for item in manifest["files"]
        if item["path"] not in (resolved_tmp, aliased_tmp)
    }


def _deck_digest_and_files(tech: Tech, deck) -> tuple[str, dict[str, str]]:
    """Canonical deck digest and transitive inputs for probe, drive and seed keys.

    A generated netlist lives under a different cache root in each run.
    Preserve its relative name and content, resolving asset aliases first.
    Uses `spice_tools.fingerprint_manifest` for section-aware transitive SPICE
    and `pre_osdi` closures, falling back to `file_closure` + `_raw_digest`
    only when a referenced file is missing (for synthetic unit-test decks).
    """
    cache_dir = getattr(tech, "cache_dir", None)
    cache_prefix = (str(Path(cache_dir).resolve())
                    if cache_dir is not None else None)

    def cache_token_text(text: str) -> str:
        if cache_prefix is None:
            return text
        return text.replace(cache_prefix + os.sep, "$LONGHAUL_CACHE" + os.sep)

    def cache_token_path(path: str) -> str:
        if cache_prefix is None:
            return path
        if path == cache_prefix:
            return "$LONGHAUL_CACHE"
        if path.startswith(cache_prefix + os.sep):
            return "$LONGHAUL_CACHE" + path[len(cache_prefix):]
        return path

    dealiased_text = dealias_text(deck.text)
    cache_text = cache_token_text(dealiased_text)
    cfg = getattr(tech, "cfg", None)
    is_spectre = (
        getattr(cfg, "simulator", "") == "spectre"
        or "simulator lang=spectre" in dealiased_text
    )
    dialect = "spectre" if is_spectre else "ngspice"
    files: dict[str, str] | None = None
    try:
        files = _deck_files_with_fingerprint(
            dealiased_text, dialect=dialect, cache_prefix=cache_prefix)
    except (spice_tools.FingerprintError, OSError, ValueError):
        files = None
    if files is None:
        files = {}
        spice_paths, osdi_paths = _deck_paths(deck)
        canonical_refs = [dealias_path(path) for path in spice_paths]
        for path in file_closure(canonical_refs):
            canonical = dealias_path(path)
            files[cache_token_path(str(canonical))] = parse_spice(canonical).digest \
                if canonical.is_file() else "missing"
        for path in osdi_paths:
            normalized = dealias_path(path.parent.resolve() / path.name)
            files.setdefault(cache_token_path(str(normalized)), _raw_digest(normalized))
    else:
        # Include any metadata-only references not literally emitted in deck.text
        # (e.g. synthetic decks in tests). Compare resolved paths because
        # fingerprint_manifest deduplicates symlinks by realpath.
        spice_paths, osdi_paths = _deck_paths(deck)
        extra_refs = [
            dealias_path(path)
            for path in spice_paths
            if cache_token_path(str(dealias_path(path).resolve())) not in files
            and cache_token_path(str(dealias_path(path))) not in files
        ]
        if extra_refs:
            for path in file_closure(extra_refs):
                canonical = dealias_path(path)
                key = cache_token_path(str(canonical))
                if (key not in files
                        and cache_token_path(str(canonical.resolve())) not in files):
                    files[key] = parse_spice(canonical).digest \
                        if canonical.is_file() else "missing"
        for path in osdi_paths:
            normalized = dealias_path(path.parent.resolve() / path.name)
            resolved_key = cache_token_path(str(normalized.resolve()))
            key = cache_token_path(str(normalized))
            if resolved_key not in files and key not in files:
                files[key] = _raw_digest(normalized)
    files = dict(sorted(files.items()))
    return deck_digest(cache_text), files


def deck_key_inputs(tech: Tech, deck) -> tuple[dict, dict[str, str]]:
    """Include measurements evaluated outside the simulator, even when
    their definitions appear only in comments in the rendered deck."""
    digest, files = _deck_digest_and_files(tech, deck)
    return {
        "sha256": digest,
        "derate": deck.derate,
        "names": list(deck.names),
        "optional": list(deck.optional),
        "tran_step_ps": deck.tran_step_ps,
        "measures": [measure_to_json(measure) for measure in deck.measures],
        "waveform": [signal_to_json(signal) for signal in deck.waveform],
    }, files


def probe_key_parts(tech: Tech, route: RouteInputs, n_stages: int,
                    wire: WireModel | None = None,
                    end=None,
                    netlists: Mapping[str, Path] | None = None,
                    max_tran_ns: float | None = None,
                    drive_ohms: float | None = None,
                    coarse_tran_s: Mapping[int, float] | None = None) -> dict:
    """The plain dict a probe key is the digest of.

    Four parts cover exactly what determines a stored ProbeResult: the
    simulator identity, each deck's text and measurement/waveform metadata, the
    content closure of every file those decks read, and the inputs longhaul's
    own post-processing reads outside the simulator.
    """
    from longhaul.probe import stage_sources  # probe imports cache at module load

    if wire is None:
        wire = tech.wire(route)
    if end is None:
        end = end_spec(tech.cfg, tech.catalog, route)
    if netlists is None:
        netlists = tech.cell_netlists(tech.cells_for(route, end))
    if drive_ohms is None:
        drive_ohms = tech.drive_ohms(tech.catalog.get(route.vth, route.family, route.drive))
    decks: dict[str, dict] = {}
    files: dict[str, str] = {}
    edges = ("cycle",)
    for edge in edges:
        # Pin the tech's explicit run while the deck is built, so asset
        # aliases land under its assets_dir, never the ambient run's. The
        # digest below dealiases anyway: the run-id must not key the probe.
        with pinned_run_paths(getattr(tech, "run", None)):
            deck = tech.transient_backend.build_deck(
                tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
                _KEY_TSTOP_S, end=end, netlists=netlists, max_tran_ns=max_tran_ns,
                drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)
        decks[edge], inputs = deck_key_inputs(tech, deck)
        files.update(inputs)

    cell_map = {cell.name: cell for cell in tech.cells_for(route, end)}
    for cell, _load_f in stage_sources(tech, route, n_stages, wire, end):
        cell_map.setdefault(cell.name, cell)
    revision = getattr(tech, "revision", None)
    cells = {name: _cell_digest(cell_map[name], revision)
             for name in sorted(cell_map)}
    wire_post = dataclasses.asdict(wire)
    # Shield resistance is already captured by the deck and never used in
    # post-processing. Keep existing keys for routes whose deck is unchanged.
    for name in ("neighbor_r_ohm_per_um", "c_below_f_per_um", "c_above_f_per_um", "c_sub_f_per_um",
                 "below_scale", "above_scale"):
        wire_post.pop(name, None)
    route_post = dataclasses.asdict(route)
    if route.decap_count == 0:
        route_post["decap_cell"] = ""
        route_post["decap_pin_ohms"] = 0.0
        route_post["decap_neighbors"] = False
    else:
        decap = tech.catalog.resolve_decap(route.decap_cell)
        if decap is not None:
            route_post["decap_cell"] = decap.name
    post = {
        "route": route_post,
        # The applied supply is also named outright (it is already in the
        # route dict): the deck at a boost is a different simulation, and
        # the key must say so twice over rather than once by accident.
        "vdd_boost_pct": route.vdd_boost_pct,
        "applied_vdd": applied_vdd(tech.pvt.voltage, route.vdd_boost_pct),
        "simulator_args": list(getattr(tech.cfg, "simulator_args", ())),
        "n_stages": n_stages,
        "max_tran_ns": max_tran_ns,
        "pvt": dataclasses.asdict(tech.pvt),
        "th": dataclasses.asdict(tech.th),
        "wire": wire_post,
        "end": {
            "kind": end.kind,
            "cell": None if end.cell is None else end.cell.name,
            "fanout": end.fanout,
        },
        "cells": cells,
    }
    return {
        "key_version": PROBE_KEY_VERSION,
        "longhaul": longhaul.__version__,
        "simulator": tech.transient_backend.identity,
        "decks": decks,
        "files": files,
        "post": post,
    }


def drive_key_parts(tech: Tech, cell, deck, *,
                    simulator_args: Sequence[str] = ()) -> dict:
    """The canonical key parts of one cell's measured drive deck.

    Uses the same alias/cache canonicalisation and file-closure hashing as the
    probe key, so a run under another root or an attached `--cache-from` run
    computes the same key for the same cell and inputs.
    """
    digest, files = _deck_digest_and_files(tech, deck)
    revision = getattr(tech, "revision", None)
    return {
        "key_version": DRIVE_KEY_VERSION,
        "longhaul": longhaul.__version__,
        "cell": {"name": cell.name, "digest": _cell_digest(cell, revision)},
        "deck": {
            "sha256": digest,
            "edge": deck.edge,
            "names": list(deck.names),
            "optional": list(deck.optional),
            "tran_step_ps": deck.tran_step_ps,
        },
        "files": files,
        "pvt": dataclasses.asdict(tech.pvt),
        "stimulus_ramp_ns": getattr(tech.cfg, "stimulus_ramp_ns", 0.03),
        "simulator": tech.transient_backend.identity,
        "simulator_args": list(simulator_args),
    }


def probe_key(tech: "Tech", route: RouteInputs, n_stages: int,
              wire: WireModel | None = None,
              end=None,
              netlists: Mapping[str, Path] | None = None,
              max_tran_ns: float | None = None,
              drive_ohms: float | None = None,
              coarse_tran_s: Mapping[int, float] | None = None) -> str:
    """Cache key of a probe: the digest of `probe_key_parts(...)`."""
    return _digest(probe_key_parts(tech, route, n_stages, wire, end=end,
                                   netlists=netlists, max_tran_ns=max_tran_ns,
                                   drive_ohms=drive_ohms,
                                   coarse_tran_s=coarse_tran_s))


def default_cache_dir() -> Path:
    """The current run's cache directory under the launch umbrella
    (`<umbrella>/runs/<run-id>/cache`). XDG and the home cache are never
    consulted."""
    return current_run_paths().cache_dir.resolve()


STALE_STAGING_S = 3600.0


def remove_stale_staging(probes: Path, max_age_s: float = STALE_STAGING_S) -> None:
    """Remove `.staging-*` directories older than `max_age_s`, left by killed runs."""
    if not probes.is_dir():
        return
    cutoff = time.time() - max_age_s
    for path in probes.glob(".staging-*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except FileNotFoundError:
            pass  # another process removed or published it


def publish_atomic(staging: Path, final: Path) -> bool:
    """Rename `staging` to `final`. False (staging removed) if final exists."""
    if staging.parent != final.parent:
        raise ValueError(f"staging {staging} must be a sibling of {final}")
    try:
        os.rename(staging, final)
    except OSError as e:
        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
        shutil.rmtree(staging)
        return False
    return True


def append_jsonl(path: Path, record: dict) -> None:
    """Append one JSON line under an exclusive lock."""
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)

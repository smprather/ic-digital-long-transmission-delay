"""Load and validate the TOML config into a frozen Config."""

import atexit
import hashlib
import math
import os
import re
import shutil
import socket
import tempfile
import threading
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from longhaul.column_layout import OPTIMIZE_COLUMN_IDS, known_ids
from longhaul.errors import ConfigError
from longhaul.logging_setup import logger
from longhaul.run_dir import current_run_paths

DEFAULT_GUI_THEME = "longhaul"
GUI_THEMES = ("longhaul", "racing")
DEFAULT_GUI_TIME_UNIT = "auto"
GUI_TIME_UNITS = ("auto", "ps", "ns")
DEFAULT_GUI_LENGTH_UNIT = "um"
GUI_LENGTH_UNITS = ("auto", "um", "mm")


@dataclass(frozen=True)
class Range:
    default: float
    min: float
    max: float
    step: float  # sliders snap to min + k*step


@dataclass(frozen=True)
class LibertySource:
    regex: str
    vth: str


@dataclass(frozen=True)
class ModelLib:
    path: Path
    section: str  # keeps the {corner} template
    corners: tuple[str, ...] = ()  # empty: applies at every corner
    vths: tuple[str, ...] = ()  # empty: applies to every Vth (a common include)


@dataclass(frozen=True)
class ModelInclude:
    path: Path
    section: str  # already resolved for this run; spelling kept exactly


def resolve_models(models: Sequence[ModelLib], corner: str,
                   vths: Iterable[str]) -> tuple[ModelInclude, ...]:
    """The ordered model includes for one deck: the run corner and these Vths.

    Config order is kept; when two chosen entries resolve to the same
    (path, section) the first stays and later ones are dropped. Corner and
    Vth matching is exact and case-sensitive. The one substitution is the
    {corner} template in the section, lowered as before.
    """
    requested = tuple(vths)
    cornered = [m for m in models if m.corners]
    if cornered and not any(corner in m.corners for m in cornered):
        named = list(dict.fromkeys(c for m in cornered for c in m.corners))
        raise ConfigError(
            f"no [[spice.models]] entry for corner {corner}; "
            f"entries name corners {named}")
    at_corner = [m for m in models if not m.corners or corner in m.corners]
    if any(m.vths for m in models):
        mapped = {v for m in at_corner for v in m.vths}
        for vth in requested:
            if vth not in mapped:
                raise ConfigError(
                    f'no [[spice.models]] entry for Vth {vth} at corner {corner}; '
                    f'add one with vth = "{vth}"')
    wanted = set(requested)
    chosen = [ModelInclude(m.path, m.section.format(corner=corner.lower()))
              for m in at_corner if not m.vths or wanted.intersection(m.vths)]
    return tuple(dict.fromkeys(chosen))


def _default_pilot_host() -> str:
    """The local name pilots should use, avoiding a loopback-only FQDN.

    Some hosts map their FQDN to localhost; the kernel hostname is a better
    cluster-visible default when it is not itself a localhost name.
    """
    fqdn = socket.getfqdn()
    if fqdn.lower().startswith("localhost"):
        hostname = socket.gethostname()
        if hostname and not hostname.lower().startswith("localhost"):
            return hostname
    return fqdn


@dataclass(frozen=True)
class LsfSettings:
    """The optional LSF executor's site settings.

    Independent of the simulator configuration: an absent or disabled table
    leaves every operation local. When enabled, Solve, Sweep, Optimize and
    calibrate select it; with ``pilot_idle_min > 0`` their requests share a
    pool of pilot jobs, while ``pilot_idle_min = 0`` submits one job per
    simulation as before. The values are tuning knobs, not sizing guarantees.
    """

    enabled: bool
    queue: str
    project: str | None
    max_jobs: int  # pending plus running farm jobs: the window's total in the GUI, one study's in the CLI
    memory_mb: int
    timeout_s: float  # per job, queue wait included
    slots: int = 2  # edge processes, one host
    memory_limit_mb: int | None = None  # an enforced limit; the reservation is separate
    poll_interval_s: float = 5.0
    grace_s: float = 60.0  # shared-filesystem visibility after a job reports DONE
    env: tuple[str, ...] = ()  # names forwarded to the job; never their values
    select: str | None = None  # bare LSF resource expression, e.g. type==X86_64
    stage_inputs: bool = True  # false: jobs read the original files in place
    pilot_idle_min: float = 10.0  # pilot jobs exit after this long without work; 0 = one job per simulation
    pilot_host: str = field(default_factory=_default_pilot_host)  # address pilots connect to
    pilot_port: int = 0  # 0 = OS-chosen; a fixed port for firewalls
    pilot_pending_limit_min: float = 0.0  # bsub -ptl for pilots; 0 = off


# Every Liberty table kind longhaul never reads: the catalog reads only
# ocv_sigma tables (when present; skipped only if the user lists it), plus pin
# capacitances (scalars, not tables). cell_delay and transition tables are
# never read and are always skipped below. These are skipped at the byte level
# by default.
# The parser's family aliases for skip_kinds (its error message lists the same).
_SKIP_KIND_ALIASES = frozenset({
    "ccsn", "output_current", "ccst", "ccsp", "driver_waveform", "internal_power",
    "constraint", "ocv_sigma", "cell_delay", "transition", "retaining",
    "receiver_capacitance", "electromigration", "dynamic_current"})

DEFAULT_LIBERTY_SKIP_KINDS: tuple[str, ...] = (
    "ccsn", "output_current", "driver_waveform", "internal_power", "constraint",
    "ccst", "ccsp", "retaining", "receiver_capacitance", "electromigration",
    "dynamic_current", "cell_delay", "transition")

# Per-deck simulator timeout in minutes; 0 = no timeout.
DEFAULT_DECK_TIMEOUT_MIN = 10.0
# Fallback automatic transient step rule before any coarse measurement exists.
DEFAULT_TRAN_STEP_DIVISOR = 20.0
# Calibrated mesh RC fraction: each mesh piece's RC is at most this fraction of
# the worst measured stage transition (Metal1: 100 um pieces = 1.1% -> <=0.08%
# error; default 0.01).
DEFAULT_MESH_RC_FRACTION = 0.01
MESH_RC_FRACTION = DEFAULT_MESH_RC_FRACTION
DEFAULT_MESH = "auto"
DEFAULT_MESH_PIECES = 8  # fallback auto mesh pieces per stage without coarse data
ACCURATE_MESH_PIECES = 10  # accurate solve's minimum pieces per stage


@dataclass(frozen=True)
class LayerSetting:
    """A numeric setting shared by all layers, with optional per-layer overrides.

    Config files write either a scalar (`key = 20`) or a table whose `default`
    entry applies to layers without an override:
        [solve.tran_step_divisor]
        default = 20
        Metal1 = 40
    """

    default: float
    layers: dict[str, float] = field(default_factory=dict)

    def for_layer(self, layer: str) -> float:
        return self.layers.get(layer, self.default)


@dataclass(frozen=True)
class Config:
    path: Path
    liberty_search_paths: tuple[Path, ...]
    liberty_sources: tuple[LibertySource, ...]
    pvt_regex: str
    corner_names: dict[str, str]
    cell_regex: str
    default_family: str
    default_drive: int
    default_length_um: float
    mesh: str | float
    mesh_rc_fraction: LayerSetting
    length_step_um: float
    layer: str
    below_layer: str
    above_layer: str
    below_density: Range
    above_density: Range
    below_scale: Range
    above_scale: Range
    via_cut_choices: tuple[int, ...]
    via_cuts_default: int
    width_factor: Range
    spacing_factor: Range
    magic_tech: Path | None
    magicrc: Path | None
    magic_style: str | None
    rc_corner: str | None
    tc_reference_c: float | None
    magic_layers: dict[str, str]
    magic_vias: dict[str, str]
    tc1_ppm_per_k: dict[str, float]
    supply_pin_ohms: Range
    vdd_boost_pct: Range
    default_max_tran_ns: float
    max_tran_step_ns: float
    stimulus_ramp_ns: float
    max_tran_range_ns: tuple[float, float]
    max_stages: int
    tran_step_ps: float | None  # None when tran_step is "auto"
    tran_step_auto: bool
    tran_step_scale: float
    tran_step_divisor: LayerSetting
    delay_target_swing_pct: float
    ir_window_start_pct: float
    ir_window_end_pct: float
    end_load_enabled: bool
    end_load_family: str
    end_load_drive: int
    polarity_policy: str
    restore_family: str
    restore_drive: int
    restore_fanout: int
    lef_files: tuple[Path, ...]
    netlists: tuple[Path, ...]
    lpe_gds: Path | None
    lpe_prebuilt: tuple[Path, ...]
    reduce_algorithm: str
    reduce_tau: float
    reduce_max_fill: int
    reduce_r_threshold: float
    reduce_short_body_to_rail: bool
    reduce_binary: Path | None
    osdi: tuple[Path, ...]
    models: tuple[ModelLib, ...]
    variation_sigma: float
    execution_lsf: LsfSettings | None
    abort_on_failure: bool
    rail_pins: dict[str, str] = field(default_factory=dict)
    lpe_prebuilt_libraries: tuple[Path, ...] = ()
    liberty_workers: int = 0  # liberty.workers: 0 = automatic (memory-sized pool)
    liberty_skip_kinds: tuple[str, ...] = DEFAULT_LIBERTY_SKIP_KINDS
    # liberty.index_dir: shared cell-range index directory; None = the run's cache
    liberty_index_dir: Path | None = None
    simulator: str = "ngspice"  # spice.simulator: "ngspice" or "spectre"
    simulator_args: tuple[str, ...] = ()  # spice.simulator_args: extra simulator CLI options
    deck_lines: tuple[str, ...] = ()  # spice.deck_lines: extra SPICE lines inserted in every deck
    # spice.deck_timeout_min: per-deck simulator timeout in minutes; 0 = no timeout
    deck_timeout_min: float = DEFAULT_DECK_TIMEOUT_MIN
    rc_backend: str = "magic"  # rc.backend: "magic" or a "module:callable" site factory
    shield_tap_um: float = 50.0  # side_routes.shield_tap_um
    # solve.probe_window: minimum width of a stage-count search round; the
    # solve's slot budget widens it. Also not in the probe key.
    probe_window: int = 2
    local_max_jobs: int = 0  # execution.local_max_jobs: 0 uses automatic scheduling
    lef_ignore_layers: tuple[str, ...] = ()  # lef.ignore_layers: tech-LEF layers to drop
    boundary_regex: str = ""  # cells.boundary_regex: pre-driver & end-load cells
    vth_order: tuple[str, ...] = ()  # cells.vth_order: weakest -> strongest Vth flavors
    predriver: str = ""  # solve.predriver: selected pre-driver cell name (empty = default)
    # rc.options: backend-owned settings, read-only; {} when the table is absent.
    rc_options: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}))
    # Optional [decap] settings: regex matching decap cells, default cell ("auto"
    # = first matched cell), and integer count bounds (min is always 0).
    decap_regex: str = ""
    decap_default_cell: str = "auto"
    decap_count_default: int = 0
    decap_count_max: int = 0
    decap_pin_ohms: Range = field(
        default_factory=lambda: DEFAULT_DECAP_PIN_OHMS_RANGE)
    variation_sigma_max: float = 6.0
    reduce_merge_devices: bool | None = None
    reduce_merge_key_params: tuple[str, ...] = ()
    reduce_merge_bucket: int = 0
    reduce_merge_sort_param: str = ""
    # [gui]: desktop theme, display units, and Optimize results table columns;
    # never part of the simulation or keys.
    theme: str = DEFAULT_GUI_THEME
    time_unit: str = DEFAULT_GUI_TIME_UNIT
    length_unit: str = DEFAULT_GUI_LENGTH_UNIT
    optimize_column_order: tuple[str, ...] = ()
    optimize_hidden_columns: tuple[str, ...] = ()
    # Internal mesh overrides (never TOML keys): accurate solve's >=10 pieces
    # per stage, and the exact pieces per stage coarse/calibration decks use.
    accurate_mesh: bool = False
    mesh_pieces: int | None = None

    def reduce_merge_options(self) -> dict:
        return {
            "merge_devices": self.reduce_merge_devices,
            "merge_key_params": self.reduce_merge_key_params,
            "merge_bucket": self.reduce_merge_bucket,
            "merge_sort_param": self.reduce_merge_sort_param,
        }

    @property
    def config_dir(self) -> Path:
        """The directory holding the config file."""
        return self.path.parent

    def resolve_path(self, value: str | Path) -> Path:
        """`value` as an absolute path: `~`/$VARS expanded, relative paths
        resolved against the config file's directory."""
        return _asset(str(value), self.config_dir)


def _get(table: dict[str, Any], key: str, prefix: str) -> Any:
    dotted = f"{prefix}.{key}" if prefix else key
    if not isinstance(table, dict):
        raise ConfigError(f"config key {prefix or key} must be a table, got {table!r}")
    if key not in table:
        raise ConfigError(f"missing config key {dotted}")
    return table[key]


def _typed(value: Any, kind: str, dotted: str) -> Any:
    if kind == "str":
        ok = isinstance(value, str)
    elif kind == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif kind == "float":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif kind == "bool":
        ok = isinstance(value, bool)
    else:
        raise AssertionError(kind)
    if not ok:
        raise ConfigError(f"config key {dotted} must be {kind}, got {value!r}")
    return float(value) if kind == "float" else value


def _scalar(root: dict, dotted: str, kind: str) -> Any:
    *parents, key = dotted.split(".")
    table = root
    for i, name in enumerate(parents):
        table = _get(table, name, ".".join(parents[:i]))
    return _typed(_get(table, key, ".".join(parents)), kind, dotted)


def _table(root: dict, dotted: str) -> dict:
    parts = dotted.split(".")
    table = root
    for i, name in enumerate(parts):
        table = _get(table, name, ".".join(parts[:i]))
    if not isinstance(table, dict):
        raise ConfigError(f"config key {dotted} must be a table")
    return table


def _list(root: dict, dotted: str) -> list:
    *parents, key = dotted.split(".")
    value = _get(_table(root, ".".join(parents)), key, ".".join(parents))
    if not isinstance(value, list):
        raise ConfigError(f"config key {dotted} must be a list")
    return value


def _paths(root: dict, dotted: str, base: Path) -> tuple[Path, ...]:
    items = _list(root, dotted)
    for item in items:
        _typed(item, "str", dotted)
    return tuple(_asset(item, base) for item in items)


def _optional_paths(root: dict, dotted: str, base: Path) -> tuple[Path, ...]:
    """Paths of a key that may be omitted: an absent table or key means none."""
    table = root
    *parents, key = dotted.split(".")
    for part in parents:
        table = table.get(part)
        if not isinstance(table, dict):
            return ()
    if key not in table:
        return ()
    return _paths(root, dotted, base)


def _asset(text: str, base: Path) -> Path:
    """One configured path, absolute: `~` and $VARS expanded, and a relative
    path resolved against the directory of the config file that names it."""
    path = Path(os.path.expandvars(text)).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


PACKAGED_REDUCER = Path(__file__).resolve().parent / "demo" / "bin" / "spice-subckt-rc-reduce"


def _reducer(base: Path) -> Path:
    """The RC reducer: $LONGHAUL_REDUCER when set, else the vendored binary.

    The override lets a machine pick its own build (a local cargo target, or a
    distro package) without editing a shipped config."""
    override = os.environ.get("LONGHAUL_REDUCER", "").strip()
    if override:
        return _asset(override, base)
    return PACKAGED_REDUCER


REDUCE_ALGORITHMS: tuple[str, ...] = ("none", "ticer", "merge", "lump", "ideal-cell")


def merges_devices_by_default(algorithm: str) -> bool:
    return algorithm in ("lump", "ideal-cell")


def reduce_merge_overrides(algorithm: str, *, merge_devices: bool | None,
                           merge_key_params: tuple[str, ...], merge_bucket: int,
                           merge_sort_param: str) -> dict:
    """Non-default reducer options, suitable for command arguments and cache keys."""
    options = {}
    if merge_devices is not None and merge_devices != merges_devices_by_default(algorithm):
        options["merge_devices"] = merge_devices
    if merge_key_params:
        options["merge_key_params"] = merge_key_params
    if merge_bucket:
        options["merge_bucket"] = merge_bucket
    if merge_sort_param:
        options["merge_sort_param"] = merge_sort_param
    return options


def parse_reduce_merge_options(table: dict) -> dict:
    """Validate parallel merge settings from TOML or the GUI."""
    prefix = "spice.lpe.reduce"
    enabled = (_typed(table["merge_devices"], "bool", f"{prefix}.merge_devices")
               if "merge_devices" in table else None)
    raw_keys = table.get("merge_key_params", [])
    key_path = f"{prefix}.merge_key_params"
    name_pattern = r"[A-Za-z_][A-Za-z0-9_]*"
    if not isinstance(raw_keys, list):
        raise ConfigError(f"config key {key_path} must be a list")
    keys = []
    for item in raw_keys:
        if not isinstance(item, str) or not re.fullmatch(name_pattern, item.strip()):
            raise ConfigError(f"config key {key_path} needs parameter names, got {item!r}")
        name = item.strip().lower()
        if name == "m" or name in keys:
            raise ConfigError(f"config key {key_path} cannot contain m or duplicate names: {item!r}")
        keys.append(name)
    bucket = _typed(table.get("merge_bucket", 0), "int", f"{prefix}.merge_bucket")
    if bucket < 0:
        raise ConfigError(f"config key {prefix}.merge_bucket must be at least 0, got {bucket}")
    sort_path = f"{prefix}.merge_sort_param"
    sort_param = _typed(table.get("merge_sort_param", ""), "str", sort_path).strip().lower()
    if sort_param and (not bucket or not re.fullmatch(name_pattern, sort_param)):
        raise ConfigError(f"config key {sort_path} needs one parameter name and merge_bucket > 0")
    return dict(merge_devices=enabled, merge_key_params=tuple(sorted(keys)),
                merge_bucket=bucket, merge_sort_param=sort_param)


def _optional_asset(root: dict, dotted: str, base: Path) -> Path | None:
    """An asset path for a key that may be omitted: absent means None."""
    table = root
    *parents, key = dotted.split(".")
    for part in parents:
        table = table.get(part)
        if not isinstance(table, dict):
            return None
    if key not in table:
        return None
    return _asset(_scalar(root, dotted, "str"), base)


# The parsers that receive an asset path split their argument on whitespace and
# keep quote characters: ngspice's `.lib` and `pre_osdi` cards, and the
# technology-file includes Magic resolves from a `.magicrc`. A path with a space
# cannot reach them at all, quoted or not.
UNSAFE_IN_A_TOKEN = re.compile(r"""[\s"'$]""")
# ngspice quotes `.include`, so only a quote character or a `$` (which starts an
# inline comment in a SPICE deck) needs more than quotes there.
UNSAFE_IN_QUOTES = re.compile(r"""["'$]""")
# Magic reads a braced Tcl word literally; braces and substitutions break it.
UNSAFE_IN_TCL_BRACES = re.compile(r"""[{}"\\$\[\]]""")


# -- alias registry and the host-local fallback --------------------------------
#
# Every alias `asset_alias` creates is registered (alias directory -> real
# directory, alias file -> real file), thread-safely. `dealias_path` /
# `dealias_text` map a created alias back to its canonical source path, so a
# cache key computed from deck text or file lists does not embed the per-run
# `<run-id>/assets/` location: two runs sharing one cache directory key the
# same inputs identically while their on-disk alias trees stay isolated.

_ALIAS_LOCK = threading.Lock()
_ALIAS_DIRS: dict[str, Path] = {}
_ALIAS_FILES: dict[str, Path] = {}

_FALLBACK_LOCK = threading.Lock()
_FALLBACK_ROOT: Path | None = None


def _register_alias(alias_dir: Path, directory: Path, alias_file: Path,
                    original: Path) -> None:
    with _ALIAS_LOCK:
        _ALIAS_DIRS[str(alias_dir)] = Path(directory).resolve()
        _ALIAS_FILES[str(alias_file)] = Path(original).resolve()


def _local_asset_fallback_root() -> Path:
    """The per-user, per-process private fallback alias root.

    Used only when the run's assets directory itself contains an unsafe
    character (e.g. a space in the umbrella root). Never the shared fixed
    ``<tmp>/longhaul-assets``: that collided across users on shared hosts and
    escaped the umbrella. Created with `mkdtemp` (0700) and removed at exit
    on a best-effort basis; it sits on this host only, so `stage_inputs =
    false` farm jobs cannot read through it (see `is_local_asset_fallback`).
    """
    global _FALLBACK_ROOT
    with _FALLBACK_LOCK:
        if _FALLBACK_ROOT is None:
            root = Path(tempfile.mkdtemp(
                prefix=f"longhaul-assets-{os.getuid()}-"))
            _FALLBACK_ROOT = root
            atexit.register(shutil.rmtree, root, ignore_errors=True)
        return _FALLBACK_ROOT


def is_local_asset_fallback(path: Path) -> bool:
    """Whether `path` points into a host-local alias fallback directory.

    Such a directory exists only on the submit host (under the system temp
    directory), so a remote LSF execution host cannot read through it. Detects
    this process's fallback root and, for paths minted by another process, the
    ``longhaul-assets-<uid>-...`` directory directly under the temp directory.
    """
    candidate = Path(path)
    with _FALLBACK_LOCK:
        root = _FALLBACK_ROOT
    variants = [candidate]
    try:
        variants.append(candidate.resolve())
    except OSError:
        pass
    for variant in variants:
        if root is not None:
            try:
                variant.relative_to(root)
                return True
            except ValueError:
                pass
        tmp = Path(tempfile.gettempdir())
        for ancestor in variant.parents:
            if ancestor.parent == tmp and ancestor.name.startswith("longhaul-assets-"):
                return True
    return False


def _looks_like_alias_dir(parent: Path) -> bool:
    """A directory shaped like an alias directory on disk (16-hex name under a
    run's ``assets`` or a fallback root), whether registered here or not."""
    name = parent.name
    if len(name) != 16 or any(c not in "0123456789abcdef" for c in name):
        return False
    grandparent = parent.parent.name
    return grandparent == "assets" or grandparent.startswith("longhaul-assets")


def dealias_path(path: Path) -> Path:
    """`path` with any created alias prefix replaced by its real source path.

    Registered aliases win (longest directory prefix, then per-file entries
    for hashed names); a symlinked alias entry found on disk under an
    alias-shaped directory resolves to its target. Anything else is returned
    unchanged, symlinks included: only aliases asset_alias created (or alias
    entries on disk) are rewritten.
    """
    candidate = Path(path)
    with _ALIAS_LOCK:
        dirs = dict(_ALIAS_DIRS)
        files = dict(_ALIAS_FILES)
    original = files.get(str(candidate))
    if original is not None:
        return original
    for alias_dir, directory in sorted(dirs.items(), key=lambda item: -len(item[0])):
        try:
            relative = candidate.relative_to(alias_dir)
        except ValueError:
            continue
        return directory / relative
    try:
        if candidate.is_symlink() and _looks_like_alias_dir(candidate.parent):
            return candidate.resolve()
    except OSError:
        pass
    return candidate


def dealias_text(text: str) -> str:
    """`text` with every registered alias path replaced by its real source path.

    Longest aliases first, so a file alias is rewritten whole before the
    directory prefix that contains it. This is the canonicalisation a cache
    key applies to deck text: identical inputs key identically under any run.
    """
    with _ALIAS_LOCK:
        files = dict(_ALIAS_FILES)
        dirs = dict(_ALIAS_DIRS)
    replacements = [(alias, str(original)) for alias, original in files.items()]
    replacements += [(alias, str(directory)) for alias, directory in dirs.items()]
    for alias, original in sorted(replacements, key=lambda item: -len(item[0])):
        text = text.replace(alias, original)
    return text


def asset_alias(path: Path, unsafe: re.Pattern[str], *,
              assets_dir: Path | None = None) -> Path:
    """`path` with none of the characters `unsafe` matches, or `path` itself.

    The alias is a directory of symlinks onto the entries of the real directory,
    under the current run's assets directory (`assets_dir`, defaulting to it)
    and named after that directory. Only when that base itself contains an
    unsafe character does the alias fall back to a private per-process
    directory under the system temp directory (see
    `_local_asset_fallback_root`). Within one run it is therefore the same
    from call to call, so the text of a deck or a Magic script that names it
    does not move; `dealias_text`/`dealias_path` map it back to the real
    source for cache keys, so the per-run location never enters a key.

    The directory is real rather than a symlink to the real one: Magic resolves
    a symlinked directory back to the path it points at, and its technology-file
    includes cannot read a path with a space. A relative include that leaves the
    asset's own directory cannot resolve through an alias.
    """
    if not unsafe.search(str(path)):
        return path
    directory = path.parent
    if not directory.is_dir():
        return path
    base = current_run_paths().assets_dir if assets_dir is None else Path(assets_dir)
    alias_root = (_local_asset_fallback_root()
                  if unsafe.search(str(base)) else base)
    alias = alias_root / hashlib.sha256(
        str(directory).encode()).hexdigest()[:16]
    name = path.name
    if unsafe.search(name):
        suffix = path.suffix if not unsafe.search(path.suffix) else ""
        name = f"asset-{hashlib.sha256(os.fsencode(path.name)).hexdigest()}{suffix}"
    try:
        if alias.is_symlink():
            alias.unlink()  # a directory symlink would link entries into the real directory
        alias.mkdir(parents=True, exist_ok=True)
        for entry in directory.iterdir():
            link = alias / entry.name
            if link.is_symlink() or link.exists():
                continue
            try:
                os.symlink(entry, link)
            except FileExistsError:
                pass  # another process linked it first
        if name != path.name:
            try:
                (alias / name).symlink_to(path)
            except FileExistsError:
                pass  # another process linked it first
    except OSError as e:
        raise ConfigError(f"cannot reach {path} through a space-free alias: {e}") from None
    _register_alias(alias, directory, alias / name, path)
    return alias / name


def spice_include(path: Path, *, assets_dir: Path | None = None) -> str:
    """`path` as the argument of an ngspice `.include` card, which accepts quotes."""
    return '"' + str(asset_alias(path, UNSAFE_IN_QUOTES, assets_dir=assets_dir)) + '"'


def spice_token(path: Path, *, assets_dir: Path | None = None) -> str:
    """`path` as an ngspice `.lib` or `pre_osdi` argument, which cannot be quoted."""
    return str(asset_alias(path, UNSAFE_IN_A_TOKEN, assets_dir=assets_dir))


def tcl_token(path: Path, *, assets_dir: Path | None = None) -> str:
    """`path` as a Magic script argument: braced, so Tcl substitutes nothing."""
    return "{" + str(asset_alias(path, UNSAFE_IN_TCL_BRACES, assets_dir=assets_dir)) + "}"


def magic_path(path: Path, *, assets_dir: Path | None = None) -> Path:
    """`path` for Magic's own argument parsing, which splits on whitespace."""
    return asset_alias(path, UNSAFE_IN_A_TOKEN, assets_dir=assets_dir)


def _positive(root: dict, dotted: str) -> float:
    value = _scalar(root, dotted, "float")
    if not (math.isfinite(value) and value > 0):
        raise ConfigError(f"config key {dotted} must be finite and > 0, got {value!r}")
    return value


def _on_grid(offset: float, step: float) -> bool:
    ratio = offset / step
    return abs(ratio - round(ratio)) <= 1e-6


def _range(root: dict, dotted: str) -> Range:
    default = _scalar(root, f"{dotted}.default", "float")
    low = _scalar(root, f"{dotted}.min", "float")
    high = _scalar(root, f"{dotted}.max", "float")
    step = _scalar(root, f"{dotted}.step", "float")
    if not (math.isfinite(step) and step > 0):
        raise ConfigError(f"config key {dotted}.step must be finite and > 0, got {step!r}")
    if not (math.isfinite(low) and math.isfinite(high) and low < high):
        raise ConfigError(f"config key {dotted}: min must be below max, got {low!r}, {high!r}")
    if not low <= default <= high:
        raise ConfigError(f"config key {dotted}.default {default!r} is outside {low!r}..{high!r}")
    if dotted == "wire.width_factor" and not (low > 0 and default > 0):
        # Width divides the sheet resistance: a zero reaches the solver as a
        # raw ZeroDivisionError, so refuse it here and name the key.
        raise ConfigError(
            f"config key {dotted}: min and default must be strictly above 0, "
            f"got {low!r}, {default!r}")
    if not _on_grid(high - low, step):
        raise ConfigError(f"config key {dotted}: max - min must be a multiple of step {step!r}")
    if not _on_grid(default - low, step):
        raise ConfigError(
            f"config key {dotted}.default must be min plus a multiple of step {step!r}")
    return Range(default, low, high, step)


def _str_map(root: dict, dotted: str, kind: str) -> dict:
    table = _table(root, dotted)
    return {k: _typed(v, kind, f"{dotted}.{k}") for k, v in table.items()}


def _enum(root: dict, dotted: str, allowed: tuple[str, ...]) -> str:
    value = _scalar(root, dotted, "str")
    if value not in allowed:
        raise ConfigError(
            f"config key {dotted} must be one of {', '.join(allowed)}, got {value!r}")
    return value


def _at_least(root: dict, dotted: str, kind: str, low: float) -> Any:
    value = _scalar(root, dotted, kind)
    if not (math.isfinite(value) and value >= low):
        raise ConfigError(f"config key {dotted} must be finite and >= {low}, got {value!r}")
    return value


def _step_policy(root: dict, dotted: str) -> tuple[float | None, bool]:
    """`"auto"`, or a fixed transient step in picoseconds."""
    *parents, key = dotted.split(".")
    # A typed lookup: `solve = 7` is a config error naming `solve`, not a
    # TypeError from probing an integer as a table.
    table = _table(root, ".".join(parents)) if parents else root
    if key not in table and f"{key}_ps" in table:
        raise ConfigError(
            f'{dotted}_ps was renamed {dotted} in 0.3.0: set {dotted} = "auto" (the '
            f"step follows the route) or a number of picoseconds")
    value = _get(table, key, ".".join(parents))
    if isinstance(value, str):
        if value != "auto":
            raise ConfigError(
                f'config key {dotted} must be "auto" or a number of picoseconds, got {value!r}')
        return None, True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(
            f'config key {dotted} must be "auto" or a number of picoseconds, got {value!r}')
    step = float(value)
    if not (math.isfinite(step) and step > 0):
        raise ConfigError(f"config key {dotted} must be finite and > 0, got {value!r}")
    return step, False


def _layer_setting(root: dict, dotted: str, *, default: float, requirement: str,
                   valid) -> LayerSetting:
    """Parse a scalar-or-per-layer table numeric setting.

    The scalar form applies to every layer; a table carries `default` plus
    optional layer-name overrides. Unknown layer names are checked against the
    loaded stack in tech._check_layer_names.
    """
    *parents, leaf = dotted.split(".")
    node: Any = root
    for index, part in enumerate(parents):
        if not isinstance(node, dict) or part not in node:
            return LayerSetting(float(default), {})
        node = node[part]
        if not isinstance(node, dict):
            raise ConfigError(
                f"config key {'.'.join(parents[:index + 1])} must be a table, got {node!r}")
    if leaf not in node:
        return LayerSetting(float(default), {})
    raw = node[leaf]

    def parse(value: Any, where: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(
                f"config key {where} must be a finite number {requirement}, got {value!r}")
        number = float(value)
        if not (math.isfinite(number) and valid(number)):
            raise ConfigError(
                f"config key {where} must be a finite number {requirement}, got {value!r}")
        return number

    if isinstance(raw, dict):
        if "default" not in raw:
            raise ConfigError(
                f"config key {dotted} table must include a default value")
        default_value = parse(raw["default"], f"{dotted}.default")
        layers = {str(layer): parse(value, f"{dotted}.{layer}")
                  for layer, value in raw.items() if layer != "default"}
        return LayerSetting(default_value, layers)
    return LayerSetting(parse(raw, dotted), {})


def _mesh_policy(root: dict, dotted: str = "path.mesh") -> str | float:
    """`path.mesh`: "auto" (measured RC rule) or a positive max piece length in um."""
    table = root.get("path")
    if not isinstance(table, dict):
        raise ConfigError(f"config key path must be a table, got {table!r}")
    raw = table.get("mesh", DEFAULT_MESH)
    if isinstance(raw, str):
        if raw != DEFAULT_MESH:
            raise ConfigError(
                f'config key {dotted} must be "auto" or a finite number of um above 0, '
                f"got {raw!r}")
        return raw
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(
            f'config key {dotted} must be "auto" or a finite number of um above 0, '
            f"got {raw!r}")
    value = float(raw)
    if not (math.isfinite(value) and value > 0):
        raise ConfigError(
            f'config key {dotted} must be "auto" or a finite number of um above 0, '
            f"got {raw!r}")
    return value


def _optional_positive(root: dict, dotted: str, default: float) -> float:
    *parents, key = dotted.split(".")
    table = root
    for part in parents:
        if not isinstance(table, dict) or part not in table:
            return default
        table = table[part]
    if not isinstance(table, dict):
        raise ConfigError(
            f"config key {'.'.join(parents)} must be a table, got {table!r}")
    if key not in table:
        return default
    value = _typed(table[key], "float", dotted)
    if not (math.isfinite(value) and value > 0):
        raise ConfigError(f"config key {dotted} must be finite and > 0, got {value!r}")
    return value


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_MISSING = object()


def _optional_table(root: dict, dotted: str) -> dict | None:
    """A table that may be omitted entirely; None when any part is absent."""
    table = root
    for part in dotted.split("."):
        if not isinstance(table, dict) or part not in table:
            return None
        table = table[part]
    if not isinstance(table, dict):
        raise ConfigError(f"config key {dotted} must be a table, got {table!r}")
    return table


DEFAULT_DENSITY_RANGE = Range(default=0.3, min=0.1, max=1.0, step=0.1)
DEFAULT_SCALE_RANGE = Range(default=1.0, min=0.0, max=2.0, step=0.05)
DEFAULT_VDD_BOOST_RANGE = Range(default=0.0, min=-10.0, max=20.0, step=1.0)
DEFAULT_DECAP_COUNT_MAX = 8
DEFAULT_DECAP_PIN_OHMS_RANGE = Range(default=0.0, min=0.0, max=500.0, step=50.0)
DEFAULT_VARIATION_SIGMA_MAX = 6.0


def _decap_pin_ohms_range(root: dict) -> Range:
    if _optional_table(root, "decap.pin_ohms") is None:
        return DEFAULT_DECAP_PIN_OHMS_RANGE
    rng = _range(root, "decap.pin_ohms")
    if rng.min < 0:
        raise ConfigError(
            f"config key decap.pin_ohms.min must be >= 0, got {rng.min!r}")
    return rng


def _decap_settings(root: dict) -> tuple[str, str, int, int, Range]:
    """Parse optional [decap], [decap.count], and [decap.pin_ohms] settings."""
    pin_ohms = _decap_pin_ohms_range(root)
    table = _optional_table(root, "decap")
    if table is None:
        return "", "auto", 0, 0, pin_ohms
    regex = ""
    if "regex" in table:
        regex = _typed(table["regex"], "str", "decap.regex")
        if regex:
            try:
                re.compile(regex)
            except re.error as exc:
                raise ConfigError(f"config key decap.regex {regex!r}: {exc}") from None
    default_cell = "auto"
    if "default_cell" in table:
        raw_cell = _typed(table["default_cell"], "str", "decap.default_cell").strip()
        if not raw_cell:
            raise ConfigError("config key decap.default_cell must be non-empty")
        default_cell = "auto" if raw_cell == "no_preference" else raw_cell
    count_table = _optional_table(root, "decap.count")
    if not regex:
        if default_cell not in ("auto", "no_preference"):
            raise ConfigError(
                f"config key decap.default_cell {default_cell!r} requires decap.regex to be set")
        if count_table is None:
            return "", default_cell, 0, 0, pin_ohms
    if count_table is None:
        return regex, default_cell, 0, (DEFAULT_DECAP_COUNT_MAX if regex else 0), pin_ohms
    if "min" in count_table:
        low = _typed(count_table["min"], "int", "decap.count.min")
        if low != 0:
            raise ConfigError(f"config key decap.count.min must be 0, got {low!r}")
    high = _scalar(root, "decap.count.max", "int")
    if high < 0:
        raise ConfigError(f"config key decap.count.max must be >= 0, got {high!r}")
    if not regex and high > 0:
        raise ConfigError("config key decap.count.max requires decap.regex to be set")
    default = _scalar(root, "decap.count.default", "int")
    if not 0 <= default <= high:
        raise ConfigError(
            f"config key decap.count.default {default!r} is outside 0..{high!r}")
    if "step" in count_table:
        step = _typed(count_table["step"], "int", "decap.count.step")
        if step != 1:
            raise ConfigError(f"config key decap.count.step must be 1, got {step!r}")
    return regex, default_cell, default, high, pin_ohms


def _optional_density_range(root: dict, dotted: str) -> Range:
    table = _optional_table(root, dotted)
    if table is None:
        return DEFAULT_DENSITY_RANGE
    rng = _range(root, dotted)
    if not (0.0 < rng.min < rng.max <= 1.0):
        raise ConfigError(
            f"config key {dotted}: density bounds must lie in (0, 1], "
            f"got {rng.min!r}..{rng.max!r}")
    return rng


def _optional_scale_range(root: dict, dotted: str) -> Range:
    if _optional_table(root, dotted) is None:
        return DEFAULT_SCALE_RANGE
    return _range(root, dotted)


def _optional_vdd_boost_range(root: dict, dotted: str) -> Range:
    if _optional_table(root, dotted) is None:
        return DEFAULT_VDD_BOOST_RANGE
    rng = _range(root, dotted)
    if rng.min <= -100.0:
        raise ConfigError(
            f"config key {dotted}: min must be strictly above -100%, "
            f"got {rng.min!r}")
    return rng


def _wire_neighbor_layer(root: dict, key: str, old_key: str) -> str:
    wire = _table(root, "wire")
    if key not in wire and old_key in wire:
        raise ConfigError(
            f"wire.{old_key} was renamed wire.{key}: update [wire] to set {key}")
    return _scalar(root, f"wire.{key}", "str")


def _count(table: dict, key: str, prefix: str, low: int) -> int:
    value = _typed(_get(table, key, prefix), "int", f"{prefix}.{key}")
    if value < low:
        raise ConfigError(f"config key {prefix}.{key} must be at least {low}, got {value!r}")
    return value


def _positive_float(table: dict, key: str, prefix: str, default=_MISSING,
                    *, allow_zero: bool = False) -> float:
    if key not in table and default is _MISSING:
        raise ConfigError(f"missing config key {prefix}.{key}")
    value = table[key] if key in table else default
    value = float(_typed(value, "float", f"{prefix}.{key}"))
    ok = math.isfinite(value) and (value >= 0 if allow_zero else value > 0)
    if not ok:
        bound = ">= 0" if allow_zero else "> 0"
        raise ConfigError(f"config key {prefix}.{key} must be finite and {bound}, got {value!r}")
    return value


def parse_lsf_settings(table: dict) -> LsfSettings:
    """Validate the fields of [execution.lsf], including disabled settings."""
    prefix = "execution.lsf"
    enabled = _typed(_get(table, "enabled", prefix), "bool", f"{prefix}.enabled")
    queue = _typed(_get(table, "queue", prefix), "str", f"{prefix}.queue").strip()
    if not queue:
        raise ConfigError(f"config key {prefix}.queue must not be empty")
    project = table.get("project")
    if project is not None:
        project = _typed(project, "str", f"{prefix}.project").strip() or None
    if "work_dir" in table:
        raise ConfigError(
            f"{prefix}.work_dir was removed: farm jobs always stage under "
            "the run's own farm directory (longhaul/runs/<run-id>/farm); "
            f"delete work_dir from [{prefix}]")
    env_items = table.get("env", [])
    if not isinstance(env_items, list):
        raise ConfigError(f"config key {prefix}.env must be a list")
    env = []
    for item in env_items:
        if not isinstance(item, str) or _ENV_NAME.match(item) is None:
            raise ConfigError(
                f"config key {prefix}.env must hold environment variable names, got {item!r}")
        env.append(item)
    select = table.get("select")
    if select is not None:
        select = _typed(select, "str", f"{prefix}.select").strip() or None
        if select is not None and (select.startswith("select[") or "]" in select):
            raise ConfigError(
                f"config key {prefix}.select takes the bare expression "
                f"(no select[...] wrapper), e.g. 'type==X86_64', got {select!r}")
    stage_inputs = _typed(table.get("stage_inputs", True), "bool", f"{prefix}.stage_inputs")
    pilot_host = table.get("pilot_host")
    if pilot_host is None:
        pilot_host = _default_pilot_host()
    else:
        pilot_host = _typed(pilot_host, "str", f"{prefix}.pilot_host").strip()
        if not pilot_host:
            raise ConfigError(f"config key {prefix}.pilot_host must not be empty")
    pilot_port = 0
    if "pilot_port" in table:
        pilot_port = _typed(table["pilot_port"], "int", f"{prefix}.pilot_port")
        if not 0 <= pilot_port <= 65535:
            raise ConfigError(
                f"config key {prefix}.pilot_port must be 0..65535, got {pilot_port!r}")
    return LsfSettings(
        enabled=enabled, queue=queue, project=project,
        max_jobs=_count(table, "max_jobs", prefix, 1),
        memory_mb=_count(table, "memory_mb", prefix, 1),
        timeout_s=_positive_float(table, "timeout_s", prefix),
        slots=_count(table, "slots", prefix, 1) if "slots" in table else 2,
        memory_limit_mb=(_count(table, "memory_limit_mb", prefix, 1)
                         if "memory_limit_mb" in table else None),
        poll_interval_s=_positive_float(table, "poll_interval_s", prefix, 5.0),
        grace_s=_positive_float(table, "grace_s", prefix, 60.0, allow_zero=True),
        env=tuple(env), select=select, stage_inputs=stage_inputs,
        pilot_idle_min=_positive_float(table, "pilot_idle_min", prefix, 10.0,
                                       allow_zero=True),
        pilot_host=pilot_host, pilot_port=pilot_port,
        pilot_pending_limit_min=_positive_float(
            table, "pilot_pending_limit_min", prefix, 0.0, allow_zero=True))


def _vth_order(root: dict) -> tuple[str, ...]:
    """Optional `cells.vth_order`: weakest-to-strongest Vth flavor names."""
    cells = _optional_table(root, "cells")
    if cells is None or "vth_order" not in cells:
        return ()
    raw = cells["vth_order"]
    if not isinstance(raw, list):
        raise ConfigError(
            f"config key cells.vth_order must be a list of strings, got {type(raw).__name__}")
    out: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        name = _typed(item, "str", f"cells.vth_order[{i}]").strip()
        if not name:
            raise ConfigError(f"config key cells.vth_order[{i}] must be a non-empty string")
        if name in seen:
            raise ConfigError(
                f"config key cells.vth_order lists {name!r} more than once")
        seen.add(name)
        out.append(name)
    return tuple(out)


def _rail_pins(root: dict) -> dict[str, str]:
    """The [cells.rail_pins] table: auxiliary pin name -> "power" or "ground".

    Absent means no auxiliary pins; every cell then keeps its plain
    input, output and two primary rails.
    """
    table = _optional_table(root, "cells.rail_pins")
    if table is None:
        return {}
    pins = {}
    for pin, role in table.items():
        role = _typed(role, "str", f"cells.rail_pins.{pin}")
        if role not in ("power", "ground"):
            raise ConfigError(
                f"config key cells.rail_pins.{pin} must be one of power, ground, "
                f"got {role!r}")
        pins[pin] = role
    return pins


def _optional_number(root: dict, dotted: str, default: float) -> float:
    """A float key that may be omitted (or an absent table): `default` then."""
    value = _optional_scalar(root, dotted, "float")
    return default if value is None else value


def _optional_scalar(root: dict, dotted: str, kind: str) -> Any:
    """A scalar key that may be omitted: an absent table or key means None."""
    table = root
    *parents, key = dotted.split(".")
    for part in parents:
        table = table.get(part)
        if not isinstance(table, dict):
            return None
    if key not in table:
        return None
    return _typed(table[key], kind, dotted)


def _optional_str_map(root: dict, dotted: str, kind: str) -> dict:
    """A map key that may be omitted: an absent table or key means {}."""
    table = root
    *parents, key = dotted.split(".")
    for part in parents:
        table = table.get(part)
        if not isinstance(table, dict):
            return {}
    if key not in table:
        return {}
    return _str_map(root, dotted, kind)


def _rc_backend(root: dict) -> str:
    """`rc.backend`: "magic", or a "module:callable" site factory; absent means magic."""
    rc = root.get("rc")
    if not isinstance(rc, dict) or "backend" not in rc:
        return "magic"
    value = _typed(rc["backend"], "str", "rc.backend")
    if value == "magic" or ":" in value:
        return value
    raise ConfigError(
        f'config key rc.backend must be "magic" or "module:callable", got {value!r}')


def _rc_options(root: dict) -> Mapping[str, Any]:
    """`rc.options`: the wire-RC backend's own table, stored read-only."""
    rc = root.get("rc")
    if not isinstance(rc, dict) or "options" not in rc:
        return MappingProxyType({})
    options = rc["options"]
    if not isinstance(options, dict):
        raise ConfigError(f"config key rc.options must be a table, got {options!r}")
    return MappingProxyType(deepcopy(options))


def _gui_column_list(table: dict, key: str, dotted: str) -> tuple[str, ...]:
    if key not in table:
        return ()
    value = table[key]
    if not isinstance(value, list):
        raise ConfigError(f"config key {dotted} must be a list")
    return tuple(_typed(item, "str", dotted) for item in value)


def _gui_columns(root: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`[gui]` Optimize column order and hidden ids; unknown ids are dropped."""
    table = _optional_table(root, "gui")
    if table is None:
        return (), ()
    order = _gui_column_list(table, "optimize_column_order",
                             "gui.optimize_column_order")
    hidden = _gui_column_list(table, "optimize_hidden_columns",
                              "gui.optimize_hidden_columns")
    known_order, unknown_order = known_ids(order, OPTIMIZE_COLUMN_IDS)
    known_hidden, unknown_hidden = known_ids(hidden, OPTIMIZE_COLUMN_IDS)
    unknown = tuple(dict.fromkeys((*unknown_order, *unknown_hidden)))
    if unknown:
        logger("config").warning(
            "config [gui] ignores unknown Optimize column id(s): %s",
            ", ".join(unknown))
    return known_order, known_hidden


def _gui_theme(root: dict) -> str:
    """`[gui]` desktop theme name; unknown names warn and use the default."""
    table = _optional_table(root, "gui")
    if table is None or "theme" not in table:
        return DEFAULT_GUI_THEME
    value = table["theme"]
    if not isinstance(value, str):
        raise ConfigError("config key gui.theme must be a string")
    if value not in GUI_THEMES:
        logger("config").warning(
            "config [gui] ignores unknown theme %r (valid themes: %s); using %r",
            value, ", ".join(GUI_THEMES), DEFAULT_GUI_THEME)
        return DEFAULT_GUI_THEME
    return value


def _gui_unit(root: dict, key: str, valid: tuple[str, ...], default: str) -> str:
    """`[gui]` unit preference; unknown values warn and fall back to default."""
    table = _optional_table(root, "gui")
    if table is None or key not in table:
        return default
    value = table[key]
    if not isinstance(value, str):
        raise ConfigError(f"config key gui.{key} must be a string")
    if value not in valid:
        logger("config").warning(
            "config [gui] ignores unknown %s %r (valid values: %s); using %r",
            key, value, ", ".join(valid), default)
        return default
    return value


def read_gui_theme(path: Path) -> str:
    """The config's `[gui]` theme for pre-Qt startup, silently defaulting."""
    try:
        root = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return DEFAULT_GUI_THEME
    table = root.get("gui")
    if not isinstance(table, dict):
        return DEFAULT_GUI_THEME
    value = table.get("theme")
    return value if isinstance(value, str) and value in GUI_THEMES else DEFAULT_GUI_THEME


def _lef_ignore_layers(root: dict) -> tuple[str, ...]:
    """`lef.ignore_layers`: tech-LEF layer names to drop; absent means none."""
    lef = root.get("lef")
    if not isinstance(lef, dict) or "ignore_layers" not in lef:
        return ()
    return tuple(_typed(item, "str", "lef.ignore_layers")
                 for item in _list(root, "lef.ignore_layers"))


def _simulator(root: dict) -> str:
    """`spice.simulator`, defaulting to ngspice when the key is absent."""
    spice = root.get("spice")
    if not isinstance(spice, dict) or "simulator" not in spice:
        return "ngspice"
    return _enum(root, "spice.simulator", ("ngspice", "spectre"))


def _simulator_args(root: dict) -> tuple[str, ...]:
    """`spice.simulator_args`: optional extra command-line tokens for the simulator."""
    spice = root.get("spice")
    if not isinstance(spice, dict) or "simulator_args" not in spice:
        return ()
    args: list[str] = []
    for item in _list(root, "spice.simulator_args"):
        token = _typed(item, "str", "spice.simulator_args")
        if not token:
            raise ConfigError("config key spice.simulator_args must not contain empty strings")
        args.append(token)
    return tuple(args)


def _deck_lines(root: dict) -> tuple[str, ...]:
    """`spice.deck_lines`: optional extra lines inserted into every simulated deck."""
    spice = root.get("spice")
    if not isinstance(spice, dict) or "deck_lines" not in spice:
        return ()
    lines: list[str] = []
    for item in _list(root, "spice.deck_lines"):
        text = _typed(item, "str", "spice.deck_lines")
        if "\n" in text or "\r" in text:
            lines.extend(text.splitlines())
        else:
            lines.append(text)
    return tuple(lines)


def _deck_timeout_min(root: dict) -> float:
    """`spice.deck_timeout_min`: per-deck simulator timeout in minutes; 0 = none."""
    spice = root.get("spice")
    if not isinstance(spice, dict) or "deck_timeout_min" not in spice:
        return DEFAULT_DECK_TIMEOUT_MIN
    value = _typed(spice["deck_timeout_min"], "float", "spice.deck_timeout_min")
    if not (math.isfinite(value) and value >= 0):
        raise ConfigError(
            f"config key spice.deck_timeout_min must be finite and >= 0, got {value!r}")
    return value


def _model_key_list(entry: dict, key: str, where: str) -> tuple[str, ...]:
    """A model entry's corner/vth key: absent (), a string, or a non-empty list."""
    if key not in entry:
        return ()
    value = entry[key]
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and value:
        return tuple(_typed(item, "str", f"{where}.{key}") for item in value)
    raise ConfigError(
        f"config key {where}.{key} must be a string or a non-empty list of "
        f"strings, got {value!r}")


DEFAULT_STIMULUS_RAMP_NS = 0.03
DEFAULT_MAX_TRAN_RANGE_NS: tuple[float, float] = (0.01, 2.0)


def _stimulus_ramp_ns(root: dict) -> float:
    """`solve.stimulus_ramp_ns`: full-swing ideal ramp into the pre-driver, in ns."""
    value = _optional_positive(root, "solve.stimulus_ramp_ns", DEFAULT_STIMULUS_RAMP_NS)
    return value


def _max_tran_range_ns(root: dict) -> tuple[float, float]:
    """`solve.max_tran_range_ns`: the [low, high] limit span in ns before grid rounding."""
    solve = root.get("solve")
    if not isinstance(solve, dict) or "max_tran_range_ns" not in solve:
        return DEFAULT_MAX_TRAN_RANGE_NS
    value = solve["max_tran_range_ns"]
    if not isinstance(value, list) or len(value) != 2:
        raise ConfigError(
            "config key solve.max_tran_range_ns must be a list of two positive "
            f"floats, got {value!r}")
    bounds = []
    for item in value:
        if (isinstance(item, bool) or not isinstance(item, (int, float))
                or not (math.isfinite(float(item)) and float(item) > 0)):
            raise ConfigError(
                "config key solve.max_tran_range_ns must hold two finite positive "
                f"floats, got {value!r}")
        bounds.append(float(item))
    low, high = bounds
    if low >= high:
        raise ConfigError(
            "config key solve.max_tran_range_ns must have low < high, "
            f"got {low!r}..{high!r}")
    return low, high


def _probe_window(root: dict) -> int:
    """`solve.probe_window`: minimum search-round width, at least 1."""
    value = _optional_scalar(root, "solve.probe_window", "int")
    if value is None:
        return 2
    if value < 1:
        raise ConfigError(
            f"config key solve.probe_window must be an integer of at least 1, got {value!r}")
    return value


def _local_max_jobs(root: dict) -> int:
    value = _optional_scalar(root, "execution.local_max_jobs", "int")
    if value is None:
        return 0
    if value < 0:
        raise ConfigError(f"config key execution.local_max_jobs must be at least 0, got {value!r}")
    return value


def _liberty_workers(root: dict) -> int:
    """[liberty] workers: 0 = automatic pool sizing, else the pinned pool."""
    workers = _optional_scalar(root, "liberty.workers", "int")
    if workers is None:
        return 0
    if workers < 0:
        raise ConfigError(
            f"liberty.workers must be at least 0 (0 = automatic), got {workers}")
    return workers


def _liberty_index_dir(root: dict, base: Path) -> Path | None:
    """[liberty] index_dir: where liberty_tools keeps cell-range indexes.

    Empty or absent means the run's own cache (`<run>/cache/liberty-index`),
    which serves reloads within that run; a shared directory lets every run
    read only the selected cells of an unchanged library. Relative paths
    resolve against the config file, like the other paths."""
    value = _optional_scalar(root, "liberty.index_dir", "str")
    return _asset(value, base) if value else None


def check_variation_sigma(cfg: Config, sigma: float) -> None:
    """Refuse a positive N-sigma when `liberty.skip_kinds` skips `ocv_sigma`.

    Reading the LVF tables is the only way a positive sigma can report a
    variation window; skipping them with a positive sigma would silently
    report zero sigma, so it is a config error naming skip_kinds and check.
    """
    if sigma > 0 and "ocv_sigma" in cfg.liberty_skip_kinds:
        raise ConfigError(
            "liberty.skip_kinds skips 'ocv_sigma', so no Liberty variation "
            f"tables are loaded, but the variation N sigma is {sigma:g}; "
            "remove 'ocv_sigma' from liberty.skip_kinds or set N sigma to 0, "
            "then run longhaul check --config "
            f"{cfg.path}")


def _liberty_skip_kinds(root: dict) -> tuple[str, ...]:
    """[liberty] skip_kinds: table kinds the parser skips at the byte level.

    Absent means the default set. `cell_delay` and `transition` are always
    skipped (a configured list omitting either gets it added, with no error);
    `ocv_sigma` is skipped only when the user lists it, and a positive N sigma
    with that skip is refused by `check_variation_sigma`. Unknown kinds are
    refused here, at config load, with the parser's own error text: its
    validation runs before any file I/O, so a probe parse of a missing file
    refuses an unknown kind and fails on the missing file for a valid one."""
    table = root.get("liberty")
    if not isinstance(table, dict) or "skip_kinds" not in table:
        kinds = DEFAULT_LIBERTY_SKIP_KINDS
    else:
        kinds = tuple(_typed(item, "str", "liberty.skip_kinds")
                      for item in _list(root, "liberty.skip_kinds"))
    for kind in ("cell_delay", "transition"):
        if kind not in kinds:
            kinds = (*kinds, kind)
    # Family aliases need no probe; anything else may be an exact table
    # group name, which only the parser can judge. Its validation runs
    # before any file I/O, so a probe parse of a missing file refuses an
    # unknown kind (with upstream's text) and fails on the file instead
    # for a valid exact name.
    unknown = [kind for kind in kinds if kind not in _SKIP_KIND_ALIASES]
    if unknown:
        import liberty_tools

        try:
            liberty_tools.parse_file("/nonexistent/longhaul-skip-probe.lib",
                                     skip_kinds=unknown)
        except (ValueError, OSError) as exc:
            if isinstance(exc, ValueError) and str(exc).startswith("unknown skip kind"):
                raise ConfigError(f"liberty.skip_kinds: {exc}") from exc
    return kinds


def _variation_settings(root: dict) -> tuple[float, float]:
    """The [variation] sigma multiplier and GUI slider upper bound.

    `sigma` (default 3.0; 0 disables variation) changes no simulation, so it is
    not part of the probe identity. `sigma_max` (default max(6.0, sigma)) sets
    the initial GUI N-sigma slider maximum.
    """
    table = _optional_table(root, "variation")
    if table is None:
        return 3.0, DEFAULT_VARIATION_SIGMA_MAX
    sigma = (_positive_float(table, "sigma", "variation", allow_zero=True)
             if "sigma" in table else 3.0)
    sigma_max = (_positive_float(table, "sigma_max", "variation", allow_zero=False)
                 if "sigma_max" in table else max(DEFAULT_VARIATION_SIGMA_MAX, sigma))
    return sigma, sigma_max


def _check_values(cfg: Config) -> None:
    """Range checks on values the solve and the deck divide by or count with."""
    if cfg.max_stages < 1:
        raise ConfigError(f"config key solve.max_stages must be at least 1, got {cfg.max_stages}")
    if not (math.isfinite(cfg.deck_timeout_min) and cfg.deck_timeout_min >= 0):
        raise ConfigError(
            f"config key spice.deck_timeout_min must be finite and >= 0, "
            f"got {cfg.deck_timeout_min!r}")
    if not (cfg.mesh == DEFAULT_MESH or (
            not isinstance(cfg.mesh, bool) and isinstance(cfg.mesh, (int, float))
            and math.isfinite(cfg.mesh) and cfg.mesh > 0)):
        raise ConfigError(
            f'config key path.mesh must be "auto" or a finite number of um above 0, '
            f"got {cfg.mesh!r}")
    if not (math.isfinite(cfg.tran_step_divisor.default)
            and cfg.tran_step_divisor.default > 1):
        raise ConfigError(
            "config key solve.tran_step_divisor must be a finite number > 1, "
            f"got {cfg.tran_step_divisor.default!r}")
    if not (math.isfinite(cfg.mesh_rc_fraction.default)
            and 0 < cfg.mesh_rc_fraction.default < 1):
        raise ConfigError(
            "config key path.mesh_rc_fraction must be a finite number strictly "
            f"between 0 and 1, got {cfg.mesh_rc_fraction.default!r}")
    if not (math.isfinite(cfg.default_length_um) and cfg.default_length_um > 0):
        raise ConfigError(
            f"config key path.default_length_um must be finite and above 0, "
            f"got {cfg.default_length_um}")
    if cfg.default_drive < 1:
        raise ConfigError(f"config key cells.default_drive must be at least 1, "
                          f"got {cfg.default_drive}")
    if any(cut < 1 for cut in cfg.via_cut_choices):
        raise ConfigError("config key wire.via_cuts.choices must contain only positive integers")
    if cfg.spacing_factor.min <= 0:
        raise ConfigError("config key wire.spacing_factor.min must be above 0")
    for key, bounds in (("below_scale", cfg.below_scale), ("above_scale", cfg.above_scale)):
        if bounds.min < 0:
            raise ConfigError(f"config key wire.{key}.min must be at least 0")
    patterns = [("cells.regex", cfg.cell_regex), ("liberty.pvt_regex", cfg.pvt_regex)]
    if cfg.boundary_regex:
        patterns.append(("cells.boundary_regex", cfg.boundary_regex))
    patterns += [(f"liberty.sources[{i}].regex", entry.regex)
                 for i, entry in enumerate(cfg.liberty_sources)]
    for key, pattern in patterns:
        try:
            compiled = re.compile(pattern)
        except re.error as error:
            raise ConfigError(f"config key {key} is invalid: {error}") from error
        if key == "liberty.pvt_regex" and "corner" not in compiled.groupindex:
            raise ConfigError(f"config key {key} needs a named corner group")
    if cfg.via_cuts_default not in cfg.via_cut_choices:
        raise ConfigError(f"config key wire.via_cuts.default must be one of "
                          f"{list(cfg.via_cut_choices)}, got {cfg.via_cuts_default}")
    if cfg.tc_reference_c is not None and not math.isfinite(cfg.tc_reference_c):
        raise ConfigError(f"config key rc.tc_reference_c must be finite, "
                          f"got {cfg.tc_reference_c}")
    # A percentage of the supply: 0 never crosses and 100 is the rail, so neither
    # can be the delay target.
    if not (math.isfinite(cfg.delay_target_swing_pct) and 0 < cfg.delay_target_swing_pct < 100):
        raise ConfigError(
            f"config key measure.delay_target_swing_pct must be finite and strictly between "
            f"0 and 100, got {cfg.delay_target_swing_pct}")
    # The IR window must open before it closes, inside the full swing.
    if not (math.isfinite(cfg.ir_window_start_pct)
            and math.isfinite(cfg.ir_window_end_pct)
            and 0 <= cfg.ir_window_start_pct < cfg.ir_window_end_pct <= 100):
        raise ConfigError(
            f"config key measure.ir_drop: window_start_pct and window_end_pct "
            f"must satisfy 0 <= start < end <= 100, got "
            f"{cfg.ir_window_start_pct!r} and {cfg.ir_window_end_pct!r}")
    if not (math.isfinite(cfg.variation_sigma_max) and cfg.variation_sigma_max > 0):
        raise ConfigError(
            f"config key variation.sigma_max must be finite and above 0, "
            f"got {cfg.variation_sigma_max}")
    if cfg.variation_sigma > cfg.variation_sigma_max:
        raise ConfigError(
            f"config key variation.sigma ({cfg.variation_sigma:g}) cannot exceed "
            f"variation.sigma_max ({cfg.variation_sigma_max:g})")
    check_variation_sigma(cfg, cfg.variation_sigma)


def load_config(path: Path) -> Config:
    path = Path(path).expanduser().resolve()
    try:
        with path.open("rb") as f:
            root = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc

    return _config_from_root(path, root)


def load_config_text(path: Path, text: str) -> Config:
    """Validate TOML as if it were read at path, including relative asset paths."""
    path = Path(path).expanduser().resolve()
    try:
        root = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return _config_from_root(path, root)


def _config_from_root(path: Path, root: dict) -> Config:
    solve_table = root.get("solve")
    if isinstance(solve_table, dict) and "scan_start" in solve_table:
        logger("config").warning(
            "config key solve.scan_start is no longer used: the stage search "
            "has one algorithm; run longhaul check --update to remove it")
    if isinstance(root.get("path"), dict) and "pi_per_span" in root["path"]:
        logger("config").warning(
            "config key path.pi_per_span is no longer used: the wire mesh is "
            'set by path.mesh; run longhaul check --update to replace it with '
            'mesh = "auto"')
    if isinstance(root.get("config"), dict) and "prompt_before_overwrite" in root["config"]:
        raise ConfigError(
            "config.prompt_before_overwrite was removed in 0.10.0: runs never "
            "write the config; run longhaul check --update to add new options")
    if isinstance(root.get("experimental"), dict) and "pull_ohms" in root["experimental"]:
        raise ConfigError(
            "experimental.pull_ohms was removed in 0.10.0: side routes are "
            "always simulated; delete [experimental]")
    if not isinstance(root.get("spice", {}), dict):
        raise ConfigError(f"config key spice must be a table, got {root['spice']!r}")
    if "netlist_source" in root.get("spice", {}):
        raise ConfigError(
            "spice.netlist_source was removed in 0.4.0: every cell netlist is extracted from "
            '[spice.lpe] gds; vary [spice.lpe.reduce] algorithm instead ("ideal-cell" is the most '
            "reduced)")
    lpe = root.get("spice", {}).get("lpe")
    if (isinstance(lpe, dict) and isinstance(lpe.get("reduce"), dict)
            and "binary" in lpe["reduce"]):
        raise ConfigError(
            "spice.lpe.reduce.binary was removed: longhaul uses the vendored "
            "spice-subckt-rc-reduce binary (override with $LONGHAUL_REDUCER if "
            "needed); delete binary from [spice.lpe.reduce]")
    if isinstance(root.get("path"), dict) and "max_pi_segment_um" in root["path"]:
        raise ConfigError(
            "path.max_pi_segment_um was replaced by path.mesh "
            '(maximum mesh piece length in um, or "auto")')
    wire = root.get("wire")
    if isinstance(wire, dict) and "cap_multiplier" in wire:
        raise ConfigError(
            "wire.cap_multiplier was removed in 0.10.0: same-layer coupling is "
            "never scaled (the side routes are real neighbor routes); "
            "[wire.below_scale] and [wire.above_scale] scale the caps to the "
            "layers below and above. Delete [wire.cap_multiplier].")
    base = path.parent
    sources = []
    for i, entry in enumerate(_list(root, "liberty.sources")):
        where = f"liberty.sources[{i}]"
        sources.append(LibertySource(
            _typed(_get(entry, "regex", where), "str", f"{where}.regex"),
            _typed(_get(entry, "vth", where), "str", f"{where}.vth"),
        ))
    models = []
    for i, entry in enumerate(_list(root, "spice.models")):
        where = f"spice.models[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"config key {where} must be a table, got {entry!r}")
        for key in entry:
            if key not in ("corner", "path", "section", "vth"):
                raise ConfigError(
                    f"config key {where} has unknown key {key!r}; "
                    f"allowed keys are corner, path, section, vth")
        models.append(ModelLib(
            _asset(_typed(_get(entry, "path", where), "str", f"{where}.path"), base),
            _typed(_get(entry, "section", where), "str", f"{where}.section"),
            corners=_model_key_list(entry, "corner", where),
            vths=_model_key_list(entry, "vth", where),
        ))
    cuts = _list(root, "wire.via_cuts.choices")
    for c in cuts:
        _typed(c, "int", "wire.via_cuts.choices")
    tran_step_ps, tran_step_auto = _step_policy(root, "solve.tran_step")
    tran_step_divisor = _layer_setting(
        root, "solve.tran_step_divisor", default=DEFAULT_TRAN_STEP_DIVISOR,
        requirement="> 1", valid=lambda value: value > 1)
    mesh_rc_fraction = _layer_setting(
        root, "path.mesh_rc_fraction", default=DEFAULT_MESH_RC_FRACTION,
        requirement="strictly between 0 and 1", valid=lambda value: 0 < value < 1)
    mesh = _mesh_policy(root)
    rc_backend = _rc_backend(root)
    magic_keys = rc_backend == "magic"
    decap_regex, decap_default_cell, decap_count_default, decap_count_max, decap_pin_ohms = _decap_settings(root)
    variation_sigma, variation_sigma_max = _variation_settings(root)

    merge_options = parse_reduce_merge_options(_table(root, "spice.lpe.reduce"))
    lsf_table = _optional_table(root, "execution.lsf")
    theme = _gui_theme(root)
    time_unit = _gui_unit(root, "time_unit", GUI_TIME_UNITS, DEFAULT_GUI_TIME_UNIT)
    length_unit = _gui_unit(root, "length_unit", GUI_LENGTH_UNITS, DEFAULT_GUI_LENGTH_UNIT)
    optimize_column_order, optimize_hidden_columns = _gui_columns(root)
    cfg = Config(
        path=path,
        liberty_search_paths=_paths(root, "liberty.search_paths", base),
        liberty_sources=tuple(sources),
        liberty_workers=_liberty_workers(root),
        liberty_skip_kinds=_liberty_skip_kinds(root),
        liberty_index_dir=_liberty_index_dir(root, base),
        pvt_regex=_scalar(root, "liberty.pvt_regex", "str"),
        corner_names=_str_map(root, "liberty.corner_names", "str"),
        cell_regex=_scalar(root, "cells.regex", "str"),
        boundary_regex=_optional_scalar(root, "cells.boundary_regex", "str") or "",
        vth_order=_vth_order(root),
        default_family=_scalar(root, "cells.default_family", "str"),
        default_drive=_scalar(root, "cells.default_drive", "int"),
        default_length_um=_scalar(root, "path.default_length_um", "float"),
        mesh=mesh,
        mesh_rc_fraction=mesh_rc_fraction,
        length_step_um=_positive(root, "path.length_step_um"),
        layer=_scalar(root, "wire.layer", "str"),
        below_layer=_wire_neighbor_layer(root, "below_layer", "ground_plane"),
        above_layer=_wire_neighbor_layer(root, "above_layer", "over_layer"),
        below_density=_optional_density_range(root, "wire.below_density"),
        above_density=_optional_density_range(root, "wire.above_density"),
        below_scale=_optional_scale_range(root, "wire.below_scale"),
        above_scale=_optional_scale_range(root, "wire.above_scale"),
        via_cut_choices=tuple(cuts),
        via_cuts_default=_scalar(root, "wire.via_cuts.default", "int"),
        width_factor=_range(root, "wire.width_factor"),
        spacing_factor=_range(root, "wire.spacing_factor"),
        shield_tap_um=_optional_positive(root, "side_routes.shield_tap_um", 50.0),
        magic_tech=(_asset(_scalar(root, "rc.magic_tech", "str"), base) if magic_keys
                    else _optional_asset(root, "rc.magic_tech", base)),
        magicrc=(_asset(_scalar(root, "rc.magicrc", "str"), base) if magic_keys
                 else _optional_asset(root, "rc.magicrc", base)),
        magic_style=(_scalar(root, "rc.magic_style", "str") if magic_keys
                     else _optional_scalar(root, "rc.magic_style", "str")),
        rc_corner=(_scalar(root, "rc.corner", "str") if magic_keys
                   else _optional_scalar(root, "rc.corner", "str")),
        tc_reference_c=(_scalar(root, "rc.tc_reference_c", "float") if magic_keys
                        else _optional_scalar(root, "rc.tc_reference_c", "float")),
        magic_layers=(_str_map(root, "rc.magic_layers", "str") if magic_keys
                      else _optional_str_map(root, "rc.magic_layers", "str")),
        magic_vias=(_str_map(root, "rc.magic_vias", "str") if magic_keys
                    else _optional_str_map(root, "rc.magic_vias", "str")),
        tc1_ppm_per_k=(_str_map(root, "rc.tc1_ppm_per_k", "float") if magic_keys
                       else _optional_str_map(root, "rc.tc1_ppm_per_k", "float")),
        supply_pin_ohms=_range(root, "supply.pin_ohms"),
        vdd_boost_pct=_optional_vdd_boost_range(root, "supply.vdd_boost_pct"),
        default_max_tran_ns=_positive(root, "solve.default_max_tran_ns"),
        max_tran_step_ns=_positive(root, "solve.max_tran_step_ns"),
        stimulus_ramp_ns=_stimulus_ramp_ns(root),
        predriver=_optional_scalar(root, "solve.predriver", "str") or "",
        max_tran_range_ns=_max_tran_range_ns(root),
        max_stages=_scalar(root, "solve.max_stages", "int"),
        tran_step_ps=tran_step_ps,
        tran_step_auto=tran_step_auto,
        tran_step_scale=_optional_positive(root, "solve.tran_step_scale", 1.0),
        tran_step_divisor=tran_step_divisor,
        delay_target_swing_pct=_scalar(
            root, "measure.delay_target_swing_pct", "float"),
        ir_window_start_pct=_optional_number(
            root, "measure.ir_drop.window_start_pct", 10.0),
        ir_window_end_pct=_optional_number(
            root, "measure.ir_drop.window_end_pct", 75.0),
        end_load_enabled=True,
        end_load_family=_scalar(root, "end_load.family", "str"),
        end_load_drive=_scalar(root, "end_load.drive", "int"),
        polarity_policy=_enum(root, "polarity.policy", ("auto", "even", "restorer")),
        restore_family=_scalar(root, "polarity.restore_family", "str"),
        restore_drive=_at_least(root, "polarity.restore_drive", "int", 1),
        restore_fanout=_at_least(root, "polarity.restore_fanout", "int", 1),
        lef_files=_paths(root, "lef.files", base),
        netlists=_paths(root, "spice.netlists", base),
        lpe_gds=_optional_asset(root, "spice.lpe.gds", base),
        lpe_prebuilt=_optional_paths(root, "spice.lpe.prebuilt", base),
        lpe_prebuilt_libraries=_optional_paths(
            root, "spice.lpe.prebuilt_libraries", base),
        reduce_algorithm=_enum(
            root, "spice.lpe.reduce.algorithm", REDUCE_ALGORITHMS),
        reduce_tau=_positive(root, "spice.lpe.reduce.tau"),
        reduce_max_fill=_at_least(root, "spice.lpe.reduce.max_fill", "int", 0),
        reduce_r_threshold=_at_least(root, "spice.lpe.reduce.r_threshold", "float", 0.0),
        reduce_short_body_to_rail=_scalar(
            root, "spice.lpe.reduce.short_body_to_rail", "bool"),
        reduce_binary=_reducer(base),
        **{f"reduce_{key}": value for key, value in merge_options.items()},
        osdi=_paths(root, "spice.osdi", base),
        simulator=_simulator(root),
        simulator_args=_simulator_args(root),
        deck_lines=_deck_lines(root),
        deck_timeout_min=_deck_timeout_min(root),
        rc_backend=rc_backend,
        models=tuple(models),
        variation_sigma=variation_sigma,
        variation_sigma_max=variation_sigma_max,
        probe_window=_probe_window(root),
        local_max_jobs=_local_max_jobs(root),
        execution_lsf=parse_lsf_settings(lsf_table) if lsf_table is not None else None,
        abort_on_failure=bool(_optional_scalar(
            root, "execution.abort_on_failure", "bool")),
        rail_pins=_rail_pins(root),
        lef_ignore_layers=_lef_ignore_layers(root),
        rc_options=_rc_options(root),
        decap_regex=decap_regex,
        decap_default_cell=decap_default_cell,
        decap_count_default=decap_count_default,
        decap_count_max=decap_count_max,
        decap_pin_ohms=decap_pin_ohms,
        theme=theme,
        time_unit=time_unit,
        length_unit=length_unit,
        optimize_column_order=optimize_column_order,
        optimize_hidden_columns=optimize_hidden_columns,
    )
    _check_values(cfg)
    return cfg

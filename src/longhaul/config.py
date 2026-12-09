"""Load and validate the TOML config into a frozen Config."""

import hashlib
import math
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from longhaul.errors import ConfigError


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


@dataclass(frozen=True)
class LsfSettings:
    """The optional LSF executor's site settings.

    Independent of the simulator configuration: an absent or disabled table
    leaves every operation local, and only Sweep and Optimize select it. The
    values are tuning knobs, not sizing guarantees.
    """

    enabled: bool
    queue: str
    project: str | None
    work_dir: Path  # shared by the submit and execution hosts
    max_jobs: int  # pending plus running probe jobs for one study
    memory_mb: int
    timeout_s: float  # per job, queue wait included
    memory_unit: str = "MB"  # the site's LSF_UNIT_FOR_LIMITS
    slots: int = 2  # edge processes, one host
    memory_limit_mb: int | None = None  # an enforced limit; the reservation is separate
    poll_interval_s: float = 5.0
    grace_s: float = 60.0  # shared-filesystem visibility after a job reports DONE
    env: tuple[str, ...] = ()  # names forwarded to the job; never their values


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
    max_pi_segment_um: float
    length_step_um: float
    layer: str
    ground_plane: str
    over_layer: str
    via_cut_choices: tuple[int, ...]
    via_cuts_default: int
    width_factor: Range
    spacing_factor: Range
    cap_multiplier: Range
    pull_ohms: float
    magic_tech: Path
    magicrc: Path
    magic_style: str
    rc_corner: str
    tc_reference_c: float
    magic_layers: dict[str, str]
    magic_vias: dict[str, str]
    tc1_ppm_per_k: dict[str, float]
    supply_pin_ohms: Range
    default_max_tran_ns: float
    max_tran_step_ns: float
    max_stages: int
    tran_step_ps: float | None  # None when tran_step is "auto"
    tran_step_auto: bool
    tran_step_scale: float
    delay_target_swing_pct: float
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


def _reducer(root: dict, base: Path) -> Path | None:
    """The RC reducer: $LONGHAUL_REDUCER when set, else the configured binary.

    The override lets a machine pick its own build (a local cargo target, or a
    distro package) without editing a shipped config. None when the config names
    none, which only works without reduction."""
    override = os.environ.get("LONGHAUL_REDUCER", "").strip()
    if override:
        return _asset(override, base)
    return _optional_asset(root, "spice.lpe.reduce.binary", base)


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


def asset_alias(path: Path, unsafe: re.Pattern[str]) -> Path:
    """`path` with none of the characters `unsafe` matches, or `path` itself.

    The alias is a directory of symlinks onto the entries of the real directory,
    under the system temp directory and named after that directory. It is
    therefore the same from run to run, so the text of a deck or a Magic script
    that names it - and the cache key hashed from that text - does not move.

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
    alias = Path(tempfile.gettempdir()) / "longhaul-assets" / hashlib.sha256(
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
    return alias / name


def spice_include(path: Path) -> str:
    """`path` as the argument of an ngspice `.include` card, which accepts quotes."""
    return '"' + str(asset_alias(path, UNSAFE_IN_QUOTES)) + '"'


def spice_token(path: Path) -> str:
    """`path` as an ngspice `.lib` or `pre_osdi` argument, which cannot be quoted."""
    return str(asset_alias(path, UNSAFE_IN_A_TOKEN))


def tcl_token(path: Path) -> str:
    """`path` as a Magic script argument: braced, so Tcl substitutes nothing."""
    return "{" + str(asset_alias(path, UNSAFE_IN_TCL_BRACES)) + "}"


def magic_path(path: Path) -> Path:
    """`path` for Magic's own argument parsing, which splits on whitespace."""
    return asset_alias(path, UNSAFE_IN_A_TOKEN)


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


def _unit(table: dict, key: str, prefix: str) -> str:
    value = _typed(table.get(key, "MB"), "str", f"{prefix}.{key}").upper()
    if value not in ("KB", "MB"):
        raise ConfigError(f"config key {prefix}.{key} must be KB or MB, got {value!r}")
    return value


def _lsf_settings(root: dict, base: Path) -> LsfSettings | None:
    """The optional [execution.lsf] table, or None when it is absent.

    A present table is validated whether or not it is enabled, so a typo in a
    parked configuration is still reported by `longhaul check`.
    """
    table = _optional_table(root, "execution.lsf")
    if table is None:
        return None
    prefix = "execution.lsf"
    enabled = _typed(_get(table, "enabled", prefix), "bool", f"{prefix}.enabled")
    queue = _typed(_get(table, "queue", prefix), "str", f"{prefix}.queue").strip()
    if not queue:
        raise ConfigError(f"config key {prefix}.queue must not be empty")
    project = table.get("project")
    if project is not None:
        project = _typed(project, "str", f"{prefix}.project").strip() or None
    work_dir = _asset(_typed(_get(table, "work_dir", prefix), "str", f"{prefix}.work_dir"), base)
    if work_dir.exists() and not work_dir.is_dir():
        raise ConfigError(f"config key {prefix}.work_dir must be a directory, got {work_dir}")
    env_items = table.get("env", [])
    if not isinstance(env_items, list):
        raise ConfigError(f"config key {prefix}.env must be a list")
    env = []
    for item in env_items:
        if not isinstance(item, str) or _ENV_NAME.match(item) is None:
            raise ConfigError(
                f"config key {prefix}.env must hold environment variable names, got {item!r}")
        env.append(item)
    return LsfSettings(
        enabled=enabled, queue=queue, project=project, work_dir=work_dir,
        max_jobs=_count(table, "max_jobs", prefix, 1),
        memory_mb=_count(table, "memory_mb", prefix, 1),
        timeout_s=_positive_float(table, "timeout_s", prefix),
        memory_unit=_unit(table, "memory_unit", prefix),
        slots=_count(table, "slots", prefix, 1) if "slots" in table else 2,
        memory_limit_mb=(_count(table, "memory_limit_mb", prefix, 1)
                         if "memory_limit_mb" in table else None),
        poll_interval_s=_positive_float(table, "poll_interval_s", prefix, 5.0),
        grace_s=_positive_float(table, "grace_s", prefix, 60.0, allow_zero=True),
        env=tuple(env))


def _variation_sigma(root: dict) -> float:
    """The [variation] sigma multiplier: how many sigmas the bounds report.

    0 disables variation; it changes no simulation, so it is not part of the
    probe identity.
    """
    table = _optional_table(root, "variation")
    if table is None or "sigma" not in table:
        return 3.0
    return _positive_float(table, "sigma", "variation", allow_zero=True)


def _check_values(cfg: Config) -> None:
    """Range checks on values the solve and the deck divide by or count with."""
    if cfg.max_stages < 1:
        raise ConfigError(f"config key solve.max_stages must be at least 1, got {cfg.max_stages}")
    if not (math.isfinite(cfg.max_pi_segment_um) and cfg.max_pi_segment_um > 0):
        raise ConfigError(
            f"config key path.max_pi_segment_um must be finite and above 0, "
            f"got {cfg.max_pi_segment_um}")
    if not (math.isfinite(cfg.default_length_um) and cfg.default_length_um > 0):
        raise ConfigError(
            f"config key path.default_length_um must be finite and above 0, "
            f"got {cfg.default_length_um}")
    if cfg.default_drive < 1:
        raise ConfigError(f"config key cells.default_drive must be at least 1, "
                          f"got {cfg.default_drive}")
    if cfg.via_cuts_default not in cfg.via_cut_choices:
        raise ConfigError(f"config key wire.via_cuts.default must be one of "
                          f"{list(cfg.via_cut_choices)}, got {cfg.via_cuts_default}")
    if not (math.isfinite(cfg.pull_ohms) and cfg.pull_ohms >= 0):
        raise ConfigError(f"config key experimental.pull_ohms must be finite and at least 0, "
                          f"got {cfg.pull_ohms}")
    if not math.isfinite(cfg.tc_reference_c):
        raise ConfigError(f"config key rc.tc_reference_c must be finite, "
                          f"got {cfg.tc_reference_c}")
    # A percentage of the supply: 0 never crosses and 100 is the rail, so neither
    # can be the delay target.
    if not (math.isfinite(cfg.delay_target_swing_pct) and 0 < cfg.delay_target_swing_pct < 100):
        raise ConfigError(
            f"config key measure.delay_target_swing_pct must be finite and strictly between "
            f"0 and 100, got {cfg.delay_target_swing_pct}")


def load_config(path: Path) -> Config:
    path = Path(path).expanduser().resolve()
    try:
        with path.open("rb") as f:
            root = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc

    if not isinstance(root.get("spice", {}), dict):
        raise ConfigError(f"config key spice must be a table, got {root['spice']!r}")
    if "netlist_source" in root.get("spice", {}):
        raise ConfigError(
            "spice.netlist_source was removed in 0.4.0: every cell netlist is extracted from "
            '[spice.lpe] gds; vary [spice.lpe.reduce] algorithm instead ("lump" is the most '
            "reduced)")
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
        models.append(ModelLib(
            _asset(_typed(_get(entry, "path", where), "str", f"{where}.path"), base),
            _typed(_get(entry, "section", where), "str", f"{where}.section"),
        ))
    cuts = _list(root, "wire.via_cuts.choices")
    for c in cuts:
        _typed(c, "int", "wire.via_cuts.choices")
    tran_step_ps, tran_step_auto = _step_policy(root, "solve.tran_step")

    cfg = Config(
        path=path,
        liberty_search_paths=_paths(root, "liberty.search_paths", base),
        liberty_sources=tuple(sources),
        pvt_regex=_scalar(root, "liberty.pvt_regex", "str"),
        corner_names=_str_map(root, "liberty.corner_names", "str"),
        cell_regex=_scalar(root, "cells.regex", "str"),
        default_family=_scalar(root, "cells.default_family", "str"),
        default_drive=_scalar(root, "cells.default_drive", "int"),
        default_length_um=_scalar(root, "path.default_length_um", "float"),
        max_pi_segment_um=_scalar(root, "path.max_pi_segment_um", "float"),
        length_step_um=_positive(root, "path.length_step_um"),
        layer=_scalar(root, "wire.layer", "str"),
        ground_plane=_scalar(root, "wire.ground_plane", "str"),
        over_layer=_scalar(root, "wire.over_layer", "str"),
        via_cut_choices=tuple(cuts),
        via_cuts_default=_scalar(root, "wire.via_cuts.default", "int"),
        width_factor=_range(root, "wire.width_factor"),
        spacing_factor=_range(root, "wire.spacing_factor"),
        cap_multiplier=_range(root, "wire.cap_multiplier"),
        pull_ohms=_scalar(root, "experimental.pull_ohms", "float"),
        magic_tech=_asset(_scalar(root, "rc.magic_tech", "str"), base),
        magicrc=_asset(_scalar(root, "rc.magicrc", "str"), base),
        magic_style=_scalar(root, "rc.magic_style", "str"),
        rc_corner=_scalar(root, "rc.corner", "str"),
        tc_reference_c=_scalar(root, "rc.tc_reference_c", "float"),
        magic_layers=_str_map(root, "rc.magic_layers", "str"),
        magic_vias=_str_map(root, "rc.magic_vias", "str"),
        tc1_ppm_per_k=_str_map(root, "rc.tc1_ppm_per_k", "float"),
        supply_pin_ohms=_range(root, "supply.pin_ohms"),
        default_max_tran_ns=_positive(root, "solve.default_max_tran_ns"),
        max_tran_step_ns=_positive(root, "solve.max_tran_step_ns"),
        max_stages=_scalar(root, "solve.max_stages", "int"),
        tran_step_ps=tran_step_ps,
        tran_step_auto=tran_step_auto,
        tran_step_scale=_optional_positive(root, "solve.tran_step_scale", 1.0),
        delay_target_swing_pct=_scalar(
            root, "measure.delay_target_swing_pct", "float"),
        end_load_enabled=_scalar(root, "end_load.enabled", "bool"),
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
        reduce_algorithm=_enum(
            root, "spice.lpe.reduce.algorithm", ("none", "ticer", "merge", "lump")),
        reduce_tau=_positive(root, "spice.lpe.reduce.tau"),
        reduce_max_fill=_at_least(root, "spice.lpe.reduce.max_fill", "int", 0),
        reduce_r_threshold=_at_least(root, "spice.lpe.reduce.r_threshold", "float", 0.0),
        reduce_short_body_to_rail=_scalar(
            root, "spice.lpe.reduce.short_body_to_rail", "bool"),
        reduce_binary=_reducer(root, base),
        osdi=_paths(root, "spice.osdi", base),
        models=tuple(models),
        variation_sigma=_variation_sigma(root),
        execution_lsf=_lsf_settings(root, base),
    )
    _check_values(cfg)
    return cfg

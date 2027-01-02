"""Find the options a main config file does not have yet, and add them on request.

Runs never write the config: a missing option takes its default in memory and
the run reports that. `longhaul check --update` is the only writer; it inserts
every missing registry option at the parser's own default, so loading the file
afterwards gives the same Config as before. The registry is explicit: only
options listed in OPTIONS are ever added, and optional feature tables are
never introduced.
"""

import json
import math
import os
import stat
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit import comment as toml_comment
from tomlkit import nl as toml_nl
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AoT, InlineTable, Table, Whitespace

from longhaul.column_layout import OPTIMIZE_COLUMN_IDS, SWEEP_COLUMN_IDS, known_ids
from longhaul.config import (
    GUI_LENGTH_UNITS,
    GUI_THEMES,
    GUI_TIME_UNITS,
    LsfSettings,
    load_config,
    load_config_text,
)
from longhaul.errors import ConfigError
from longhaul.study_update import present_study_obsolete_keys, study_remedy

_GUI_THEME_COMMENT = (
    'Desktop color theme: "longhaul" (default) or "racing".')
_GUI_UNIT_COMMENTS = {
    "time_unit": 'Display/input time unit: "auto" (default), "ps", or "ns".',
    "length_unit": 'Display/input route-length unit: "um" (default), "mm", or "auto".',
}
_GUI_COLUMN_COMMENTS = {
    "optimize_column_order": (
        "Optimize results table column ids, first to last.\n"
        "Ids left out keep their default order."),
    "optimize_hidden_columns": (
        "Optimize results table column ids hidden from view\n"
        "(Rank is always shown)."),
    "sweep_column_order": (
        "Sweep results table column ids, first to last.\n"
        "Ids left out keep their default order."),
    "sweep_hidden_columns": (
        "Sweep results table column ids hidden from view\n"
        "(# is always shown)."),
}


@dataclass(frozen=True)
class Option:
    key: str            # dotted, e.g. "execution.abort_on_failure"
    default: object     # a TOML-representable value equal to the parser's default
    comment: str        # one or more lines, without the leading "# "


OPTIONS: tuple[Option, ...] = (
    Option(
        "liberty.skip_kinds",
        ["ccsn", "output_current", "driver_waveform", "internal_power", "constraint",
         "ccst", "ccsp", "retaining", "receiver_capacitance", "electromigration",
         "dynamic_current", "cell_delay", "transition"],
        "Liberty table kinds the parser skips at the byte level: everything\n"
        "longhaul never reads (it keeps ocv_sigma when present and pin\n"
        "capacitances). cell_delay and transition are always skipped; listing\n"
        "ocv_sigma skips LVF tables, and a positive N sigma then errors. An\n"
        "empty list skips nothing else."),
    Option(
        "liberty.index_dir", "",
        "Directory for Liberty cell-range indexes: the first selective parse of\n"
        "a library records where each cell lies, later ones read only the cells\n"
        "cells.regex selects. Empty = this run's cache; a shared directory keeps\n"
        "the index across runs (it is checked against each file's identity)."),
    Option(
        "liberty.workers", 0,
        "Liberty parse pool size: 0 sizes it from available memory (the largest\n"
        "estimated peaks that fit in 80% of it); a positive integer pins it.\n"
        "A pin cannot raise the memory ceiling, which covers every parse."),
    Option(
        "execution.abort_on_failure", False,
        "Stop a sweep or optimize run at its first failure instead of\n"
        "finishing the rest; results so far are kept."),
    Option(
        "path.mesh", "auto",
        'Wire mesh: "auto" sizes each piece from the coarse measured worst\n'
        "transition (at most 1% RC; fallback 8 pieces per stage), or a number\n"
        "is the maximum mesh piece length in um (at least 2 pieces per stage)."),
    Option(
        "path.mesh_rc_fraction", 0.01,
        "Auto mesh RC fraction: each piece's RC <= fraction x t_worst, in\n"
        "(0, 1); scalar or a [path.mesh_rc_fraction] table with default and\n"
        "per-layer overrides. 0.01 is calibrated (100 um Metal1 <= 0.08% error)."),
    Option(
        "measure.ir_drop.window_start_pct", 10.0,
        "Start of the IR self-drop window, as the input's percentage of the\n"
        "supply swing."),
    Option(
        "measure.ir_drop.window_end_pct", 75.0,
        "End of the IR self-drop window, as the output's percentage of the\n"
        "supply swing."),
    Option(
        "rc.backend", "magic",
        'Wire RC backend: "magic", or a "module:callable" site factory.'),
    Option(
        "solve.max_tran_range_ns", [0.01, 2.0],
        "Max-transition slider and check range [low, high] in ns, snapped to\n"
        "solve.max_tran_step_ns."),
    Option(
        "cells.boundary_regex", "",
        "Regex matching buffers and inverters allowed as the pre-driver and\n"
        "end-load cells. Empty falls back to cells.regex."),
    Option(
        "solve.predriver", "",
        "Selected pre-driver cell name from cells.boundary_regex (empty uses\n"
        "the configured end-load cell)."),
    Option(
        "solve.probe_window", 2,
        "Minimum width of a stage-count search round; the solve's slots widen\n"
        "the window."),
    Option(
        "solve.stimulus_ramp_ns", 0.03,
        "Full-swing ideal ramp into the pre-driver cell, in ns; the pre-driver\n"
        "drives stage 1's input pin."),
    Option(
        "solve.tran_step_scale", 1.0,
        "Multiplies the automatic transient step (convergence tests change it)."),
    Option(
        "solve.tran_step_divisor", 20.0,
        "Auto transient step: min(coarse worst transition, stage-1 input\n"
        "transition) / divisor, in ps; the stage-1 input is the limit ramp\n"
        "or solve.stimulus_ramp_ns on a no-limit deck. Fallback estimate /\n"
        "divisor clamped to 1-10 ps. Scalar or a [solve.tran_step_divisor]\n"
        "table with default and per-layer overrides."),
    Option(
        "spice.simulator", "ngspice",
        'The transient simulator: "ngspice" or "spectre".'),
    Option(
        "spice.simulator_args", [],
        "Extra command-line arguments passed verbatim to the simulator\n"
        '(for example ["+aps", "+mt=4"] for Spectre). Longhaul still owns\n'
        "batch/format/raw/log flags and the deck filename."),
    Option(
        "spice.deck_lines", [],
        "Extra lines inserted into every simulated SPICE deck before the\n"
        "analysis runs (for example .option cards or Spectre simulator\n"
        "options blocks)."),
    Option(
        "spice.deck_timeout_min", 10.0,
        "Per-deck simulator timeout in minutes for ngspice, Spectre and the\n"
        "drive measurement; 0 = no timeout. Not part of the probe key."),
)

# Config keys that were removed but still load (ignored by runs): `check`
# reports them, and `check --update` deletes their lines. Value is the reason
# the report names.
OBSOLETE_KEYS: tuple[tuple[str, str], ...] = (
    ("solve.scan_start", "the stage search has one algorithm"),
    ("path.pi_per_span", "the wire mesh is set by path.mesh"),
    ("end_load.enabled", "the end load is always enabled"),
    ("decap.neighbors", "decaps are always placed on all stage drivers"),
)


@dataclass(frozen=True)
class Missing:
    path: Path
    options: tuple[Option, ...]     # the registry options the file lacks, in registry order
    writable: bool


def _has_key(root: dict, key: str) -> bool:
    node: Any = root
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def obsolete_options(path: Path) -> tuple[tuple[str, str], ...]:
    """The removed keys `path` still carries, as (key, reason), in registry order."""
    path = Path(path).expanduser().resolve()
    try:
        root = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return ()
    return tuple((key, reason) for key, reason in OBSOLETE_KEYS
                 if _has_key(root, key))


def obsolete_notice(path: Path, obsolete: Sequence[tuple[str, str]]) -> str:
    """The lines naming removed keys still in `path`, and how to delete them."""
    path = Path(path)
    lines = [f"  no longer used: {key} ({reason})" for key, reason in obsolete]
    lines.append(f"  run: longhaul check --config {path} --update   "
                 "(adds missing options and deletes no-longer-used options; "
                 "needs a config that otherwise validates)")
    return "\n".join(lines)


def _format_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return json.dumps(value)
    return repr(value)


def _backup_candidate(path: Path, number: int) -> Path:
    suffix = ".bak" if number == 0 else f".bak.{number}"
    return path.with_name(path.name + suffix)


def _backup_path(path: Path) -> Path:
    """The first free backup name beside `path`: .bak, then .bak.1, .bak.2, ..."""
    number = 0
    while True:
        candidate = _backup_candidate(path, number)
        if not candidate.exists():
            return candidate
        number += 1


def _value_text(option: Option) -> str:
    return f"{option.key} = {_format_value(option.default)}"


def missing_options(path: Path) -> Missing:
    """The registry options the TOML file at `path` lacks, and whether it is writable."""
    path = Path(path)
    root = tomllib.loads(path.read_text(encoding="utf-8"))
    options = tuple(option for option in OPTIONS if not _has_key(root, option.key))
    return Missing(path, options, os.access(path, os.W_OK))


def updated_line(missing: Missing, backup: Path | str | None = None) -> str:
    n = len(missing.options)
    backup_path = (Path(backup) if backup is not None
                   else _backup_path(missing.path))
    suffix = f" (backup {backup_path.name})"
    return (f"updated {missing.path}: added {n} new option(s) at their defaults"
            f"{suffix}")


def config_hint(path: Path) -> str:
    """The two lines appended wherever a bad config stops a command. Empty when
    there is no config to check: a missing or unreadable file, or not TOML."""
    path = Path(path)
    try:
        with path.expanduser().open("rb") as f:
            tomllib.load(f)
    except (OSError, ValueError):
        return ""
    return (f"run: longhaul check --config {path}   "
            "(lists every problem and the options this config lacks)\n"
            f"run: longhaul check --config {path} --update   "
            "(adds the missing options at their defaults; needs a config that "
            "otherwise validates)")


def uses_defaults(missing: Missing) -> str:
    lines = [(f"{missing.path} was not updated. This run uses the default value "
              f"for each missing option:")]
    lines += [f"  this run uses `{_value_text(option)}`" for option in missing.options]
    return "\n".join(lines)


def _reindex(container: Any) -> None:
    """Rebuild a tomlkit Container's key -> body-position map after a move."""
    positions: dict[Any, int | tuple[int, ...]] = {}
    for index, (key, _item) in enumerate(container.body):
        if key is None:
            continue
        previous = positions.get(key)
        if previous is None:
            positions[key] = index
        else:
            earlier = previous if isinstance(previous, tuple) else (previous,)
            positions[key] = (*earlier, index)
    container._map = positions


def _place_key(container: Any, leaf: str, text: str) -> bool:
    """Move the just-added `leaf` right after the table's last key, under its comment.

    tomlkit appends a new key after everything in the table's body, which
    includes the comment lines that introduce the *next* table header (or a
    sub-table): the key would land between that comment and its header. The
    key goes instead after the table's last key/value, preceded by a blank line
    and its own comment, so every existing comment stays beside what it
    describes.
    """
    body = container.body
    index = next((i for i, (key, _item) in enumerate(body)
                  if key is not None and str(key).strip() == leaf), None)
    if index is None:
        return False
    entry = body.pop(index)
    last = max((i for i, (key, item) in enumerate(body)
                if key is not None and not isinstance(item, (Table, AoT))), default=-1)
    block = [(None, toml_comment(line)) for line in text.split("\n")] + [entry]
    if last >= 0:
        block.insert(0, (None, toml_nl()))
    body[last + 1:last + 1] = block
    _reindex(container)
    return True


def _indents(containers: list[Any]) -> list[tuple[Any, str]]:
    """Every existing item's leading whitespace, to undo what an append changes."""
    found = []
    for container in containers:
        for _key, item in container.body:
            if not isinstance(item, Whitespace):
                found.append((item, item.trivia.indent))
    return found


def _add_key(table: Any, option: Option) -> None:
    leaf = option.key.rsplit(".", 1)[1]
    if isinstance(table, InlineTable):
        table[leaf] = option.default
        return  # an inline table cannot carry a comment line
    containers = ([table.value] if isinstance(table, Table)
                  else [part.value for part in getattr(table, "_tables", ())])
    # Appending before a sub-table gives its header a blank line of indent;
    # once the key moves up, that would leave a stray blank line.
    indents = _indents(containers)
    table[leaf] = option.default
    for container in containers:  # an OutOfOrderTableProxy spans several
        if _place_key(container, leaf, option.comment):
            break
    for item, indent in indents:
        item.trivia.indent = indent


def _find_table(doc: Any, parents: tuple[str, ...]) -> Any:
    table = doc
    for part in parents:
        if part not in table:
            return None
        table = table[part]
        if not (isinstance(table, (Table, InlineTable))
                or hasattr(table, "_tables")):
            return None
    return table


def _table_snippet(parents: tuple[str, ...], options: list[Option]) -> str:
    lines = [f"[{'.'.join(parents)}]"]
    for option in options:
        for comment_line in option.comment.split("\n"):
            lines.append(f"# {comment_line}")
        leaf = option.key.rsplit(".", 1)[1]
        lines.append(f"{leaf} = {_format_value(option.default)}")
    return "\n".join(lines) + "\n"


def _ensure_blank_line(doc: Any) -> None:
    current = tomlkit.dumps(doc)
    if current and not current.endswith("\n\n"):
        doc.add(toml_nl())
        if not current.endswith("\n"):
            doc.add(toml_nl())


def _append_table(doc: Any, parents: tuple[str, ...], options: list[Option]) -> None:
    snippet = tomlkit.parse(_table_snippet(parents, options))
    head = parents[0]
    _ensure_blank_line(doc)
    doc.add(head, snippet[head])


def _updated_text(text: str, options: Sequence[Option]) -> str:
    root = tomllib.loads(text)
    todo = [option for option in options if not _has_key(root, option.key)]
    if not todo:
        return text
    doc = tomlkit.parse(text)
    groups: dict[tuple[str, ...], list[Option]] = {}
    for option in todo:
        *parents, _leaf = option.key.split(".")
        groups.setdefault(tuple(parents), []).append(option)
    for parents, group in groups.items():
        table = _find_table(doc, parents)
        if table is None and parents[0] not in doc:
            _append_table(doc, parents, group)
            continue
        if table is None:
            table = _ensure_toml_table(doc, ".".join(parents))
        for option in group:
            _add_key(table, option)
    return tomlkit.dumps(doc)


def _write_backup(path: Path, original: str) -> Path | None:
    """Write `original` to the first free `.bak` name without overwriting.

    Returns the backup path actually written, or None when the directory
    refuses it (a read-only directory still lets the writable file itself
    change).
    """
    number = 0
    while True:
        candidate = _backup_candidate(path, number)
        try:
            with candidate.open("x", encoding="utf-8") as handle:
                handle.write(original)
            return candidate
        except FileExistsError:
            number += 1
        except OSError:
            return None


def _write_file(path: Path, text: str) -> None:
    data = text.encode("utf-8")
    mode = stat.S_IMODE(path.stat().st_mode)
    temp_name: str | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
        return
    except OSError:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    # A read-only directory refuses the temp file; a writable config file
    # can still be rewritten in place.
    with path.open("wb") as handle:
        handle.write(data)


def apply_update(path: Path, options: Sequence[Option]) -> None:
    """Write `options` into the config at `path` at their defaults.

    Keeps a `.bak` copy of the original and writes atomically when the
    directory allows it, falling back to an in-place rewrite otherwise.
    Raises OSError when the file cannot be written.
    """
    path = Path(path).expanduser().resolve()
    if not options:
        return
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    original = path.read_text(encoding="utf-8")
    try:
        updated = _updated_text(original, options)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    _write_validated_config(path, original, updated)


def _write_validated_config(path: Path, original: str, updated: str) -> Path | None:
    if updated == original:
        return None
    load_config_text(path, updated)
    backup = _write_backup(path, original)
    _write_file(path, updated)
    return backup


def _drop_unknown_gui_columns(text: str) -> tuple[str, tuple[str, ...]]:
    """Remove unknown ids from `[gui]` Optimize and Sweep column lists."""
    doc = tomlkit.parse(text)
    gui = doc.get("gui")
    if not isinstance(gui, dict):
        return text, ()
    dropped: list[str] = []
    for key, valid in (
        ("optimize_column_order", OPTIMIZE_COLUMN_IDS),
        ("optimize_hidden_columns", OPTIMIZE_COLUMN_IDS),
        ("sweep_column_order", SWEEP_COLUMN_IDS),
        ("sweep_hidden_columns", SWEEP_COLUMN_IDS),
    ):
        if key not in gui or not isinstance(gui[key], list):
            continue
        values = [str(item) for item in gui[key]]
        kept, unknown = known_ids(values, valid)
        if unknown:
            dropped.extend(unknown)
            _set_key_preserving_comments(gui, key, list(kept))
    if not dropped:
        return text, ()
    return tomlkit.dumps(doc), tuple(dict.fromkeys(dropped))


def _delete_dotted_key(doc: Any, key: str) -> bool:
    """Delete one dotted key from a tomlkit doc, with its directly-above comments."""
    *parents, leaf = key.split(".")
    node: Any = doc
    for part in parents:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    if not isinstance(node, dict) or leaf not in node:
        return False
    container = getattr(node, "value", None)
    body = getattr(container, "body", None)
    if body is not None:
        index = next((i for i, (k, _item) in enumerate(body)
                      if k is not None and str(k).strip() == leaf), None)
        if index is not None:
            # The comment lines directly above an option describe it.
            start = index
            while start > 0 and type(body[start - 1][1]).__name__ == "Comment":
                start -= 1
            del body[start:index + 1]
            _reindex(container)
            return True
    del node[leaf]
    return True


def _drop_obsolete_keys(text: str) -> tuple[str, tuple[str, ...]]:
    """Remove removed-but-accepted keys (`OBSOLETE_KEYS`) and their comment block."""
    doc = tomlkit.parse(text)
    removed = [key for key, _reason in OBSOLETE_KEYS
               if _delete_dotted_key(doc, key)]
    if not removed:
        return text, ()
    return tomlkit.dumps(doc), tuple(removed)


def update_config_cli(path: Path) -> None:
    """Add missing options, drop unknown `[gui]` column ids and no-longer-used keys.

    The only writer of a config file. A config that does not validate raises
    ConfigError and is never updated, so the caller shows that error (with
    the check hint) instead of a half-updated file.
    """
    path = Path(path).expanduser().resolve()
    load_config(path)  # validate first; ConfigError propagates
    missing = missing_options(path)
    original = path.read_text(encoding="utf-8")
    updated = _updated_text(original, missing.options) if missing.options else original
    updated, dropped = _drop_unknown_gui_columns(updated)
    updated, obsolete = _drop_obsolete_keys(updated)
    if updated == original:
        print(f"{path}: no missing options")
        return
    backup = _write_validated_config(path, original, updated)
    if missing.options:
        line = (updated_line(missing, backup) if backup is not None
                else updated_line(missing))
        if backup is None:
            line = line.rsplit(" (backup ", 1)[0]
        print(line)
        if dropped:
            print(f"dropped unknown [gui] Optimize column id(s): {', '.join(dropped)}")
        if obsolete:
            print(f"dropped no-longer-used option(s): {', '.join(obsolete)}")
    else:
        changes = []
        if dropped:
            changes.append(
                f"dropped unknown [gui] Optimize column id(s): {', '.join(dropped)}")
        if obsolete:
            changes.append(f"dropped no-longer-used option(s): {', '.join(obsolete)}")
        suffix = f" (backup {backup.name})" if backup is not None else ""
        print(f"updated {path}: {'; '.join(changes)}{suffix}")


def _write_gui_column_pair(
    doc: Any,
    order_key: str,
    hidden_key: str,
    order: Sequence[str],
    hidden: Sequence[str],
) -> None:
    """Set two `[gui]` column list keys, adding comments for new keys."""
    order_values = list(order)
    hidden_values = list(hidden)
    for key, values in ((order_key, order_values), (hidden_key, hidden_values)):
        if not all(isinstance(item, str) for item in values):
            raise ConfigError(f"config key gui.{key} must be a list of strings")
    if "gui" not in doc:
        _append_table(doc, ("gui",), [
            Option(f"gui.{order_key}", order_values, _GUI_COLUMN_COMMENTS[order_key]),
            Option(f"gui.{hidden_key}", hidden_values, _GUI_COLUMN_COMMENTS[hidden_key]),
        ])
        return
    gui = _ensure_toml_table(doc, "gui")
    for key, values in ((order_key, order_values), (hidden_key, hidden_values)):
        if key in gui:
            gui[key] = values
        else:
            _add_key(gui, Option(f"gui.{key}", values, _GUI_COLUMN_COMMENTS[key]))


def _write_gui_columns(
    doc: Any, order: Sequence[str], hidden: Sequence[str]
) -> None:
    """Set the two `[gui]` Optimize column lists, adding comments for new keys."""
    _write_gui_column_pair(
        doc, "optimize_column_order", "optimize_hidden_columns", order, hidden)


def update_gui_columns(
    path: Path,
    *,
    optimize_column_order: Sequence[str],
    optimize_hidden_columns: Sequence[str],
) -> None:
    """Write `[gui]` Optimize table columns, keeping comments and a `.bak`."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    original = path.read_text(encoding="utf-8")
    doc = _parse_toml_doc(path, original)
    _write_gui_columns(doc, optimize_column_order, optimize_hidden_columns)
    _write_validated_config(path, original, tomlkit.dumps(doc))


def _write_gui_theme(doc: Any, theme: str) -> None:
    """Set `[gui] theme`, adding the table/key and its comment when new."""
    if not isinstance(theme, str) or theme not in GUI_THEMES:
        raise ConfigError(
            f"config key gui.theme must be one of {', '.join(GUI_THEMES)}, got {theme!r}")
    option = Option("gui.theme", theme, _GUI_THEME_COMMENT)
    if "gui" not in doc:
        _append_table(doc, ("gui",), [option])
        return
    gui = _ensure_toml_table(doc, "gui")
    if "theme" in gui:
        _set_key_preserving_comments(gui, "theme", theme)
    else:
        _add_key(gui, option)


def update_gui_theme(path: Path, theme: str) -> None:
    """Write `[gui] theme`, keeping comments and a numbered `.bak`."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    original = path.read_text(encoding="utf-8")
    doc = _parse_toml_doc(path, original)
    _write_gui_theme(doc, theme)
    _write_validated_config(path, original, tomlkit.dumps(doc))


def _write_gui_units(
    doc: Any, *, time_unit: str | None = None, length_unit: str | None = None
) -> None:
    """Set `[gui] time_unit` and/or `length_unit`, adding comments when new."""
    updates: list[tuple[str, str]] = []
    if time_unit is not None:
        if not isinstance(time_unit, str) or time_unit not in GUI_TIME_UNITS:
            raise ConfigError(
                f"config key gui.time_unit must be one of {', '.join(GUI_TIME_UNITS)}, "
                f"got {time_unit!r}")
        updates.append(("time_unit", time_unit))
    if length_unit is not None:
        if not isinstance(length_unit, str) or length_unit not in GUI_LENGTH_UNITS:
            raise ConfigError(
                f"config key gui.length_unit must be one of {', '.join(GUI_LENGTH_UNITS)}, "
                f"got {length_unit!r}")
        updates.append(("length_unit", length_unit))
    if not updates:
        return
    if "gui" not in doc:
        _append_table(doc, ("gui",), [
            Option(f"gui.{key}", value, _GUI_UNIT_COMMENTS[key])
            for key, value in updates
        ])
        return
    gui = _ensure_toml_table(doc, "gui")
    for key, value in updates:
        if key in gui:
            _set_key_preserving_comments(gui, key, value)
        else:
            _add_key(gui, Option(f"gui.{key}", value, _GUI_UNIT_COMMENTS[key]))


def update_gui_units(
    path: Path, *, time_unit: str | None = None, length_unit: str | None = None
) -> None:
    """Write `[gui]` display unit preferences, keeping comments and a `.bak`."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    original = path.read_text(encoding="utf-8")
    doc = _parse_toml_doc(path, original)
    _write_gui_units(doc, time_unit=time_unit, length_unit=length_unit)
    _write_validated_config(path, original, tomlkit.dumps(doc))


def report_missing_cli(path: Path) -> None:
    """Report the missing options a CLI run takes at their defaults; never writes.

    A config that does not load is left alone so the load itself shows the
    existing error.
    """
    path = Path(path).expanduser().resolve()
    try:
        load_config(path)
    except ConfigError:
        return
    missing = missing_options(path)
    obsolete = obsolete_options(path)
    if not missing.options and not obsolete:
        return
    if missing.options:
        print(uses_defaults(missing), file=sys.stderr)
    if obsolete:
        print(f"{path}: no-longer-used option(s):", file=sys.stderr)
        print(obsolete_notice(path, obsolete), file=sys.stderr)
    elif missing.options:
        print(f"run: longhaul check --config {path} --update   "
              "(adds the missing options at their defaults; needs a config that "
              "otherwise validates)", file=sys.stderr)


def report_config_cli(path: Path) -> None:
    """Report the missing and no-longer-used options for `longhaul check`; never writes."""
    path = Path(path).expanduser().resolve()
    try:
        load_config(path)
    except ConfigError:
        return
    missing = missing_options(path)
    obsolete = obsolete_options(path)
    if not missing.options and not obsolete:
        return
    if missing.options:
        print(f"{path}: missing {len(missing.options)} new option(s):", file=sys.stderr)
        for option in missing.options:
            print(f"  {_value_text(option)}", file=sys.stderr)
    if obsolete:
        print(f"{path}: no-longer-used option(s):", file=sys.stderr)
        for key, reason in obsolete:
            print(f"  {key} is no longer used ({reason})", file=sys.stderr)
    print(f"  run: longhaul check --config {path} --update   "
          "(adds missing options and deletes no-longer-used options; needs a "
          "config that otherwise validates)", file=sys.stderr)


def config_notice_gui(path: Path) -> str | None:
    """The status-bar notice for the options `path` lacks or no longer uses, or None; never writes.

    Shown at GUI open and reload in place of the old silent update: the run
    uses each missing option's default in memory, and the notice names the
    one command that adds them to the file.
    """
    path = Path(path).expanduser().resolve()
    try:
        load_config(path)
    except ConfigError:
        return None
    missing = missing_options(path)
    obsolete = obsolete_options(path)
    if not missing.options and not obsolete:
        return None
    lines: list[str] = []
    if missing.options:
        lines.append(uses_defaults(missing))
    if obsolete:
        lines.append(f"{path}: no-longer-used option(s):")
        lines.append(obsolete_notice(path, obsolete))
    if missing.options and not obsolete:
        lines.append(f"run: longhaul check --config {path} --update   "
                     "(adds the missing options at their defaults; needs a config "
                     "that otherwise validates)")
    return "\n".join(lines)


def _ensure_toml_table(doc: Any, dotted: str) -> Any:
    table: Any = doc
    for part in dotted.split("."):
        if part not in table:
            inline = isinstance(table, InlineTable) or (
                isinstance(table, Table) and table.is_super_table())
            table[part] = tomlkit.inline_table() if inline else tomlkit.table()
        node = table[part]
        if not (isinstance(node, (Table, InlineTable))
                or hasattr(node, "_tables")):
            raise ConfigError(f"config key {part} must be a table, got {node!r}")
        table = node
    return table


def _set_key_preserving_comments(table: Any, key: str, value: Any) -> None:
    """Set `table[key] = value`, keeping new keys above trailing section comments."""
    if key in table or isinstance(table, InlineTable):
        table[key] = value
        return
    containers = ([table.value] if isinstance(table, Table)
                  else [part.value for part in getattr(table, "_tables", ())])
    if not containers and hasattr(table, "body"):
        containers = [table]
    indents = _indents(containers)
    table[key] = value
    for container in containers:
        body = container.body
        index = next((i for i, (k, _item) in enumerate(body)
                      if k is not None and str(k).strip() == key), None)
        if index is None:
            continue
        entry = body.pop(index)
        last = max((i for i, (k, item) in enumerate(body)
                    if k is not None and not isinstance(item, (Table, AoT))), default=-1)
        body.insert(last + 1, entry)
        _reindex(container)
        break
    for item, indent in indents:
        item.trivia.indent = indent


def _parse_toml_doc(path: Path, text: str) -> Any:
    try:
        return tomlkit.parse(text)
    except TOMLKitError as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from None


def update_reduce_settings(
    path: Path,
    *,
    algorithm: str,
    tau: float,
    max_fill: int,
    r_threshold: float,
    short_body_to_rail: bool,
    merge_options: dict | None = None,
    probe_window: int | None = None,
    stimulus_ramp_ns: float | None = None,
    max_tran_range_ns: Sequence[float] | None = None,
    mesh: str | float | None = None,
    mesh_rc_fraction: object = None,
    tran_step_divisor: object = None,
    local_max_jobs: int | None = None,
    execution_lsf: LsfSettings | None = None,
    deck_timeout_min: float | None = None,
    optimize_column_order: Sequence[str] | None = None,
    optimize_hidden_columns: Sequence[str] | None = None,
    sweep_column_order: Sequence[str] | None = None,
    sweep_hidden_columns: Sequence[str] | None = None,
) -> None:
    """Write the GUI's reducer, stage search, execution and table settings together.

    Validates the resulting TOML via `load_config` before creating a `.bak`
    backup and replacing `path` atomically.
    """
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    if not isinstance(algorithm, str):
        raise ConfigError(
            f"config key spice.lpe.reduce.algorithm must be a string, got {algorithm!r}")
    if isinstance(tau, bool) or not isinstance(tau, (int, float)) or not math.isfinite(float(tau)):
        raise ConfigError(
            f"config key spice.lpe.reduce.tau must be a finite number, got {tau!r}")
    if isinstance(max_fill, bool) or not isinstance(max_fill, int):
        raise ConfigError(
            f"config key spice.lpe.reduce.max_fill must be an integer, got {max_fill!r}")
    if (isinstance(r_threshold, bool) or not isinstance(r_threshold, (int, float))
            or not math.isfinite(float(r_threshold))):
        raise ConfigError(
            f"config key spice.lpe.reduce.r_threshold must be a finite number, got {r_threshold!r}")
    if not isinstance(short_body_to_rail, bool):
        raise ConfigError(
            "config key spice.lpe.reduce.short_body_to_rail must be a boolean, "
            f"got {short_body_to_rail!r}")
    if probe_window is not None and (
        isinstance(probe_window, bool) or not isinstance(probe_window, int) or probe_window < 1
    ):
        raise ConfigError(
            f"config key solve.probe_window must be an integer of at least 1, got {probe_window!r}")
    if stimulus_ramp_ns is not None and (
        isinstance(stimulus_ramp_ns, bool)
        or not isinstance(stimulus_ramp_ns, (int, float))
        or not (math.isfinite(float(stimulus_ramp_ns)) and float(stimulus_ramp_ns) > 0)
    ):
        raise ConfigError(
            "config key solve.stimulus_ramp_ns must be finite and > 0, "
            f"got {stimulus_ramp_ns!r}")
    if max_tran_range_ns is not None:
        if (isinstance(max_tran_range_ns, (str, bytes, bytearray))
                or not isinstance(max_tran_range_ns, Sequence)
                or len(max_tran_range_ns) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float))
                       or not (math.isfinite(float(v)) and float(v) > 0)
                       for v in max_tran_range_ns)):
            raise ConfigError(
                "config key solve.max_tran_range_ns must hold two finite positive "
                f"numbers, got {max_tran_range_ns!r}")
        if not float(max_tran_range_ns[0]) < float(max_tran_range_ns[1]):
            raise ConfigError(
                "config key solve.max_tran_range_ns must have low < high, "
                f"got {max_tran_range_ns!r}")
    from longhaul.config import DEFAULT_MESH, LayerSetting

    def check_layer_setting(name: str, value: object, requirement: str, valid):
        if value is None:
            return None
        if isinstance(value, LayerSetting):
            items = {"default": value.default, **value.layers}
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            items = {"default": float(value)}
        else:
            raise ConfigError(
                f"config key {name} must be a finite number {requirement}, got {value!r}")
        numbers = {}
        for part, item in items.items():
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ConfigError(
                    f"config key {name}.{part} must be a finite number {requirement}, "
                    f"got {item!r}")
            number = float(item)
            if not (math.isfinite(number) and valid(number)):
                raise ConfigError(
                    f"config key {name}.{part} must be a finite number {requirement}, "
                    f"got {item!r}")
            numbers[part] = number
        return LayerSetting(numbers["default"], {k: v for k, v in numbers.items()
                                                if k != "default"})

    divisor_setting = check_layer_setting(
        "solve.tran_step_divisor", tran_step_divisor, "> 1", lambda v: v > 1)
    fraction_setting = check_layer_setting(
        "path.mesh_rc_fraction", mesh_rc_fraction, "strictly between 0 and 1",
        lambda v: 0 < v < 1)
    if mesh is not None:
        if isinstance(mesh, str):
            if mesh != DEFAULT_MESH:
                raise ConfigError(
                    f'config key path.mesh must be "auto" or a finite number of um '
                    f"above 0, got {mesh!r}")
            mesh_value: str | float = mesh
        elif (isinstance(mesh, bool) or not isinstance(mesh, (int, float))
              or not (math.isfinite(float(mesh)) and float(mesh) > 0)):
            raise ConfigError(
                f'config key path.mesh must be "auto" or a finite number of um '
                f"above 0, got {mesh!r}")
        else:
            mesh_value = float(mesh)
    else:
        mesh_value = None
    if local_max_jobs is not None and (
        isinstance(local_max_jobs, bool) or not isinstance(local_max_jobs, int) or local_max_jobs < 0
    ):
        raise ConfigError(
            f"config key execution.local_max_jobs must be an integer of at least 0, got {local_max_jobs!r}")
    if deck_timeout_min is not None and (
        isinstance(deck_timeout_min, bool)
        or not isinstance(deck_timeout_min, (int, float))
        or not (math.isfinite(float(deck_timeout_min)) and float(deck_timeout_min) >= 0)
    ):
        raise ConfigError(
            "config key spice.deck_timeout_min must be finite and >= 0, "
            f"got {deck_timeout_min!r}")
    original = path.read_text(encoding="utf-8")
    doc = _parse_toml_doc(path, original)
    reduce_table = _ensure_toml_table(doc, "spice.lpe.reduce")
    _set_key_preserving_comments(reduce_table, "algorithm", str(algorithm))
    _set_key_preserving_comments(reduce_table, "tau", float(tau))
    _set_key_preserving_comments(reduce_table, "max_fill", int(max_fill))
    _set_key_preserving_comments(reduce_table, "r_threshold", float(r_threshold))
    _set_key_preserving_comments(reduce_table, "short_body_to_rail", bool(short_body_to_rail))
    if merge_options is not None:
        for key, value in merge_options.items():
            if value is None:
                if key in reduce_table:
                    del reduce_table[key]
            elif value or value is False or key in reduce_table:
                _set_key_preserving_comments(
                    reduce_table, key, list(value) if key == "merge_key_params" else value)
    if (probe_window is not None or stimulus_ramp_ns is not None
            or max_tran_range_ns is not None or divisor_setting is not None
            or mesh_value is not None or fraction_setting is not None):
        solve_table = _ensure_toml_table(doc, "solve")
        if probe_window is not None:
            _set_key_preserving_comments(solve_table, "probe_window", probe_window)
        if stimulus_ramp_ns is not None:
            _set_key_preserving_comments(
                solve_table, "stimulus_ramp_ns", float(stimulus_ramp_ns))
        if max_tran_range_ns is not None:
            _set_key_preserving_comments(
                solve_table, "max_tran_range_ns",
                [float(v) for v in max_tran_range_ns])
        if divisor_setting is not None:
            value = (divisor_setting.default if not divisor_setting.layers else
                     {"default": divisor_setting.default, **divisor_setting.layers})
            _set_key_preserving_comments(solve_table, "tran_step_divisor", value)
        if mesh_value is not None or fraction_setting is not None:
            path_table = _ensure_toml_table(doc, "path")
            if mesh_value is not None:
                _set_key_preserving_comments(path_table, "mesh", mesh_value)
            if fraction_setting is not None:
                value = (fraction_setting.default if not fraction_setting.layers else
                         {"default": fraction_setting.default, **fraction_setting.layers})
                _set_key_preserving_comments(path_table, "mesh_rc_fraction", value)
    if deck_timeout_min is not None:
        spice = _ensure_toml_table(doc, "spice")
        _set_key_preserving_comments(
            spice, "deck_timeout_min", float(deck_timeout_min))
    if local_max_jobs is not None:
        execution = _ensure_toml_table(doc, "execution")
        if local_max_jobs or "local_max_jobs" in execution:
            _set_key_preserving_comments(execution, "local_max_jobs", local_max_jobs)
    if execution_lsf is not None:
        lsf = _ensure_toml_table(doc, "execution.lsf")
        for option in fields(execution_lsf):
            key = option.name
            value = getattr(execution_lsf, key)
            if value is None:
                if key in lsf:
                    del lsf[key]
            elif key in lsf or value != option.default:
                _set_key_preserving_comments(lsf, key, list(value) if key == "env" else value)
    if optimize_column_order is not None or optimize_hidden_columns is not None:
        gui = doc.get("gui")
        existing_order = (list(gui["optimize_column_order"])
                          if isinstance(gui, dict)
                          and isinstance(gui.get("optimize_column_order"), list)
                          else [])
        existing_hidden = (list(gui["optimize_hidden_columns"])
                           if isinstance(gui, dict)
                           and isinstance(gui.get("optimize_hidden_columns"), list)
                           else [])
        _write_gui_columns(
            doc,
            existing_order if optimize_column_order is None
            else list(optimize_column_order),
            existing_hidden if optimize_hidden_columns is None
            else list(optimize_hidden_columns),
        )
    if sweep_column_order is not None or sweep_hidden_columns is not None:
        gui = doc.get("gui")
        existing_s_order = (list(gui["sweep_column_order"])
                            if isinstance(gui, dict)
                            and isinstance(gui.get("sweep_column_order"), list)
                            else [])
        existing_s_hidden = (list(gui["sweep_hidden_columns"])
                             if isinstance(gui, dict)
                             and isinstance(gui.get("sweep_hidden_columns"), list)
                             else [])
        _write_gui_column_pair(
            doc,
            "sweep_column_order",
            "sweep_hidden_columns",
            existing_s_order if sweep_column_order is None
            else list(sweep_column_order),
            existing_s_hidden if sweep_hidden_columns is None
            else list(sweep_hidden_columns),
        )
    _write_validated_config(path, original, tomlkit.dumps(doc))



def read_raw_mesh(path: Path) -> str | float | None:
    """The raw `path.mesh` in `path`, or None if absent/unreadable."""
    from longhaul.config import DEFAULT_MESH

    try:
        root = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    table = root.get("path")
    if not isinstance(table, dict) or "mesh" not in table:
        return DEFAULT_MESH
    val = table["mesh"]
    if isinstance(val, bool):
        return None
    if isinstance(val, str):
        return val if val == DEFAULT_MESH else None
    return float(val) if isinstance(val, (int, float)) else None


def update_mesh(path: Path, mesh: str | float) -> None:
    """Update `[path].mesh` in `path` preserving comments, after validation."""
    from longhaul.config import DEFAULT_MESH

    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    if isinstance(mesh, str):
        if mesh != DEFAULT_MESH:
            raise ConfigError(
                f'config key path.mesh must be "auto" or a finite number of um '
                f"above 0, got {mesh!r}")
        value: str | float = mesh
    elif (isinstance(mesh, bool) or not isinstance(mesh, (int, float))
          or not (math.isfinite(float(mesh)) and float(mesh) > 0)):
        raise ConfigError(
            f'config key path.mesh must be "auto" or a finite number of um '
            f"above 0, got {mesh!r}")
    else:
        value = float(mesh)
    original = path.read_text(encoding="utf-8")
    doc = _parse_toml_doc(path, original)
    path_table = _ensure_toml_table(doc, "path")
    _set_key_preserving_comments(path_table, "mesh", value)
    _write_validated_config(path, original, tomlkit.dumps(doc))


# -- study-file [sides] migration ---------------------------------------------

_STUDY_ROUTE_TABLE = {"solve": ("solve",), "sweep": ("sweep", "fixed"),
                      "optimize": ("lock",)}


def check_study_file(path: Path, kind: str, *, update: bool = False) -> str | None:
    """Report or rewrite a study file's old `[sides]` form and obsolete keys.

    Identical old sides become one symmetric setting; both old sides
    `mode = "shield"` become `shielded = true` on the route (and the switching
    keys are removed). No-longer-used keys from the shared study registry are
    deleted with their directly-above comments. Different sides, a one-sided
    shield, or an unsupported key raise PlanError naming the problem. Returns
    the report line when a change is needed (or was done), else None.
    """
    from longhaul.errors import PlanError
    from longhaul.sides import parse_sides

    path = Path(path).expanduser().resolve()
    try:
        original = path.read_text(encoding="utf-8")
        root = tomllib.loads(original)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise PlanError(f"{path}: cannot read study file: {exc}") from None
    obsolete = present_study_obsolete_keys(kind, root)
    raw_sides = root.get("sides")
    parsed = parse_sides(raw_sides) if raw_sides is not None else None
    legacy = parsed is not None and parsed.legacy
    if not legacy and not obsolete:
        return None
    if not update:
        lines = []
        if obsolete:
            keys = ", ".join(entry.key for entry in obsolete)
            lines.append(f"{path}: no-longer-used option(s): {keys}; "
                         f"{study_remedy(kind, path, 'remove it')}")
        if legacy:
            lines.append(
                f"{path}: old [sides] left/right form; run longhaul check --update "
                "--config <config> with this study option to rewrite it")
        return "\n".join(lines)

    doc = tomlkit.parse(original)
    if legacy:
        assert parsed is not None
        sides = doc.get("sides")
        if not isinstance(sides, dict):
            raise PlanError(f"{path}: sides must be a table")
        # Remove the old left/right entries, including the comment lines directly
        # above them (they described the removed tables).
        container = getattr(sides, "value", None)
        body = getattr(container, "body", None)
        if body is not None:
            for leaf in ("left", "right"):
                index = next((i for i, (k, _item) in enumerate(body)
                              if k is not None and str(k).strip() == leaf), None)
                if index is None:
                    continue
                start = index
                while start > 0 and type(body[start - 1][1]).__name__ == "Comment":
                    start -= 1
                del body[start:index + 1]
            _reindex(container)
        else:
            for leaf in ("left", "right"):
                if leaf in sides:
                    del sides[leaf]
        if parsed.legacy_shield:
            # Both sides grounded: shielded = true on the route, no switching keys.
            if "shielded" not in sides:
                sides.pop("mode", None)
                sides.pop("phase_deg", None)
                sides.pop("stagger", None)
            parents = _STUDY_ROUTE_TABLE[kind]
            node: Any = doc
            for part in parents:
                if part not in node:
                    node[part] = tomlkit.table()
                node = node[part]
            if isinstance(node, dict):
                current = node.get("shielded")
                if current is False:
                    raise PlanError(
                        f"{path}: route shielded = false conflicts with old [sides] "
                        "left/right both mode = \"shield\" (shielded = true)")
                node["shielded"] = True
        else:
            sides["mode"] = parsed.sides.mode
            sides["phase_deg"] = float(parsed.sides.phase_deg)
            sides["stagger"] = float(parsed.sides.stagger)
    removed = [entry.key for entry in obsolete
               if _delete_dotted_key(doc, entry.key)]
    updated = tomlkit.dumps(doc)
    # Validate the rewritten file before touching disk.
    from longhaul.optimize_spec import parse_problem
    from longhaul.solve_file import parse_solve
    from longhaul.sweep_spec import parse_sweep

    parsed_doc = tomllib.loads(updated)
    if kind == "solve":
        again = parse_solve(parsed_doc, path)
        if (legacy and parsed is not None and parsed.legacy_shield is not True
                and again.sides != parsed.sides):
            raise PlanError(f"{path}: rewrite did not preserve the symmetric sides")
    elif kind == "sweep":
        parse_sweep(parsed_doc, path)
    elif kind == "optimize":
        parse_problem(parsed_doc, path)
    else:
        raise PlanError(f"{path}: unknown study file kind {kind!r}")
    backup = _write_backup(path, original)
    _write_file(path, updated)
    changes = []
    if legacy:
        changes.append(f"rewrote old [sides] left/right form in {path}")
    if removed:
        changes.append(f"dropped no-longer-used option(s): {', '.join(removed)}")
    suffix = f" (backup {backup.name})" if backup is not None else ""
    return "; ".join(changes) + suffix

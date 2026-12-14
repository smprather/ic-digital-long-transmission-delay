"""Find and add options that a main config file does not have yet.

Every option in the registry gets inserted at the parser's own default, so
loading the file after an update gives the same Config as before. The registry
is explicit: only options listed in OPTIONS are ever added, and optional
feature tables are never introduced.
"""

import json
import os
import stat
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit import comment as toml_comment
from tomlkit import nl as toml_nl
from tomlkit.items import AoT, InlineTable, Table, Whitespace

from longhaul.config import load_config
from longhaul.errors import ConfigError


@dataclass(frozen=True)
class Option:
    key: str            # dotted, e.g. "execution.abort_on_failure"
    default: object     # a TOML-representable value equal to the parser's default
    comment: str        # one or more lines, without the leading "# "


OPTIONS: tuple[Option, ...] = (
    Option(
        "config.prompt_before_overwrite", False,
        "Ask before adding newly introduced options to this file. When false\n"
        "they are written at their defaults without asking."),
    Option(
        "execution.abort_on_failure", False,
        "Stop a sweep or optimize run at its first failure instead of\n"
        "finishing the rest; results so far are kept."),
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
        "solve.scan_start", "liberty",
        'Where the stage count search starts: "liberty" estimates it from the\n'
        'tables; "one" scans from N=1.'),
    Option(
        "solve.probe_window", 2,
        "Counts probed per round of the stage count search (at most half the\n"
        "workers)."),
    Option(
        "solve.tran_step_scale", 1.0,
        "Multiplies the automatic transient step (convergence tests change it)."),
    Option(
        "spice.simulator", "ngspice",
        'The transient simulator: "ngspice" or "spectre".'),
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


def _format_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    return repr(value)


def _backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _value_text(option: Option) -> str:
    return f"{option.key} = {_format_value(option.default)}"


def missing_options(path: Path) -> Missing:
    """The registry options the TOML file at `path` lacks, and whether it is writable."""
    path = Path(path)
    root = tomllib.loads(path.read_text(encoding="utf-8"))
    options = tuple(option for option in OPTIONS if not _has_key(root, option.key))
    return Missing(path, options, os.access(path, os.W_OK))


def updated_line(missing: Missing) -> str:
    n = len(missing.options)
    backup = _backup_path(missing.path).name
    return (f"updated {missing.path}: added {n} new option(s) at their defaults "
            f"(backup {backup})")


def uses_defaults(missing: Missing) -> str:
    lines = [(f"{missing.path} was not updated. This run uses the default value "
              f"for each missing option:")]
    lines += [f"  this run uses `{_value_text(option)}`" for option in missing.options]
    return "\n".join(lines)


def describe(missing: Missing, *, updated: bool) -> str:
    """The user-facing text for a missing-options check, shared by CLI and GUI."""
    if updated:
        lines = [updated_line(missing) + ":"]
        lines += [f"  `{_value_text(option)}`" for option in missing.options]
        return "\n".join(lines)
    lines = [(f"{missing.path} is not writable and was not updated. "
              f"This run uses the default value for each missing option:")]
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
        if table is None:
            _append_table(doc, parents, group)
        else:
            for option in group:
                _add_key(table, option)
    return tomlkit.dumps(doc)


def _write_backup(path: Path, original: str) -> None:
    try:
        _backup_path(path).write_text(original, encoding="utf-8")
    except OSError:
        pass  # a read-only directory still lets the writable file itself change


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
    path = Path(path)
    if not options:
        return
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable")
    original = path.read_text(encoding="utf-8")
    updated = _updated_text(original, options)
    if updated == original:
        return
    _write_backup(path, original)
    _write_file(path, updated)


def update_config_cli(path: Path) -> None:
    """Add missing options to the config used by a CLI command, reporting on stderr.

    A config that does not load is left alone so the load itself shows the
    existing error. Nothing is written when the file is complete, not writable
    or the user says no.
    """
    path = Path(path).expanduser().resolve()
    try:
        cfg = load_config(path)
    except ConfigError:
        return
    missing = missing_options(path)
    if not missing.options:
        return
    if not missing.writable:
        print(describe(missing, updated=False), file=sys.stderr)
        return
    if cfg.prompt_before_overwrite:
        if not sys.stdin.isatty():
            print(f"warning: {path} is missing {len(missing.options)} new option(s); "
                  f"this run uses their defaults (set [config] "
                  f"prompt_before_overwrite = false to add them).", file=sys.stderr)
            return
        answer = input(f"Add {len(missing.options)} new option(s) to {path} at their "
                       f"defaults? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print(uses_defaults(missing), file=sys.stderr)
            return
    try:
        apply_update(path, missing.options)
    except OSError:
        print(describe(missing, updated=False), file=sys.stderr)
        return
    print(updated_line(missing), file=sys.stderr)


def report_config_cli(path: Path) -> None:
    """Report the missing options for `longhaul check`; never writes."""
    path = Path(path).expanduser().resolve()
    try:
        load_config(path)
    except ConfigError:
        return
    missing = missing_options(path)
    if not missing.options:
        return
    print(f"{path}: missing {len(missing.options)} new option(s):", file=sys.stderr)
    for option in missing.options:
        print(f"  {_value_text(option)}", file=sys.stderr)
    print("  check never writes; the next solve, sweep, optimize or GUI run adds them "
          "at their defaults (asking first when [config] prompt_before_overwrite is "
          "true).", file=sys.stderr)


def _ask_update(parent: Any, path: Path, missing: Missing) -> bool:
    from PyQt6.QtWidgets import QMessageBox

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Update config")
    n = len(missing.options)
    box.setText(f"Add {n} new option{'s' if n != 1 else ''} to {path}?")
    box.setInformativeText("\n".join(
        f"{option.key} = {_format_value(option.default)}" for option in missing.options))
    update = box.addButton("Update", QMessageBox.ButtonRole.AcceptRole)
    not_now = box.addButton("Not now", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(not_now)
    box.exec()
    return box.clickedButton() is update


def update_config_gui(path: Path, parent: Any = None) -> str | None:
    """Check and update the config for a GUI open or reload on the GUI thread.

    Returns the status-bar message when options were added silently, else None.
    The loads that follow use the inserted defaults (or the existing file when
    not writable) either way.
    """
    path = Path(path).expanduser().resolve()
    try:
        cfg = load_config(path)
    except ConfigError:
        return None
    missing = missing_options(path)
    if not missing.options:
        return None
    from PyQt6.QtWidgets import QMessageBox  # lazy: the CLI never loads Qt

    if not missing.writable:
        QMessageBox.warning(parent, "Config not updated",
                            describe(missing, updated=False))
        return None
    if cfg.prompt_before_overwrite and not _ask_update(parent, path, missing):
        return None
    try:
        apply_update(path, missing.options)
    except OSError:
        QMessageBox.warning(parent, "Config not updated",
                            describe(missing, updated=False))
        return None
    return (f"updated {path}: {len(missing.options)} new options added "
            f"(backup {_backup_path(path).name})")

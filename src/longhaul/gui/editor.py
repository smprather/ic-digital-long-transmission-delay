"""Launch a file in the user's editor using standard POSIX environment variables.

Resolution order:
1. ``$VISUAL`` (if non-empty)
2. ``$EDITOR`` (if non-empty)
3. System default handler via ``QDesktopServices.openUrl``

Known terminal editors (``vim``, ``nvim``, ``nano``, etc.) are wrapped in
``$TERMINAL`` or the first installed terminal emulator so they work cleanly
when launched from the GUI.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices

_TERMINAL_EDITORS = frozenset({
    "ed",
    "emacs-nox",
    "ex",
    "helix",
    "hx",
    "jed",
    "joe",
    "kak",
    "less",
    "micro",
    "more",
    "most",
    "nano",
    "ne",
    "nvim",
    "pico",
    "vi",
    "vim",
})

_TERMINALS: tuple[tuple[str, str], ...] = (
    ("x-terminal-emulator", "-e"),
    ("alacritty", "-e"),
    ("kitty", "-e"),
    ("wezterm", "start"),
    ("ghostty", "-e"),
    ("foot", "--"),
    ("konsole", "-e"),
    ("gnome-terminal", "--"),
    ("xfce4-terminal", "--"),
    ("xterm", "-e"),
)


def _needs_terminal(cmd: list[str], env: Mapping[str, str]) -> bool:
    name = Path(cmd[0]).name.lower()
    if name in _TERMINAL_EDITORS:
        return True
    if name == "emacs":
        if any(arg in ("-nw", "--no-window-system") for arg in cmd[1:]):
            return True
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            return True
    return False


def _terminal_prefix(env: Mapping[str, str]) -> list[str] | None:
    configured = (env.get("TERMINAL") or "").strip()
    if configured:
        try:
            parts = shlex.split(configured)
        except ValueError:
            parts = []
        if parts and shutil.which(parts[0]):
            name = Path(parts[0]).name.lower()
            flag = next((f for term, f in _TERMINALS if term == name), "-e")
            if flag == "start":
                return [*parts, "start", "--"]
            return [*parts, flag]
    for term, flag in _TERMINALS:
        exe = shutil.which(term)
        if exe:
            if flag == "start":
                return [exe, "start", "--"]
            return [exe, flag]
    return None


def resolve_editor_command(
    path: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str] | None, str | None]:
    """Return ``(argv, error)`` for ``$VISUAL`` / ``$EDITOR``.

    When neither variable is set, returns ``(None, None)`` so the caller can
    fall back to the OS default handler.
    """
    environ = os.environ if env is None else env
    raw = (environ.get("VISUAL") or "").strip() or (environ.get("EDITOR") or "").strip()
    if not raw:
        return None, None
    try:
        cmd = shlex.split(raw)
    except ValueError as exc:
        return None, f"invalid editor command {raw!r}: {exc}"
    if not cmd:
        return None, None
    target = str(path)
    if _needs_terminal(cmd, environ):
        prefix = _terminal_prefix(environ)
        if prefix is None:
            return None, (
                f"editor {raw!r} requires a terminal, but $TERMINAL is unset "
                "and no supported terminal emulator was found"
            )
        return [*prefix, *cmd, target], None
    return [*cmd, target], None


def editor_tooltip(kind: str, env: Mapping[str, str] | None = None) -> str:
    """Short tooltip naming which editor will be used."""
    environ = os.environ if env is None else env
    raw = (environ.get("VISUAL") or "").strip() or (environ.get("EDITOR") or "").strip()
    if raw:
        return f"Open {kind} in {raw} ($VISUAL / $EDITOR)"
    return f"Open {kind} in system default editor (set $VISUAL or $EDITOR to customize)"


def open_in_editor(
    path: Path,
    *,
    env: Mapping[str, str] | None = None,
    popen=subprocess.Popen,
    open_url=QDesktopServices.openUrl,
) -> tuple[bool, str]:
    """Open ``path`` in ``$VISUAL`` / ``$EDITOR`` or the OS default handler.

    Returns ``(ok, error_message)``.
    """
    target = Path(path)
    if not target.is_file():
        return False, f"file does not exist: {target}"
    cmd, error = resolve_editor_command(target, env=env)
    if error is not None:
        return False, error
    if cmd is not None:
        try:
            popen(
                cmd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return False, f"could not launch editor {cmd[0]!r}: {exc}"
        return True, ""
    if open_url(QUrl.fromLocalFile(str(target.resolve()))):
        return True, ""
    return False, f"could not open {target} with the system default editor"


def open_temp_in_editor(
    text: str,
    filename: str,
    *,
    env: Mapping[str, str] | None = None,
    popen=subprocess.Popen,
    open_url=QDesktopServices.openUrl,
) -> tuple[bool, str, Path | None]:
    """Write ``text`` to a temp file named ``filename`` and open it in the editor."""
    try:
        directory = Path(tempfile.mkdtemp(prefix="longhaul-netlist-"))
        target = directory / Path(filename).name
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    except OSError as exc:
        return False, f"could not write temporary netlist: {exc}", None
    ok, error = open_in_editor(target, env=env, popen=popen, open_url=open_url)
    return ok, error, target

"""Keep the GUI off the desktop session: no session D-Bus, no desktop theme.

By default Qt on Linux talks to the session D-Bus from the moment the
QApplication exists. It asks xdg-desktop-portal for its version and subscribes
to the desktop's setting changes for the theme. It looks up the accessibility
bus and opens a second connection to it (AT-SPI). The theme plugin it picks
from the desktop can add more: gtk3 on GNOME starts GTK, which opens its own
connections. The GUI needs none of this. Its look is fixed (theme.py), its
dialogs are Qt's own (AA_DontUseNativeDialogs), and on farm VMs a slow, broken
or missing session bus costs only startup time and console warnings.

Qt has no single switch for all of this, so the switch is libdbus's own: a bus
address it cannot connect to makes every Qt D-Bus client fail at once and
quietly. Qt's desktop integration then takes its built-in fallbacks: no
portal, no settings watch, no accessibility bridge. The child processes the
GUI starts (simulators, bsub) inherit the dead address; none of them uses the
bus.

The desktop theme goes with it. setDesktopSettingsAware(False) narrows Qt's
theme search to its generic Unix theme. That theme reads nothing from the
desktop and uses no D-Bus; the fonts come from theme.py's fallback chains.
QT_QPA_PLATFORMTHEME is dropped because Qt would try it before that search, and
it can name a plugin the wheel does not carry.
"""

import os
import shutil
import subprocess
import sys
import webbrowser
from collections.abc import Mapping, MutableMapping
from pathlib import Path

# libdbus rejects the "disabled" transport, so the connection fails at once
# without any fallback: no $XDG_RUNTIME_DIR/bus, no X11 autolaunch.
NO_BUS = "disabled:"
# Saved before isolate_from_desktop() overwrites DBUS_SESSION_BUS_ADDRESS so an
# explicit user action (launching a saved HTML report in the desktop browser)
# can hand the real desktop bus back to xdg-open without touching this process.
_ORIGINAL_DBUS_ADDRESS: str | None = None
_DBUS_WAS_SET: bool = False
# Exact harmless Qt warnings suppressed on stderr (all other Qt messages,
# including other qt.qpa.wayland warnings, pass through unchanged).
_SUPPRESSED_QT_WARNINGS = frozenset({
    ("qt.qpa.wayland", "There are no outputs - creating placeholder screen"),
})
_PREV_QT_HANDLER = None


def is_remote_display(environ: Mapping[str, str] = os.environ) -> bool:
    """Whether the GUI is drawing to a remote X11/forwarded display.

    `LONGHAUL_REMOTE_DISPLAY=1` (or `0`) overrides detection explicitly.
    Otherwise SSH sessions (`SSH_CONNECTION` / `SSH_CLIENT`) and TCP X11
    `DISPLAY` values with a host before `:` (e.g. `localhost:10.0`,
    `vm:0.0`) count as remote; Unix-socket displays (`:0`) are local.
    """
    override = environ.get("LONGHAUL_REMOTE_DISPLAY", "").strip().lower()
    if override in ("1", "true", "yes"):
        return True
    if override in ("0", "false", "no"):
        return False
    if environ.get("SSH_CONNECTION") or environ.get("SSH_CLIENT"):
        return True
    display = environ.get("DISPLAY", "").strip()
    if ":" in display:
        host = display.split(":", 1)[0]
        if host:
            return True
    return False


def sync_display() -> None:
    """Wait for the X11 server to finish pending paints on xcb platforms.

    On a fast compute host drawing to a slow remote desktop VM, X11 draw
    requests are asynchronous: without a round-trip sync after a live
    table/plot rebuild, frames pile up in the X server queue and starve
    the remote desktop's input events. Calling `sync()` on `xcb` provides
    backpressure and lets adaptive refresh timers measure actual display
    cost. On `offscreen` and non-xcb platforms this is a no-op.
    """
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None and app.platformName() == "xcb":
        app.sync()


def isolate_from_desktop(environ: MutableMapping[str, str] = os.environ) -> None:
    """Cut the GUI off the session bus and the desktop theme. Call it before
    the QApplication exists: Qt reads all of this while constructing it."""
    global _ORIGINAL_DBUS_ADDRESS, _DBUS_WAS_SET
    from PyQt6.QtGui import QGuiApplication

    if environ is os.environ and not _DBUS_WAS_SET:
        prior = environ.get("DBUS_SESSION_BUS_ADDRESS")
        if prior and prior != NO_BUS:
            _ORIGINAL_DBUS_ADDRESS = prior
        _DBUS_WAS_SET = True
    environ["DBUS_SESSION_BUS_ADDRESS"] = NO_BUS
    # Set, it would send Qt's accessibility bridge straight to that bus.
    environ.pop("AT_SPI_BUS_ADDRESS", None)
    environ.pop("QT_QPA_PLATFORMTHEME", None)
    QGuiApplication.setDesktopSettingsAware(False)
    if environ is os.environ:
        install_qt_message_filter()


def _qt_message_filter(msg_type, context, message: str) -> None:
    from PyQt6.QtCore import QtMsgType, qFormatLogMessage

    if (msg_type == QtMsgType.QtWarningMsg
            and (getattr(context, "category", None), message.strip())
            in _SUPPRESSED_QT_WARNINGS):
        return
    if _PREV_QT_HANDLER is not None:
        _PREV_QT_HANDLER(msg_type, context, message)
        return
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.write(f"{qFormatLogMessage(msg_type, context, message)}\n")
        stream.flush()
    except (OSError, ValueError):
        pass


def install_qt_message_filter() -> None:
    """Suppress known-harmless Qt compositor warnings while keeping all other
    Qt diagnostics intact (forwarding to any previously installed handler)."""
    global _PREV_QT_HANDLER
    from PyQt6.QtCore import qInstallMessageHandler

    prev = qInstallMessageHandler(_qt_message_filter)
    if prev is _qt_message_filter:
        # Already installed: keep the saved outer handler instead of recursing.
        return
    _PREV_QT_HANDLER = prev


def _desktop_launch_env(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    """Environment for an explicit desktop opener subprocess (e.g. xdg-open).

    Restores the original DBUS_SESSION_BUS_ADDRESS (or removes NO_BUS) so
    desktop file openers like gio/kde-open can open a tab in an existing browser.
    """
    env = dict(environ)
    if env.get("DBUS_SESSION_BUS_ADDRESS") == NO_BUS:
        if _ORIGINAL_DBUS_ADDRESS:
            env["DBUS_SESSION_BUS_ADDRESS"] = _ORIGINAL_DBUS_ADDRESS
        else:
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    return env


def open_with_desktop_handler(path: Path | str) -> bool:
    """Open a local file (HTML, SVG, PNG, …) with the desktop's default opener.

    Uses `xdg-open` on Linux (`open` on macOS, `os.startfile` on Windows) with
    the pre-isolation D-Bus address restored for that detached subprocess, and
    falls back to `webbrowser.open_new_tab` when no desktop opener is available.
    Returns True when a launcher started successfully, False otherwise.
    Never blocks the GUI event loop.
    """
    resolved = Path(path).expanduser().resolve()
    uri = resolved.as_uri()
    target = uri if resolved.suffix.lower() in (".html", ".htm") else str(resolved)
    env = _desktop_launch_env()
    try:
        if sys.platform.startswith("linux"):
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen(
                    [opener, target],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
        elif sys.platform == "darwin":
            opener = shutil.which("open")
            if opener:
                subprocess.Popen(
                    [opener, str(resolved)],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
        elif sys.platform == "win32":
            os.startfile(str(resolved))  # type: ignore[attr-defined]
            return True
    except OSError:
        pass
    try:
        return bool(webbrowser.open_new_tab(uri))
    except Exception:  # noqa: BLE001
        return False


def open_in_desktop_browser(path: Path | str) -> bool:
    """Open a local HTML file with the desktop's default HTML/browser handler."""
    return open_with_desktop_handler(path)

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
from collections.abc import Mapping, MutableMapping

# libdbus rejects the "disabled" transport, so the connection fails at once
# without any fallback: no $XDG_RUNTIME_DIR/bus, no X11 autolaunch.
NO_BUS = "disabled:"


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
    from PyQt6.QtGui import QGuiApplication

    environ["DBUS_SESSION_BUS_ADDRESS"] = NO_BUS
    # Set, it would send Qt's accessibility bridge straight to that bus.
    environ.pop("AT_SPI_BUS_ADDRESS", None)
    environ.pop("QT_QPA_PLATFORMTHEME", None)
    QGuiApplication.setDesktopSettingsAware(False)

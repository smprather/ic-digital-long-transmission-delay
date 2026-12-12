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
from collections.abc import MutableMapping

# libdbus rejects the "disabled" transport, so the connection fails at once
# without any fallback: no $XDG_RUNTIME_DIR/bus, no X11 autolaunch.
NO_BUS = "disabled:"


def isolate_from_desktop(environ: MutableMapping[str, str] = os.environ) -> None:
    """Cut the GUI off the session bus and the desktop theme. Call it before
    the QApplication exists: Qt reads all of this while constructing it."""
    from PyQt6.QtGui import QGuiApplication

    environ["DBUS_SESSION_BUS_ADDRESS"] = NO_BUS
    # Set, it would send Qt's accessibility bridge straight to that bus.
    environ.pop("AT_SPI_BUS_ADDRESS", None)
    environ.pop("QT_QPA_PLATFORMTHEME", None)
    QGuiApplication.setDesktopSettingsAware(False)

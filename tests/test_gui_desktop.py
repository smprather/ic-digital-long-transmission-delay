"""The GUI stays off the session D-Bus, ignores the desktop theme, and picks its
fonts from fixed fallback chains."""

import json
import os
import subprocess
import sys
import textwrap

import pytest

from longhaul.gui.desktop import NO_BUS
from longhaul.gui.theme import MONO_FONTS, UI_FONTS, UI_POINT_SIZE


@pytest.fixture(scope="module")
def started(tmp_path_factory):
    """`demo --gui` through the real entry point, up to the event loop. A subprocess,
    because desktop awareness is process-wide and must precede the QApplication."""
    code = textwrap.dedent("""
        import json, os
        from PyQt6.QtDBus import QDBusConnection
        from PyQt6.QtGui import QGuiApplication
        from PyQt6.QtWidgets import QApplication
        from longhaul import cli
        from longhaul.gui.route_diagram import RouteDiagramWidget

        def report(*_app):
            font = QApplication.font()
            print(json.dumps({
                "bus_address": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
                "at_spi_address": os.environ.get("AT_SPI_BUS_ADDRESS"),
                "platform_theme": os.environ.get("QT_QPA_PLATFORMTHEME"),
                "desktop_aware": QGuiApplication.desktopSettingsAware(),
                "bus_connected": QDBusConnection.sessionBus().isConnected(),
                "ui_families": font.families(), "ui_points": font.pointSizeF(),
                "mono_families": RouteDiagramWidget()._name_font(1.0).families(),
            }))
            return 0

        QApplication.exec = report
        raise SystemExit(cli.main(["demo", "--gui"]))
        """)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QPA_PLATFORMTHEME": "gtk3",
           "AT_SPI_BUS_ADDRESS": "unix:path=/nonexistent",
           "LONGHAUL_ROOT": str(tmp_path_factory.mktemp("gui-desktop-root"))}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            env=env, timeout=120, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_gui_starts_with_no_session_bus_and_no_desktop_theme(started):
    assert started["bus_address"] == NO_BUS
    assert started["at_spi_address"] is None
    assert started["platform_theme"] is None
    assert started["desktop_aware"] is False
    assert started["bus_connected"] is False


def test_the_gui_fonts_are_fallback_chains(started):
    assert started["ui_families"] == list(UI_FONTS)
    assert started["ui_points"] == UI_POINT_SIZE
    assert started["mono_families"] == list(MONO_FONTS)

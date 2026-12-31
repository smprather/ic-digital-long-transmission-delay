"""The GUI stays off the session D-Bus, ignores the desktop theme, and resolves
its fonts from the bundled Noto families (plus DejaVu glyph fallback)."""

import json
import os
import subprocess
import sys
import textwrap

import pytest

from longhaul.gui.desktop import NO_BUS
from longhaul.gui.theme import MONO_FONTS, UI_FONTS, UI_POINT_SIZE

_EMPTY_FONTCONFIG = (
    '<?xml version="1.0"?>'
    '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">'
    "<fontconfig></fontconfig>"
)


@pytest.fixture(scope="module")
def started(tmp_path_factory):
    """`demo --gui` through the real entry point, up to the event loop. A subprocess,
    because desktop awareness and fontconfig are process-wide and must precede QApplication."""
    fc_conf = tmp_path_factory.mktemp("fontconfig") / "fonts.conf"
    fc_conf.write_text(_EMPTY_FONTCONFIG)
    code = textwrap.dedent("""
        import json, os
        from PyQt6.QtDBus import QDBusConnection
        from PyQt6.QtGui import QFont, QFontDatabase, QFontInfo, QGuiApplication
        from PyQt6.QtWidgets import QApplication
        from longhaul import cli
        from longhaul.gui.route_diagram import RouteDiagramWidget
        from longhaul.gui.session import GuiSession
        from longhaul.gui.theme import mono_font

        # The launch is stopped at the event loop; do not let the background
        # load resolve real tool identities in this font/desktop test.
        GuiSession.load = lambda self, progress=None, cancel=None: None

        def report(*_app):
            font = QApplication.font()
            semibold = QFont(font)
            semibold.setWeight(QFont.Weight(600))
            bold = QFont(font)
            bold.setBold(True)
            diagram_mono = RouteDiagramWidget()._name_font(1.0)
            netlist_mono = mono_font()
            print(json.dumps({
                "bus_address": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
                "at_spi_address": os.environ.get("AT_SPI_BUS_ADDRESS"),
                "platform_theme": os.environ.get("QT_QPA_PLATFORMTHEME"),
                "desktop_aware": QGuiApplication.desktopSettingsAware(),
                "bus_connected": QDBusConnection.sessionBus().isConnected(),
                "ui_families": font.families(), "ui_points": font.pointSizeF(),
                "ui_resolved": QFontInfo(font).family(),
                "semibold_style": QFontInfo(semibold).styleName(),
                "bold_style": QFontInfo(bold).styleName(),
                "mono_families": diagram_mono.families(),
                "mono_resolved": QFontInfo(diagram_mono).family(),
                "netlist_mono_resolved": QFontInfo(netlist_mono).family(),
                "dejavu_available": "DejaVu Sans" in QFontDatabase.families(),
            }))
            return 0

        QApplication.exec = report
        raise SystemExit(cli.main(["demo", "--gui"]))
        """)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QPA_PLATFORMTHEME": "gtk3",
           "AT_SPI_BUS_ADDRESS": "unix:path=/nonexistent",
           "FONTCONFIG_FILE": str(fc_conf),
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


def test_the_gui_fonts_resolve_from_bundled_fonts(started):
    assert started["ui_families"] == list(UI_FONTS)
    assert started["ui_points"] == UI_POINT_SIZE
    assert started["ui_resolved"] == "Noto Sans"
    assert started["semibold_style"] == "Medium"
    assert started["bold_style"] == "Bold"
    assert started["mono_families"] == list(MONO_FONTS)
    assert started["mono_resolved"] == "Noto Sans Mono"
    assert started["netlist_mono_resolved"] == "Noto Sans Mono"
    assert started["dejavu_available"] is True


def test_schematic_golden_matches_under_empty_fontconfig(tmp_path):
    fc_conf = tmp_path / "fonts.conf"
    fc_conf.write_text(_EMPTY_FONTCONFIG)
    code = textwrap.dedent("""
        from pathlib import Path
        import numpy as np
        from PyQt6.QtGui import QImage
        from PyQt6.QtWidgets import QApplication
        from longhaul.catalog import build_catalog
        from longhaul.config import load_config
        from longhaul.gui.route_diagram import RouteDiagramData, render_schematic_image
        from longhaul.liberty import load_libraries
        from longhaul.magic_rules import read_magic_rules
        from longhaul.techlef import read_tech_lef
        from types import SimpleNamespace
        from tests.conftest import DEMO_CONFIG
        from tests.test_route_diagram import GOLDEN, make_result

        app = QApplication([])
        cfg = load_config(DEMO_CONFIG)
        libs, pvt, th = load_libraries(cfg)
        pdk = SimpleNamespace(
            cfg=cfg, pvt=pvt, th=th,
            catalog=build_catalog(cfg, libs),
            stack=read_tech_lef(cfg.lef_files[0]),
            rules=read_magic_rules(cfg.magic_tech, cfg.magic_style),
        )
        result = make_result(pdk, 12, end_kind="end_load",
                             end_cell="sg13cmos5l_buf_4", length_um=5000.0)
        data = RouteDiagramData.from_result(pdk, result)
        image, _ = render_schematic_image(data)
        golden = QImage(str(GOLDEN))
        assert (golden.width(), golden.height()) == (image.width(), image.height())
        a = image.convertToFormat(QImage.Format.Format_RGB888)
        b = golden.convertToFormat(QImage.Format.Format_RGB888)
        arr_a = np.frombuffer(a.bits().asstring(a.sizeInBytes()), dtype=np.uint8).reshape(a.height(), a.bytesPerLine())[:, :a.width() * 3]
        arr_b = np.frombuffer(b.bits().asstring(b.sizeInBytes()), dtype=np.uint8).reshape(b.height(), b.bytesPerLine())[:, :b.width() * 3]
        differing = float((np.abs(arr_a.astype(int) - arr_b.astype(int)).reshape(-1, 3).max(axis=1) > 0).mean())
        assert differing <= 0.002, f"{differing:.4%}"
    """)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen",
           "FONTCONFIG_FILE": str(fc_conf),
           "PYTHONPATH": f"{os.getcwd()}/tests:{os.getcwd()}",
           "LONGHAUL_ROOT": str(tmp_path / "root")}
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=env, timeout=120, check=False)
    assert res.returncode == 0, res.stdout + res.stderr


def test_qt_message_filter_suppresses_only_placeholder_screen_warning():
    from types import SimpleNamespace

    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

    from longhaul.gui import desktop

    forwarded = []

    def outer(msg_type, context, message):
        forwarded.append((msg_type, context.category, message))

    saved_prev = desktop._PREV_QT_HANDLER
    prev_qt = qInstallMessageHandler(outer)
    try:
        desktop.install_qt_message_filter()
        # Re-installing is idempotent and must not recurse into itself.
        desktop.install_qt_message_filter()

        wayland_ctx = SimpleNamespace(category="qt.qpa.wayland")
        other_ctx = SimpleNamespace(category="qt.qpa.xcb")
        placeholder = "There are no outputs - creating placeholder screen"

        desktop._qt_message_filter(QtMsgType.QtWarningMsg, wayland_ctx, placeholder)
        desktop._qt_message_filter(
            QtMsgType.QtWarningMsg, wayland_ctx, "Wayland connection lost")
        desktop._qt_message_filter(QtMsgType.QtCriticalMsg, wayland_ctx, placeholder)
        desktop._qt_message_filter(QtMsgType.QtWarningMsg, other_ctx, placeholder)

        assert forwarded == [
            (QtMsgType.QtWarningMsg, "qt.qpa.wayland", "Wayland connection lost"),
            (QtMsgType.QtCriticalMsg, "qt.qpa.wayland", placeholder),
            (QtMsgType.QtWarningMsg, "qt.qpa.xcb", placeholder),
        ]
    finally:
        qInstallMessageHandler(prev_qt)
        desktop._PREV_QT_HANDLER = saved_prev


def test_qt_message_filter_writes_default_stderr_when_no_outer_handler(capsys):
    from types import SimpleNamespace

    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler, qWarning

    from longhaul.gui import desktop

    saved_prev = desktop._PREV_QT_HANDLER
    prev_qt = qInstallMessageHandler(None)
    try:
        desktop.install_qt_message_filter()
        wayland_ctx = SimpleNamespace(category="qt.qpa.wayland")
        desktop._qt_message_filter(
            QtMsgType.QtWarningMsg, wayland_ctx,
            "There are no outputs - creating placeholder screen")
        assert capsys.readouterr().err == ""
        qWarning("other warning")
        assert "other warning" in capsys.readouterr().err
    finally:
        qInstallMessageHandler(prev_qt)
        desktop._PREV_QT_HANDLER = saved_prev

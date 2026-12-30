"""Application and taskbar icon tests."""

from __future__ import annotations

from helpers import canned, fake_tech, keep_alive
from PyQt6.QtCore import QSize
from PyQt6.QtWidgets import QApplication

from longhaul.gui.icon import ICON_PATH, ICON_SIZES, app_icon, install_app_icon
from longhaul.gui.loading import LoadingWindow
from longhaul.gui.main_window import MainWindow


def test_app_icon_renders_all_standard_sizes(qtbot):
    assert ICON_PATH.is_file()
    icon = app_icon()
    assert not icon.isNull()
    available = {(s.width(), s.height()) for s in icon.availableSizes()}
    for size in ICON_SIZES:
        assert (size, size) in available
        pixmap = icon.pixmap(QSize(size, size))
        assert not pixmap.isNull()
        assert pixmap.width() == size and pixmap.height() == size
        img = pixmap.toImage()
        # Center of badge is visibly painted (not transparent)
        assert img.pixelColor(size // 2, size // 2).alpha() > 0


def test_install_app_icon_and_windows_carry_icon(qtbot, pdk, tmp_path):
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    icon = install_app_icon(app)
    assert not icon.isNull()
    assert not app.windowIcon().isNull()
    assert app.desktopFileName() == "longhaul"

    loader = LoadingWindow("Loading test")
    qtbot.addWidget(loader)
    assert not loader.windowIcon().isNull()

    tech = fake_tech(pdk, tmp_path)
    win = MainWindow(tech, solve_fn=lambda t, r, m, **k: canned(r, m, "met"),
                     debounce_ms=600000)
    qtbot.addWidget(keep_alive(win))
    assert not win.windowIcon().isNull()

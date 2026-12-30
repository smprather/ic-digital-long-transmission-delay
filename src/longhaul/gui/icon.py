"""Application / taskbar icon rendered from the bundled Longhaul SVG badge."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon, QImage, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QApplication

ICON_PATH = Path(__file__).parent / "assets" / "longhaul-icon.svg"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)

_CACHED_ICON: QIcon | None = None


def app_icon() -> QIcon:
    """Return a multi-resolution `QIcon` for the Longhaul GUI.

    Rendering explicit pixmap sizes ensures Wayland (`xdg_toplevel_icon_v1`),
    X11 (`_NET_WM_ICON`), Windows, and macOS taskbars all receive crisp
    bitmaps rather than falling back to a generic desktop icon.
    """
    global _CACHED_ICON
    if _CACHED_ICON is not None and not _CACHED_ICON.isNull():
        return _CACHED_ICON
    icon = QIcon()
    if ICON_PATH.is_file():
        renderer = QSvgRenderer(str(ICON_PATH))
        if renderer.isValid():
            for size in ICON_SIZES:
                image = QImage(size, size, QImage.Format.Format_ARGB32)
                image.fill(Qt.GlobalColor.transparent)
                painter = QPainter(image)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                renderer.render(painter)
                painter.end()
                icon.addPixmap(QPixmap.fromImage(image))
    _CACHED_ICON = icon
    return icon


def install_app_icon(app: QApplication) -> QIcon:
    """Register Longhaul's desktop identity and multi-size window/taskbar icon."""
    icon = app_icon()
    app.setApplicationName("longhaul")
    app.setApplicationDisplayName("Longhaul")
    app.setDesktopFileName("longhaul")
    if not icon.isNull():
        app.setWindowIcon(icon)
    return icon

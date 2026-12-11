"""PyQt6 GUI.

Importing it loads libxcb-cursor.so.0 (see xcb.py), so anything that imports
the GUI before it creates its QApplication starts on RHEL 8 without EPEL.
"""

from longhaul.gui.xcb import preload_xcb_cursor

XCB_CURSOR = preload_xcb_cursor()  # "system", "bundled" or None


def show_startup_error(message: str) -> None:
    """Show a startup failure in a modal dialog. Needs a QApplication."""
    from PyQt6.QtWidgets import QMessageBox

    QMessageBox.critical(None, "longhaul", message)

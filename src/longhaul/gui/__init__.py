"""PyQt6 GUI."""


def show_startup_error(message: str) -> None:
    """Show a startup failure in a modal dialog. Needs a QApplication."""
    from PyQt6.QtWidgets import QMessageBox

    QMessageBox.critical(None, "longhaul", message)

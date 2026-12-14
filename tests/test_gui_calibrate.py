"""The calibrate menu, dialog and job mode, with a fake calibrate_fn."""

import threading
import time
from types import SimpleNamespace

import pytest
from helpers import FakeWireRCBackend, fake_solve, keep_alive
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication

from longhaul.calibrate import (
    DriveCalibration,
    PiCalibration,
    PiStep,
    smallest_cell_width_um,
)
from longhaul.errors import Cancelled
from longhaul.gui.jobs import CALIBRATE, SOLVE
from longhaul.gui.main_window import MainWindow


@pytest.fixture
def gui_tech(pdk):
    return SimpleNamespace(cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack,
                           pvt=pdk.pvt, th=pdk.th, workers=2,
                           wire_rc_backend=FakeWireRCBackend())


def canned_calibration(drive=4, answer=3):
    return PiCalibration(
        target_pct=1.0, golden_um=2.5, golden_count=100,
        drives=(DriveCalibration(
            drive=drive, golden_delay_rise_s=2e-9, golden_delay_fall_s=1.6e-9,
            golden_tran_rise_s=(0.3e-9,), golden_tran_fall_s=(0.3e-9,),
            steps=(PiStep(1, 6.0, 6.0, False), PiStep(3, 0.5, 0.25, True)),
            answer=answer),),
        answer=answer)


def instant_calibrate(tech, route, max_tran_ns, *, target_pct, golden_um,
                      cancel=None, progress=None):
    if progress is not None:
        progress(PiStep(1, 6.0, 6.0, False), route.drive)
        progress(PiStep(3, 0.5, 0.25, True), route.drive)
    return canned_calibration(route.drive)


def make_window(qtbot, tech, calibrate_fn=instant_calibrate, solve_fn=fake_solve):
    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=0,
                   calibrate_fn=calibrate_fn)
    qtbot.addWidget(keep_alive(w))
    return w


def _menu_texts(menu):
    return [a.text() for a in menu.actions() if not a.isSeparator()]


def test_menu_bar_offers_file_tools_and_help(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech)
    menus = {a.text(): a.menu() for a in w.menuBar().actions() if a.menu() is not None}
    assert list(menus) == ["File", "Tools", "Help"]
    assert _menu_texts(menus["File"]) == ["Load solve…", "Save solve…",
                                          "Reload config", "Quit"]
    assert _menu_texts(menus["Tools"]) == ["Calibrate π segments…"]
    assert _menu_texts(menus["Help"]) == ["About longhaul"]


def test_dialog_is_modeless_reused_and_prefilled(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech)
    dialog = w.open_calibrate_dialog()
    assert not dialog.isModal()
    assert dialog.isVisible()
    assert w.open_calibrate_dialog() is dialog
    smallest = min(gui_tech.catalog.cells.values(), key=lambda c: c.width_um)
    assert dialog.golden_spin.value() == pytest.approx(
        smallest_cell_width_um(gui_tech.catalog))
    assert smallest.name in dialog.golden_hint.text()
    assert dialog.target_spin.value() == 1.0


def test_start_runs_and_fills_the_table(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech)
    dialog = w.open_calibrate_dialog()
    qtbot.mouseClick(dialog.start_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "pi_per_span = 3" in dialog.answer_label.text())
    assert dialog.table.rowCount() == 2
    assert dialog.table.item(0, 0).text() == "4"
    assert dialog.table.item(0, 1).text() == "1"
    assert dialog.table.item(1, 4).text() == "yes"
    assert dialog.apply_button.isEnabled()
    assert dialog.copy_button.isEnabled()
    assert w.jobs.job(CALIBRATE) is None  # slot released


def _blocking_calibrate(release, started):
    def fake(tech, route, max_tran_ns, *, target_pct, golden_um,
             cancel=None, progress=None):
        started.set()
        while not release.is_set():
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            time.sleep(0.01)
        return canned_calibration(route.drive)

    return fake


def test_cancel_stops_the_calibration_and_releases_the_slot(qtbot, gui_tech):
    release = threading.Event()
    started = threading.Event()
    w = make_window(qtbot, gui_tech,
                    calibrate_fn=_blocking_calibrate(release, started))
    dialog = w.open_calibrate_dialog()
    qtbot.mouseClick(dialog.start_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: started.is_set())
    assert w.jobs.job(CALIBRATE) is not None
    qtbot.mouseClick(dialog.cancel_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: w.jobs.job(CALIBRATE) is None)
    assert "Cancelled" in dialog.answer_label.text()
    assert dialog.start_button.isEnabled()


def test_a_solve_runs_alongside_a_calibration(qtbot, gui_tech):
    release_cal = threading.Event()
    started_cal = threading.Event()
    release_solve = threading.Event()
    started_solve = threading.Event()

    def blocking_solve(tech, route, max_tran_ns, cancel=None, progress=None):
        started_solve.set()
        while not release_solve.is_set():
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            time.sleep(0.01)
        return fake_solve(tech, route, max_tran_ns, cancel=cancel)

    w = make_window(qtbot, gui_tech, solve_fn=blocking_solve,
                    calibrate_fn=_blocking_calibrate(release_cal, started_cal))
    dialog = w.open_calibrate_dialog()
    qtbot.mouseClick(dialog.start_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: started_cal.is_set())
    w.length_edit.setText("4000")
    qtbot.waitUntil(lambda: started_solve.is_set())
    assert w.jobs.job(CALIBRATE) is not None
    assert w.jobs.job(SOLVE) is not None
    release_cal.set()
    release_solve.set()
    qtbot.waitUntil(lambda: w.jobs.job(CALIBRATE) is None
                    and w.jobs.job(SOLVE) is None)


def test_apply_sets_pi_per_span_everywhere_and_resolves(qtbot, gui_tech):
    seen = []

    def recording_solve(tech, route, max_tran_ns, cancel=None, progress=None):
        seen.append(tech.cfg.pi_per_span)
        return fake_solve(tech, route, max_tran_ns, cancel=cancel)

    w = make_window(qtbot, gui_tech, solve_fn=recording_solve)
    dialog = w.open_calibrate_dialog()
    qtbot.mouseClick(dialog.start_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "pi_per_span = 3" in dialog.answer_label.text())
    qtbot.mouseClick(dialog.apply_button, Qt.MouseButton.LeftButton)
    assert w.tech.cfg.pi_per_span == 3
    assert w.sweep_tab.tech.cfg.pi_per_span == 3
    assert w.optimize_tab.tech.cfg.pi_per_span == 3
    qtbot.waitUntil(lambda: seen and seen[-1] == 3)  # re-solve triggered


def test_copy_config_line_puts_the_line_on_the_clipboard(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech)
    dialog = w.open_calibrate_dialog()
    qtbot.mouseClick(dialog.start_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "pi_per_span = 3" in dialog.answer_label.text())
    qtbot.mouseClick(dialog.copy_button, Qt.MouseButton.LeftButton)
    clipboard = QGuiApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == "pi_per_span = 3"

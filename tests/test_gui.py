"""GUI tests: a fake solver keeps ngspice and Magic out of the unmarked ones."""

import dataclasses
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QLineEdit

from longhaul.config import Range
from longhaul.errors import ConfigError
from longhaul.gui.main_window import MainWindow
from longhaul.gui.widgets import ChoiceSlider, FloatSlider
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult, solve


@pytest.fixture
def gui_tech(pdk):
    return SimpleNamespace(cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack, pvt=pdk.pvt,
                           th=pdk.th)


def canned(route, max_tran_ns, status="met"):
    probe = ProbeResult(
        key="k", n_stages=3, stage_length_um=route.length_um / 3, delay_rise_s=1.2e-9,
        delay_fall_s=1.3e-9, tran_rise_s=(0.3e-9, 0.4e-9, 0.35e-9),
        tran_fall_s=(0.25e-9, 0.45e-9, 0.3e-9), run_dir=Path("."), seconds=0.1,
        ngspice_runs=2, cached=False)
    met = status == "met"
    return SolveResult(
        route=route, max_tran_s=max_tran_ns * 1e-9, status=status,
        n_stages=3 if met else None, probe=probe if met else None,
        best_n=None if met else 8, best_worst_tran_s=None if met else 0.9e-9,
        probe_keys=("k",), simulated=1, cached=0, ngspice_runs=2, seconds=0.1,
        cell_count=3 if met else None, cell_area_um2=10.0 if met else None,
        error="boom" if status == "failed" else None)


def make_fake(calls=None, status="met"):
    def fake(tech, route, max_tran_ns, cancel=None, progress=None):
        if calls is not None:
            calls.append(route)
        if progress:
            progress("probing")
        return canned(route, max_tran_ns, status)
    return fake


def fake_solve(tech, route, max_tran_ns, cancel=None, progress=None):
    return canned(route, max_tran_ns)


def window(qtbot, tech, solve_fn=fake_solve, debounce_ms=0):
    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=debounce_ms)
    qtbot.addWidget(w)
    return w


def test_builds_with_defaults(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    r = w.route()
    assert (r.family, r.drive, r.layer, r.ground_plane, r.over_layer) == (
        "buf", 4, "Metal4", "Metal3", "TopMetal1")
    assert w.windowTitle() == "Long-haul delay · sg13cmos5l_stdcell · SS 1.08 V 125.0 C"


def test_startup_solve_shows_result(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert "3 stages" in w.result_text()
    assert "stale" not in w.result_text()


def test_layer_change_moves_plane_and_over(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.layer_slider.setValue("Metal2")
    assert w.route().ground_plane == "Metal1" and w.route().over_layer == "TopMetal1"
    w.layer_slider.setValue("Metal1")
    assert w.route().ground_plane == "FOX"
    w.layer_slider.setValue("TopMetal1")
    assert w.route().over_layer == "none"


def test_drive_snaps_on_family_change(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.family_buttons["inv"].setChecked(True)
    r = w.route()
    assert r.family == "inv"
    assert r.drive in gui_tech.catalog.drives(r.vth, "inv")


def test_max_tran_range_follows_cell(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    r = w.route()
    cell = gui_tech.catalog.get(r.vth, r.family, r.drive)
    scale = gui_tech.th.time_unit_s * 1e9
    assert w.tran_slider.maximum() == pytest.approx(cell.max_slew * scale)
    assert w.max_tran_ns() == pytest.approx(gui_tech.cfg.default_max_tran_ns)


def test_max_box_reverts_and_clamps(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0), 2)
    qtbot.addWidget(s)
    s.setValue(8.0)
    box = s.findChild(QLineEdit, "max")
    box.setText("abc")
    box.editingFinished.emit()
    assert s.maximum() == 10.0
    box.setText("inf")
    box.editingFinished.emit()
    assert s.maximum() == 10.0 and box.text() == "10"
    s.setValue(5.0)
    assert s.value() == 5.0
    box.setText("0.5")
    box.editingFinished.emit()
    assert s.maximum() == 10.0
    box.setText("4")
    box.editingFinished.emit()
    assert (s.maximum(), s.value()) == (4.0, 4.0)


def test_choice_slider_keeps_value(qtbot):
    c = ChoiceSlider("Drive", ["1", "2", "4"])
    qtbot.addWidget(c)
    c.setValue("2")
    c.setChoices(["2", "4", "8"], keep="2")
    assert c.value() == "2"
    c.setChoices(["4", "8"], keep="2")
    assert c.value() == "4"


def test_change_triggers_solve_and_shows_result(qtbot, gui_tech):
    calls = []
    w = window(qtbot, gui_tech, make_fake(calls))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    w.last_result = None
    w.length_edit.setText("3000")
    w.length_edit.editingFinished.emit()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert calls[-1].length_um == 3000.0 and "stages" in w.result_text()


def test_wide_wire_disables_one_cut(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.width_slider.setValue(7.5)
    assert not w.cut_buttons[1].isEnabled() and w.route().via_cuts == 2


def test_bad_length_starts_no_solve(qtbot, gui_tech):
    calls = []
    w = window(qtbot, gui_tech, make_fake(calls))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    n = len(calls)
    w.length_edit.setText("")
    qtbot.waitUntil(lambda: "length" in w.status_text(), timeout=3000)
    assert len(calls) == n


def test_cannot_meet_and_failed_messages(qtbot, gui_tech):
    w = window(qtbot, gui_tech, make_fake(status="cannot_meet"))
    qtbot.waitUntil(lambda: "cannot meet" in w.status_text(), timeout=3000)
    assert "best 8 stages" in w.status_text()
    w2 = window(qtbot, gui_tech, make_fake(status="failed"))
    qtbot.waitUntil(lambda: "boom" in w2.status_text(), timeout=3000)


def test_exception_shows_in_status(qtbot, gui_tech):
    def broken(tech, route, max_tran_ns, cancel=None, progress=None):
        raise ConfigError("magic exploded")
    w = window(qtbot, gui_tech, broken)
    qtbot.waitUntil(lambda: w.status_text() == "error: magic exploded", timeout=3000)
    assert w.last_result is None


def test_cancelled_worker_does_not_update_result(qtbot, gui_tech):
    release = threading.Event()
    seen = []

    def slow(tech, route, max_tran_ns, cancel=None, progress=None):
        seen.append(route)
        if len(seen) == 1:
            release.wait(5)
        return canned(route, max_tran_ns)

    w = window(qtbot, gui_tech, slow)
    qtbot.waitUntil(lambda: len(seen) == 1, timeout=3000)
    w.length_edit.setText("1234")
    qtbot.waitUntil(lambda: len(seen) == 2, timeout=3000)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert w.last_result.route.length_um == 1234.0
    release.set()
    qtbot.waitUntil(lambda: not w._workers, timeout=3000)
    assert w.last_result.route.length_um == 1234.0


@pytest.mark.slow
def test_real_solve_in_gui(qtbot, tech):
    w = MainWindow(tech, debounce_ms=0)
    qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None and w.last_result.status == "met",
                    timeout=30000)
    assert "stages" in w.result_text()


def test_default_max_tran_above_one_ns(qtbot, gui_tech):
    cfg = dataclasses.replace(gui_tech.cfg, default_max_tran_ns=1.5)
    w = window(qtbot, SimpleNamespace(**{**vars(gui_tech), "cfg": cfg}))
    assert w.max_tran_ns() == 1.5


def test_infeasible_cuts_disable_all_and_block_solve(qtbot, gui_tech):
    cfg = dataclasses.replace(gui_tech.cfg, via_cut_choices=(1,), via_cuts_default=1)
    calls = []
    w = window(qtbot, SimpleNamespace(**{**vars(gui_tech), "cfg": cfg}), make_fake(calls))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    n = len(calls)
    w.width_slider.setValue(7.5)
    assert not w.cut_buttons[1].isEnabled()
    qtbot.waitUntil(lambda: w.status_text().startswith("via cuts:"), timeout=3000)
    assert "needs 2 cuts" in w.status_text() and "[1]" in w.status_text()
    assert len(calls) == n


def test_failed_status_links_log(qtbot, gui_tech):
    def failing(tech, route, max_tran_ns, cancel=None, progress=None):
        return dataclasses.replace(canned(route, max_tran_ns, "failed"),
                                   error_logs=("/tmp/a.log",))
    w = window(qtbot, gui_tech, failing)
    qtbot.waitUntil(lambda: "file://" in w.status_text(), timeout=3000)
    assert "boom" in w.status_text()


def test_startup_error_dialog(tmp_path, monkeypatch, capsys, qapp):
    import longhaul.gui
    from helpers import config_with_osdi
    from longhaul.cli import main

    shown = []
    monkeypatch.setattr(longhaul.gui, "show_startup_error", shown.append)
    cfg = config_with_osdi(tmp_path, "/nonexistent/x.osdi")
    assert main(["gui", "--config", str(cfg)]) == 2
    assert len(shown) == 1 and "nonexistent" in shown[0]
    assert capsys.readouterr().err.startswith("error:")

"""The Sweep tab: building, planning, saving and loading a sweep."""

import threading

import pytest
from helpers import canned_result, fake_solve, fake_sweep_solve, fake_tech, keep_alive
from matplotlib.backend_bases import MouseEvent
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog
from test_gui import make_fake

from longhaul.gui import sweep_tab as sweep_tab_module
from longhaul.gui.main_window import MainWindow
from longhaul.sweep_spec import Axis


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    return w


def test_the_window_has_solve_and_sweep_tabs(win):
    assert [win.main_tabs.tabText(i) for i in range(2)] == ["Solve", "Sweep"]


def test_opening_the_sweep_tab_copies_the_main_controls(win):
    win.length_edit.setText("3000")
    win.main_tabs.setCurrentIndex(1)
    fixed = win.sweep_tab.fixed_values()
    assert fixed["length_um"] == 3000.0 and fixed["max_tran_ns"] == win.max_tran_ns()


def test_copy_from_main_tab_refreshes_the_fixed_values(win):
    win.main_tabs.setCurrentIndex(1)
    win.length_edit.setText("4000")
    win.sweep_tab.copy_button.click()
    assert win.sweep_tab.fixed_values()["length_um"] == 4000.0


def configure(tab, max_points=6):
    tab.x_combo.setCurrentText("length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    tab.group_rows[0].param.setCurrentText("drive")
    tab.group_rows[0].values.setText("1, 4")
    tab.max_points.setValue(max_points)


def test_plan_shows_the_preview(win):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.plan_button.click()
    assert "6 routes" in win.sweep_tab.preview_label.text()


def test_a_bad_plan_shows_the_reason(win):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab, max_points=1)
    win.sweep_tab.plan_button.click()
    assert "curves" in win.sweep_tab.preview_label.text()


def test_a_bad_fixed_value_names_the_parameter(win):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    tab = win.sweep_tab
    row = next(r for r in range(tab.fixed_table.rowCount())
               if tab.fixed_table.item(r, 0).text() == "supply_pin_ohms")
    tab.fixed_table.item(row, 1).setText("lots")
    tab.plan_button.click()
    assert "supply_pin_ohms" in tab.preview_label.text()


def test_layer_rules_show_only_when_layer_varies(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.x_combo.setCurrentText("length_um")
    assert not tab.rules_row.isVisibleTo(tab)
    tab.group_rows[1].param.setCurrentText("layer")
    assert tab.rules_row.isVisibleTo(tab)


def test_save_and_load_round_trip(win, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    saved = tab.spec()
    tab.save_to(tmp_path / "s.toml")
    tab.max_points.setValue(99)
    tab.group_rows[0].param.setCurrentText("(none)")
    tab.load_from(tmp_path / "s.toml")
    assert tab.spec() == saved


def test_big_floats_keep_every_digit_in_the_fixed_table(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.set_fixed({"supply_pin_ohms": 1234567.0, "end_load": True})
    row = next(r for r in range(tab.fixed_table.rowCount())
               if tab.fixed_table.item(r, 0).text() == "supply_pin_ohms")
    assert tab.fixed_table.item(row, 1).text() == "1234567.0"
    assert tab.fixed_values()["end_load"] is True


def test_values_and_a_range_together_are_refused(win):
    from longhaul.errors import PlanError

    tab = win.sweep_tab
    configure(tab)
    tab.x_values.setText("1000, 2000")
    with pytest.raises(PlanError, match="sweep.x"):
        tab.spec()


def test_a_swept_parameter_is_not_also_fixed(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab, max_points=200)
    tab.group_rows[1].param.setCurrentText("layer")
    fixed = tab.spec().fixed
    assert not {"length_um", "drive", "layer", "ground_plane", "over_layer"} & set(fixed)
    tab.plan_button.click()
    assert "routes" in tab.preview_label.text()


def _load_via_dialog(tab, monkeypatch, path):
    from longhaul.gui import sweep_tab

    monkeypatch.setattr(sweep_tab.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    tab.load_button.click()


def test_round_trip_of_every_control_with_a_varying_layer(win, tmp_path):
    from dataclasses import replace

    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.x_combo.setCurrentText("width_factor")
    tab.x_from.setText("1.0")
    tab.x_to.setText("2.0")
    tab.group_rows[0].param.setCurrentText("layer")
    tab.group_rows[1].param.setCurrentText("cap_multiplier")
    tab.group_rows[1].start.setText("1.0")
    tab.group_rows[1].stop.setText("1.2")
    tab.group_rows[1].count.setValue(3)
    tab.max_points.setValue(77)
    tab.plane_combo.setCurrentText("fox")
    tab.over_combo.setCurrentText("none")
    tab.outputs_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    tab.set_fixed({"drive": 2, "supply_pin_ohms": 123.5, "end_load": True})
    saved = tab.spec()
    assert saved.plane == "fox" and saved.over == "none" and saved.fixed["drive"] == 2
    tab.save_to(tmp_path / "s.toml")
    tab.set_spec(replace(
        saved, max_points=5, plane="one_below", over="top", fixed={"drive": 4},
        x=Axis("length_um"), group_by=(), outputs=saved.outputs[:1]))
    tab.load_from(tmp_path / "s.toml")
    assert tab.spec() == saved


def test_a_file_with_an_unknown_key_leaves_the_tab_unchanged(win, tmp_path, monkeypatch):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    before = tab.spec()
    bad = tmp_path / "bad.toml"
    bad.write_text(tab_text(tab).replace("[sweep]\n", "[sweep]\nbogus = 1\n"))
    _load_via_dialog(tab, monkeypatch, bad)
    assert "bogus" in tab.preview_label.text()
    assert tab.spec() == before


def tab_text(tab):
    from longhaul.sweep_spec import dump_sweep

    return dump_sweep(tab.spec())


def test_a_file_with_a_bad_plane_leaves_the_tab_unchanged(win, tmp_path, monkeypatch):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    before = tab.spec()
    other = tmp_path / "other.toml"
    other.write_text(tab_text(tab).replace('param = "length_um"', 'param = "width_factor"')
                     .replace('plane = "one_below"', 'plane = "nowhere"')
                     .replace("max_points = 6", "max_points = 9"))
    _load_via_dialog(tab, monkeypatch, other)
    assert "plane" in tab.preview_label.text()
    assert tab.spec() == before and tab.x_combo.currentText() == "length_um"


def test_a_run_file_with_provenance_loads(win, tmp_path):
    from dataclasses import replace

    from longhaul.sweep_spec import Provenance, dump_sweep

    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    spec = tab.spec()
    prov = Provenance("cfg.toml", "1.0", "id1", {"a": "b"}, (1000.0,), ("all points",), ())
    path = tmp_path / "sweep.toml"
    path.write_text(dump_sweep(replace(spec, provenance=prov)))
    tab.max_points.setValue(99)
    tab.load_from(path)
    assert tab.spec() == spec


def test_an_empty_row_for_the_swept_parameter_still_plans(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    tab.fixed_table.item(tab._fixed_row["length_um"], 1).setText("")
    tab.fixed_table.item(tab._fixed_row["drive"], 1).setText("")
    tab.plan_button.click()
    assert "6 routes" in tab.preview_label.text()


def blocking_solve(release: threading.Event, after: int):
    seen = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        seen.append(route)
        if len(seen) > after:
            release.wait(5)
            if cancel is not None and cancel.cancelled:
                return canned_result(route, max_tran_ns, status="cancelled")
        return canned_result(route, max_tran_ns)
    return fake, seen


def test_run_streams_points_into_the_plots(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert len(tab.points) == 6 and tab.status_label.text().startswith("done: 6 points")
    ax = tab.plot_canvases["delay_worst_s"].figure.axes[0]
    assert [a for a in ax.get_children() if a.get_gid() == "curve:1"]
    (run,) = (win.tech.cache_dir / "sweeps").iterdir()
    assert len((run / "points.csv").read_text().splitlines()) == 7


def test_cancel_keeps_the_finished_points(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=2)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: len(w.sweep_tab.points) == 2, timeout=5000)
    w.sweep_tab.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert [p.status for p in w.sweep_tab.points][:2] == ["met", "met"]
    assert w.sweep_tab.status_label.text() == "cancelled after 2 of 6 points"


def test_the_main_tab_pauses_during_a_sweep_and_solves_the_edits_after(qtbot, pdk, tmp_path):
    release, main_calls = threading.Event(), []
    fake, _ = blocking_solve(release, after=0)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(main_calls), debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: len(main_calls) == 1)
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    assert "sweep running" in w.status_text()
    w.length_edit.setText("4321")
    qtbot.wait(100)
    assert len(main_calls) == 1
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    qtbot.waitUntil(lambda: len(main_calls) == 2, timeout=5000)
    qtbot.wait(100)
    assert len(main_calls) == 2 and main_calls[-1].length_um == 4321.0


def test_closing_the_window_mid_sweep_cancels_it(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=0)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    worker = w.sweep_tab.worker
    threading.Timer(0.2, release.set).start()
    w.close()
    assert worker.isFinished() and worker.token.cancelled


def test_clicking_a_plot_enlarges_it(win, qtbot):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    canvas = win.sweep_tab.plot_canvases["n_stages"]
    MouseEvent("button_press_event", canvas, 10, 10, button=1)._process()
    dialog = win.sweep_tab.findChild(QDialog)
    assert dialog is not None and dialog.isVisible()


def test_export_writes_pngs_csv_and_html(win, qtbot, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    win.sweep_tab.export_to(tmp_path / "exp")
    names = {p.name for p in (tmp_path / "exp").iterdir()}
    assert {"points.csv", "sweep.toml", "index.html", "delay_worst_s.png"} <= names


def test_the_main_status_comes_back_when_a_sweep_ends_with_nothing_pending(qtbot, pdk, tmp_path):
    calls = []
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(calls), debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: w.status_text().startswith("done:"), timeout=5000)
    before = w.status_text()
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert w.status_text() == before and len(calls) == 1


def test_an_unwritable_cache_dir_shows_an_error_and_leaves_the_tab_usable(win, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    win.tech.cache_dir = blocker / "cache"
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    assert tab.status_label.text().startswith("error: ")
    assert not tab.running and tab.run_button.isEnabled()
    assert "sweep running" not in win.status_text()


def test_an_export_failure_is_shown_not_raised(win, qtbot, tmp_path, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    def boom(*a, **k):
        raise RuntimeError("no plots today")
    monkeypatch.setattr(sweep_tab_module, "write_pngs", boom)
    monkeypatch.setattr(sweep_tab_module.QFileDialog, "getExistingDirectory",
                        lambda *a, **k: str(tmp_path / "exp"))
    tab.export_button.click()
    assert tab.status_label.text() == "error: RuntimeError: no plots today"


def test_an_error_while_finishing_still_resumes_the_main_tab(win, qtbot, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)

    def boom():
        if not tab.running:
            return
        raise RuntimeError("redraw failed")
    monkeypatch.setattr(tab, "_redraw", boom)
    with qtbot.capture_exceptions():
        tab.run_button.click()
        qtbot.waitUntil(lambda: not tab.running, timeout=5000)
        qtbot.wait(50)
    assert not win._paused


def test_shutdown_drops_queued_points_and_resumes_the_main_tab(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=1)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: len(w.sweep_tab.points) == 1, timeout=5000)
    threading.Timer(0.1, release.set).start()
    w.sweep_tab.shutdown()
    text, count = w.sweep_tab.status_label.text(), len(w.sweep_tab.points)
    qtbot.wait(100)
    assert not w._paused
    assert (w.sweep_tab.status_label.text(), len(w.sweep_tab.points)) == (text, count)


def test_a_parameter_used_twice_is_refused_in_the_preview(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.x_combo.setCurrentText("drive")
    tab._x.values.setText("1, 4")
    tab.group_rows[0].param.setCurrentText("drive")
    tab.group_rows[0].values.setText("1, 4")
    tab.plan_button.click()
    assert "already the x axis or grouped" in tab.preview_label.text()
    assert tab.plan is None
    tab.run_button.click()
    assert not tab.running


def test_loading_a_sparse_file_plans_what_the_cli_plans(win, tmp_path):
    from longhaul.model import default_route
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import load_sweep
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    sparse = tmp_path / "sparse.toml"
    sparse.write_text('[sweep]\nmax_points = 6\n'
                      '[sweep.x]\nparam = "length_um"\nfrom = 1000\nto = 3000\n'
                      '[[sweep.group_by]]\nparam = "drive"\nvalues = [1, 4]\n')
    tab.set_fixed({"supply_pin_ohms": 100.0, "width_factor": 2.0})
    tab.load_from(sparse)
    tech = win.tech
    cli_plan = plan_sweep(load_sweep(sparse), tech.cfg, tech.catalog, tech.stack, tech.th)
    gui_plan = plan_sweep(tab.spec(), tech.cfg, tech.catalog, tech.stack, tech.th)
    assert gui_plan.routes == cli_plan.routes
    assert tab.fixed_values()["supply_pin_ohms"] == default_route(
        tech.cfg, tech.catalog, tech.stack).supply_pin_ohms


def test_many_skips_do_not_squeeze_the_controls(win, qtbot):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    win.resize(1400, 900)
    win.show()
    qtbot.waitExposed(win)
    tab.x_combo.setCurrentText("length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    tab.group_rows[0].param.setCurrentText("ground_plane")
    tab.max_points.setValue(500)
    tab.plan_button.click()
    assert tab.plan is not None and len(tab.plan.skipped) > 20
    win.repaint()
    qtbot.wait(50)
    assert tab.controls_scroll.height() > 300
    assert tab.preview_label.text().count("\n") < 20

"""The Sweep tab: building, planning, saving and loading a sweep."""

import pytest
from PyQt6.QtCore import Qt

from helpers import canned_result, fake_sweep_solve, fake_tech
from longhaul.gui.main_window import MainWindow
from longhaul.sweep_spec import Axis


def fake_solve(tech, route, max_tran_ns, cancel=None, progress=None):
    return canned_result(route, max_tran_ns)


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(w)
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


def test_loading_keeps_the_fixed_row_of_a_swept_parameter(win, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    tab.save_to(tmp_path / "s.toml")
    tab.set_fixed({"length_um": 4321.0})
    tab.load_from(tmp_path / "s.toml")
    assert tab.fixed_values()["length_um"] == 4321.0

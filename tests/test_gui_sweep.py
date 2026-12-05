"""The Sweep tab: building, planning, saving and loading a sweep."""

import pytest

from helpers import canned_result, fake_sweep_solve, fake_tech
from longhaul.gui.main_window import MainWindow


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

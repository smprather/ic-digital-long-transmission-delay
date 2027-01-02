"""Coverage for sweep table filtering, selection, and live updates."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt

from longhaul import outputs
from longhaul.column_layout import SWEEP_COLUMN_IDS, SWEEP_CORE_METRICS
from longhaul.gui.sweep_results import SweepResultsTable, point_key
from longhaul.gui.table_filter import Excluded, Range
from longhaul.model import RouteInputs
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult
from longhaul.sweep import Point, PointResult


@pytest.fixture
def sample(qtbot):
    widget = SweepResultsTable()
    qtbot.addWidget(widget)
    plan = SimpleNamespace(x_param="length_um", spec=SimpleNamespace(
        group_by=(SimpleNamespace(param="layer"),)))
    route = RouteInputs("svt", "inv", 2, 20, "M1", "FOX", "M2", 1, 1, 1, 0)
    probe = ProbeResult("key", 4, 5, 2e-10, 3e-10, (1e-11,), (2e-11,), Path("."), 0, 0, False)
    result = SolveResult(route, 1e-9, "met", 4, probe, None, None, (), 0, 0, 0, 0, 4, 10, None)
    points = [
        PointResult(route, Point(1, 20, (("layer", "M1"),)), result),
        PointResult(route, Point(1, 5, (("layer", "M2"),)),
                    SimpleNamespace(status="cannot_meet", error="limit", failed=[])),
        PointResult(route, Point(1, 10, (("layer", "M1"),)), None, "failure"),
    ]
    widget.set_points(plan, points, [])
    return widget, plan, points


def section(key):
    return SWEEP_COLUMN_IDS.index(key) + 1


def visible(w):
    return [SWEEP_COLUMN_IDS[i - 1] for pos in range(1, w.header.count())
            if not w.header.isSectionHidden(i := w.header.logicalIndex(pos))]


def test_columns_filters_and_sort(sample):
    w, _, _ = sample
    headers = [w.table.horizontalHeaderItem(i).text() for i in range(w.table.columnCount())]
    assert headers[:3] == ["#", "Status", "Reason"]
    assert headers[section("length_um")] == "Length (µm)"
    assert headers[section("layer")] == "Routing layer"
    w.show_combo.setCurrentText("Met")
    assert w.table.rowCount() == 1
    w.show_combo.setCurrentText("Unsolvable")
    assert w.table.rowCount() == 2
    w.show_combo.setCurrentText("All")
    w.set_column_filter("Routing layer", Excluded(frozenset({"M2"})))
    w.set_column_filter("Length (µm)", Range(lo=15))
    assert w.table.rowCount() == 1
    w.remove_filters()
    assert w.table.rowCount() == 3
    length = section("length_um")
    w.table.sortItems(length, Qt.SortOrder.AscendingOrder)
    assert [w.table.item(i, length).text() for i in range(3)] == ["5", "10", "20"]


def test_selection_solve_and_state(sample, qtbot):
    w, plan, points = sample
    with qtbot.assertNotEmitted(w.pointSelected):
        assert w.select_point(points[2])
    assert w.selected_point() is points[2]
    with qtbot.waitSignal(w.solveRequested) as signal:
        w.solve_button.click()
    assert signal.args == [points[2]]
    with qtbot.waitSignal(w.pointSelected) as signal:
        w.table.selectRow((w.table.currentRow() + 1) % w.table.rowCount())
    assert signal.args[0] is w.selected_point()
    for point in points:
        w.select_point(point)
        with qtbot.waitSignal(w.solveRequested) as signal:
            w.table.cellDoubleClicked.emit(w.table.currentRow(), 0)
        assert signal.args == [point]
    w.select_point(points[2])
    w.set_column_filter("Routing layer", Excluded(frozenset({"M2"})))
    state = w.capture_state()
    w.set_points(plan, points, [])
    assert point_key(w.selected_point()) == point_key(points[2])
    assert w.table.rowCount() == 2
    w.remove_filters()
    w.restore_state(state)
    assert w.table.rowCount() == 2
    assert w.selected_point() is points[2]


def test_metrics_and_filter_popups(sample):
    w, plan, points = sample
    w.set_points(plan, points, ["n_stages"])
    stages = section("n_stages")
    assert w.table.horizontalHeaderItem(stages).text() == "Stages"
    assert w.select_point(points[0])
    assert w.table.item(w.table.currentRow(), stages).text() == "4"
    w._open_filter_popup(section("layer"), w.mapToGlobal(w.rect().center()))
    assert w.filter_popup.list.count() == 2
    w.filter_popup.close()
    w._open_filter_popup(section("length_um"), w.mapToGlobal(w.rect().center()))
    assert "5" in w.filter_popup.shown_label.text()
    w.filter_popup.close()


def test_default_layout_and_picker(sample, qtbot):
    w, plan, points = sample
    with qtbot.waitSignal(w.columnsRequested):
        w.columns_button.click()
    assert w.columns_button.text() == "Columns…"
    assert w.header.sectionsMovable()
    assert set(w.column_labels()) == set(SWEEP_COLUMN_IDS)
    assert all(w.column_labels().values())
    assert {o.name for o in outputs.REGISTRY if o.listed} <= set(w.column_labels())
    assert w.column_labels()["layer"] == "Routing layer"
    assert w.column_labels()["n_stages"] == "Stages"
    core = {"status", "reason", "length_um", "layer", *SWEEP_CORE_METRICS}
    assert set(visible(w)) == core
    assert "column_order" not in w.capture_state()
    assert "hidden_columns" not in w.capture_state()
    w.set_points(plan, points, ["delay_rise_s"])
    assert set(visible(w)) == core | {"delay_rise_s"}
    assert w.column_layout()[0] == SWEEP_COLUMN_IDS
    assert set(w.column_layout()[1]) == set(SWEEP_COLUMN_IDS) - set(visible(w))


def test_configured_layout_and_live_state(sample, qtbot):
    w, plan, points = sample
    order = ["drive", "delay_rise_s", "layer", "status"]
    hidden = [key for key in SWEEP_COLUMN_IDS if key not in order]
    w.select_point(points[0])
    with qtbot.assertNotEmitted(w.columnLayoutChanged):
        w.set_column_layout(order, hidden)
    assert visible(w) == order
    assert w.table.item(w.table.currentRow(), section("drive")).text() == "2"
    assert w.table.item(w.table.currentRow(), section("delay_rise_s")).text() == "200"
    layout = w.column_layout()
    state = w.capture_state()
    assert (tuple(state["column_order"]), tuple(state["hidden_columns"])) == layout
    w.set_points(plan, points[::-1], ["delay_fall_s"])
    w.refresh_units()
    w.refresh_theme()
    assert w.column_layout() == layout
    assert visible(w) == order
    assert w.selected_point() is points[0]
    w.set_column_layout([], [], configured=False)
    assert "drive" not in visible(w)
    w.restore_state(state)
    assert visible(w) == order
    assert w.column_layout() == layout
    w.set_column_layout([], SWEEP_COLUMN_IDS)
    assert len(visible(w)) == 1
    assert not w._build_column_menu(section(visible(w)[0])).actions()[0].isEnabled()


def test_drag_and_context_menu(sample, qtbot):
    w, plan, points = sample
    with qtbot.assertNotEmitted(w.columnLayoutChanged):
        w.header.moveSection(0, 2)
        w.header.moveSection(2, 0)
    assert w.header.logicalIndex(0) == 0
    with qtbot.waitSignal(w.columnLayoutChanged) as signal:
        w.header.moveSection(w.header.visualIndex(section("length_um")), 1)
    assert visible(w)[0] == "length_um"
    assert signal.args == [list(part) for part in w.column_layout()]
    assert set(signal.args[0]) == set(SWEEP_COLUMN_IDS)
    assert "drive" in signal.args[1]
    menu = w._build_column_menu(section("layer"))
    hide, picker, reset = menu.actions()
    assert [a.text() for a in menu.actions()] == ["Hide column", "Columns…", "Show all core columns"]
    with qtbot.waitSignal(w.columnsRequested):
        picker.trigger()
    with qtbot.waitSignal(w.columnLayoutChanged) as signal:
        hide.trigger()
    assert "layer" in signal.args[1]
    assert w.header.isSectionHidden(section("layer"))
    w.set_points(plan, points, ["delay_rise_s"])
    assert visible(w)[0] == "length_um"
    assert "layer" not in visible(w)
    assert "delay_rise_s" not in visible(w)
    with qtbot.waitSignal(w.columnLayoutChanged) as signal:
        reset.trigger()
    assert signal.args == [[], []]
    assert visible(w)[:2] == ["status", "reason"]
    assert {"layer", "delay_rise_s"} <= set(visible(w))
    assert "hidden_columns" not in w.capture_state()


def test_missing_values_last_and_empty_range(sample):
    w, plan, points = sample
    w.set_points(plan, points, ["leakage_w"])
    for direction in Qt.SortOrder:
        w.table.sortItems(section("n_stages"), direction)
        assert [w.table.item(i, section("n_stages")).text() for i in range(3)] == ["4", "", ""]
        w.table.sortItems(section("leakage_w"), direction)
        assert w.table.rowCount() == 3
    label = w.column_labels()["leakage_w"]
    w.set_column_filter(label, Range(lo=0))
    assert w.table.rowCount() == 0
    w.set_column_filter(label, Range(lo=0, keep_missing=True))
    assert w.table.rowCount() == 3


def test_show_every_column_and_filter_hidden_metric(sample):
    w, _, points = sample
    w.set_column_layout((), ())
    assert visible(w) == list(SWEEP_COLUMN_IDS)
    assert all(label == label.strip() for label in w.column_labels().values())
    assert w.select_point(points[0])
    row = w.table.currentRow()
    for output in outputs.REGISTRY:
        if output.listed:
            value = output.derive(points[0].result)
            assert bool(w.table.item(row, section(output.name)).text()) == (value is not None)
    label = w.column_labels()["delay_rise_s"]
    w.set_column_filter(label, Range(lo=100))
    assert w.table.rowCount() == 1
    w._build_column_menu(section("delay_rise_s")).actions()[0].trigger()
    assert w.table.rowCount() == 1
    assert w.selected_point() is points[0]


def test_context_menu_position_excludes_index(sample, monkeypatch):
    w, _, _ = sample
    w.show()
    viewport = w.header.viewport()
    opened = []
    monkeypatch.setattr("longhaul.gui.sweep_results.QMenu.exec",
                        lambda menu, pos: opened.append(menu))
    for logical in (0, 1):
        pos = viewport.rect().center()
        pos.setX(w.header.sectionViewportPosition(logical) + 2)
        w.header.contextMenuRequested.emit(viewport.mapToGlobal(pos))
        assert len(opened) == logical

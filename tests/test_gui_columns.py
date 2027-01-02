"""Optimize results table column picker: pure layout rules and GUI wiring."""

from dataclasses import replace

from helpers import canned_result, fake_tech, keep_alive
from PyQt6.QtCore import Qt

from longhaul.column_layout import arrange, known_ids
from longhaul.config import load_config
from longhaul.gui.main_window import MainWindow
from longhaul.optimize import CandidateRow, OptimizeResult
from longhaul.optimize import apply as apply_knob

OPTIMIZE_COLUMN_IDS = (
    "family", "drive", "layer", "width_factor", "spacing_factor", "shielded",
    "n_stages", "delay_late_s", "ir_drop_pct", "energy_cycle_j", "area_um2",
    "um_per_bit", "tracks_per_bit", "cell_area_per_mm_um2", "route_area_per_mm_um2",
    "objective", "window_s", "delay_base_s", "delay_per_um_s",
    "sigma_early_s", "sigma_late_s", "worst_tran_s",
    "max_tran_ns", "vth",
)


def test_optimize_column_ids_are_the_default_column_order():
    from longhaul.gui.optimize_tab import OPTIMIZE_COLUMN_IDS as ids

    assert ids == OPTIMIZE_COLUMN_IDS
    assert "Rank" not in ids
    assert len(set(ids)) == len(ids)


def test_arrange_with_no_config_gives_the_default_order():
    visual, hidden = arrange(OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS, (), ())
    assert visual == list(OPTIMIZE_COLUMN_IDS)
    assert hidden == set()


def test_arrange_keeps_the_configured_order():
    order = tuple(reversed(OPTIMIZE_COLUMN_IDS))
    visual, hidden = arrange(OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS, order, ())
    assert visual == list(order)
    assert hidden == set()


def test_arrange_keeps_configured_ids_relative_order_with_partial_order():
    order = ("vth", "delay_late_s", "family")
    visual, _ = arrange(OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS, order, ())
    positions = [visual.index(key) for key in order]
    assert positions == sorted(positions)
    assert sorted(visual) == sorted(OPTIMIZE_COLUMN_IDS)


def test_arrange_places_a_missing_id_after_its_default_predecessor():
    default = ("a", "b", "new", "c", "d")
    present = list(default)
    visual, _ = arrange(present, default, ("a", "b", "c", "d"), ())
    assert visual == ["a", "b", "new", "c", "d"]


def test_arrange_missing_prefix_ids_go_before_configured_columns():
    default = ("a", "b", "c", "d")
    visual, _ = arrange(default, default, ("c", "d"), ())
    assert visual == ["a", "b", "c", "d"]


def test_arrange_filters_hidden_to_present_ids():
    visual, hidden = arrange(["a", "b"], ["a", "b", "c"], (), ["b", "c", "missing"])
    assert visual == ["a", "b"]
    assert hidden == {"b"}


def test_known_ids_splits_kept_from_unknown():
    assert known_ids(["b", "x", "a"], {"a", "b"}) == (("b", "a"), ("x",))


def _fake_solve(tech, route, max_tran_ns, cancel=None, progress=None):
    return canned_result(route, max_tran_ns)


def _row(route, *, delay=2e-9, energy=2e-12, area=100.0, max_tran_ns=0.5):
    return CandidateRow(route=route, status="met", n_stages=3,
                        delay_worst_s=delay, delay_base_s=delay, delay_late_s=delay,
                        window_s=0.0, worst_tran_s=1e-10, energy_cycle_j=energy,
                        area_um2=area, wave=1, max_tran_ns=max_tran_ns)


def _fake_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                 on_wave=None, on_row=None, refs=None):
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    moved = apply_knob(problem, tech.stack, base, layer="Metal3")
    rows = [_row(base, delay=2e-9, energy=3e-12, max_tran_ns=problem.max_tran_ns),
            _row(moved, delay=1.5e-9, energy=1e-12, max_tran_ns=problem.max_tran_ns)]
    if refs is not None:
        refs.update({"delay": 2e-9})
    if on_row is not None:
        for row in rows:
            on_row(row)
    return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                          simulated=2, cached=0, stopped="converged")


def _window(qtbot, pdk, tmp_path, *, order=(), hidden=(), search=_fake_search,
            config_text=None):
    tech = fake_tech(pdk, tmp_path)
    if config_text is not None:
        from helpers import demo_config_copy

        from longhaul.config import load_config

        copy = demo_config_copy(tmp_path, config_text)
        tech.cfg = load_config(copy.resolve())
    else:
        tech.cfg = replace(tech.cfg, optimize_column_order=tuple(order),
                           optimize_hidden_columns=tuple(hidden))
    w = MainWindow(tech, solve_fn=_fake_solve, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    return w, w.optimize_tab


def _visual_headers(tab, *, include_hidden=True):
    header = tab.results.horizontalHeader()
    out = []
    for visual in range(header.count()):
        logical = header.logicalIndex(visual)
        if include_hidden or not header.isSectionHidden(logical):
            out.append(tab.results.horizontalHeaderItem(logical).text())
    return out


def _hidden_headers(tab):
    header = tab.results.horizontalHeader()
    return [tab.results.horizontalHeaderItem(logical).text()
            for logical in range(header.count())
            if header.isSectionHidden(logical)]


def _logical_for_text(tab, text):
    for column in range(tab.results.columnCount()):
        if tab.results.horizontalHeaderItem(column).text() == text:
            return column
    raise AssertionError(text)


def _layout_settings(cfg, *, order=None, hidden=None):
    return {
        "algorithm": cfg.reduce_algorithm,
        "tau": cfg.reduce_tau,
        "max_fill": cfg.reduce_max_fill,
        "r_threshold": cfg.reduce_r_threshold,
        "short_body_to_rail": cfg.reduce_short_body_to_rail,
        "merge_options": cfg.reduce_merge_options(),
        "probe_window": cfg.probe_window,
        "stimulus_ramp_ns": cfg.stimulus_ramp_ns,
        "max_tran_range_ns": cfg.max_tran_range_ns,
        "local_max_jobs": cfg.local_max_jobs,
        "execution_lsf": cfg.execution_lsf,
        "optimize_column_order": list(cfg.optimize_column_order if order is None else order),
        "optimize_hidden_columns": list(cfg.optimize_hidden_columns if hidden is None else hidden),
    }


def test_configured_column_order_and_hidden_apply_to_the_table(qtbot, pdk, tmp_path):
    order = tuple(reversed(OPTIMIZE_COLUMN_IDS))
    hidden = ("sigma_early_s", "energy_cycle_j")
    _w, tab = _window(qtbot, pdk, tmp_path, order=order, hidden=hidden)
    specs = tab._specs()
    by_key = {column.key: column.header for column in specs}
    present = [column.key for column in specs]
    secret = [by_key["sigma_early_s"], by_key["energy_cycle_j"]]
    expected = [by_key[key] for key in order if key in present and key not in hidden]
    assert _visual_headers(tab, include_hidden=False) == ["Rank", *expected]
    assert set(_hidden_headers(tab)) == set(secret)
    header = tab.results.horizontalHeader()
    assert header.logicalIndex(0) == 0 and not header.isSectionHidden(0)


def test_a_rebuild_with_different_knob_columns_keeps_layout(qtbot, pdk, tmp_path):
    order = ("vth", "delay_late_s", "family", "energy_cycle_j", "drive",
             "sigma_early_s", "layer")
    hidden = ("family", "area_um2", "drive")
    _w, tab = _window(qtbot, pdk, tmp_path, order=order, hidden=hidden)
    for knob in ("family", "drive", "layer", "width_factor", "max_tran_ns", "vth"):
        tab._set_free(knob, True)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    specs = tab._specs()
    by_key = {column.key: column.header for column in specs}
    present = [column.key for column in specs]
    expected_visual, expected_hidden = arrange(present, OPTIMIZE_COLUMN_IDS, order, hidden)
    assert _visual_headers(tab, include_hidden=False) == [
        "Rank", *[by_key[k] for k in expected_visual if k not in expected_hidden]]
    assert set(_hidden_headers(tab)) == {by_key[k] for k in expected_hidden}

    # Rebuild with only family and vth free; order/hidden still apply to survivors.
    tab._set_free("drive", False)
    tab._set_free("layer", False)
    tab._set_free("width_factor", False)
    tab._set_free("max_tran_ns", False)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    specs = tab._specs()
    by_key = {column.key: column.header for column in specs}
    present = [column.key for column in specs]
    expected_visual, expected_hidden = arrange(present, OPTIMIZE_COLUMN_IDS, order, hidden)
    assert _visual_headers(tab, include_hidden=False) == [
        "Rank", *[by_key[k] for k in expected_visual if k not in expected_hidden]]
    assert set(_hidden_headers(tab)) == {by_key[k] for k in expected_hidden}


def test_header_drag_reorders_config_and_rank_cannot_move(qtbot, pdk, tmp_path):
    w, tab = _window(qtbot, pdk, tmp_path)
    header = tab.results.horizontalHeader()
    assert header.sectionsMovable()
    energy = _logical_for_text(tab, "Energy (pJ)")
    stages = _logical_for_text(tab, "Stages")
    header.moveSection(header.visualIndex(energy), 1)
    assert header.visualIndex(energy) == 1 and header.visualIndex(0) == 0
    expected = list(OPTIMIZE_COLUMN_IDS)
    present_order = [key for key in OPTIMIZE_COLUMN_IDS if key in {
        column.key for column in tab._specs()}]
    leaked = [key for key in present_order if key != "energy_cycle_j"]
    positions = [i for i, key in enumerate(expected) if key in set(present_order)]
    for position, key in zip(positions, ["energy_cycle_j", *leaked]):
        expected[position] = key
    assert list(w.tech.cfg.optimize_column_order) == expected

    before = tuple(w.tech.cfg.optimize_column_order)
    header.moveSection(header.visualIndex(0), 3)
    assert header.visualIndex(0) == 0
    assert tuple(w.tech.cfg.optimize_column_order) == before

    header.moveSection(header.visualIndex(stages), 0)
    assert header.visualIndex(0) == 0
    assert tuple(w.tech.cfg.optimize_column_order) == before


def test_header_menu_toggles_hidden_and_last_checked_is_disabled(qtbot, pdk, tmp_path):
    w, tab = _window(qtbot, pdk, tmp_path)
    menu = tab._build_column_menu()
    actions = menu.actions()
    specs = tab._specs()
    by_key = {column.key: column.header for column in specs}
    assert [a.text() for a in actions] == _visual_headers(tab, include_hidden=False)[1:]
    assert all(a.isCheckable() and a.isChecked() for a in actions)

    energy = next(a for a in actions if a.text() == "Energy (pJ)")
    energy.setChecked(False)
    assert "energy_cycle_j" in w.tech.cfg.optimize_hidden_columns
    assert tab.results.horizontalHeader().isSectionHidden(
        _logical_for_text(tab, "Energy (pJ)"))

    # With only one non-Rank column visible that last checkbox is disabled.
    visible_keys = [c.key for c in specs]
    one_left = ("energy_cycle_j",)
    hidden = tuple(k for k in visible_keys if k not in one_left)
    single = tmp_path / "single"
    single.mkdir()
    _w2, tab2 = _window(qtbot, pdk, single, hidden=hidden)
    menu2 = tab2._build_column_menu()
    checked = [a for a in menu2.actions() if a.isChecked()]
    assert len(checked) == 1 and not checked[0].isEnabled()
    assert checked[0].text() == by_key["energy_cycle_j"]


def test_hiding_the_sort_column_sorts_by_rank_and_keeps_filters(qtbot, pdk, tmp_path):
    _w, tab = _window(qtbot, pdk, tmp_path)
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab._set_free("layer", True)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == 2
    energy = _logical_for_text(tab, "Energy (pJ)")
    header = tab.results.horizontalHeader()
    header.setSortIndicator(energy, Qt.SortOrder.DescendingOrder)
    header.sortIndicatorChanged.emit(energy, Qt.SortOrder.DescendingOrder)
    assert tab._sort_section == energy

    from longhaul.gui.table_filter import Range as FilterRange

    tab.set_column_filter("Energy (pJ)", FilterRange(lo=2.0))
    assert tab.results.rowCount() == 1
    action = next(a for a in tab._build_column_menu().actions()
                  if a.text() == "Energy (pJ)")
    action.setChecked(False)
    assert header.isSectionHidden(energy)
    assert header.sortIndicatorSection() == 0
    assert tab._sort_section == 0
    assert tab.results.rowCount() == 1
    assert "Energy (pJ)" in tab.filter_status.text()
    assert energy not in header.filterable_sections()
    assert tab._rank_overlay.isColumnHidden(0) is False
    assert all(tab._rank_overlay.isColumnHidden(c)
               for c in range(1, tab.results.columnCount()))


def test_config_change_applies_to_open_table(qtbot, pdk, tmp_path):
    w, tab = _window(qtbot, pdk, tmp_path)
    order = ("vth", "delay_late_s", "family", "energy_cycle_j")
    hidden = ("area_um2", "sigma_late_s")
    settings = _layout_settings(w.tech.cfg, order=order, hidden=hidden)
    w.apply_config_settings(settings)
    specs = tab._specs()
    by_key = {column.key: column.header for column in specs}
    present = [column.key for column in specs]
    visual, hidden_keys = arrange(present, OPTIMIZE_COLUMN_IDS, order, hidden)
    assert _visual_headers(tab, include_hidden=False) == [
        "Rank", *[by_key[k] for k in visual if k not in hidden_keys]]
    assert set(_hidden_headers(tab)) == {by_key[k] for k in hidden_keys}
    assert w.tech.cfg.optimize_column_order == tuple(order)
    assert w.tech.cfg.optimize_hidden_columns == tuple(hidden)


def _page_item(dialog, key):
    page = dialog.optimize_table_page
    for index in range(page.list.count()):
        item = page.list.item(index)
        if item.data(Qt.ItemDataRole.UserRole) == key:
            return item
    raise AssertionError(key)


def _page_keys(dialog):
    page = dialog.optimize_table_page
    return [page.list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(page.list.count())]


def test_columns_button_opens_dialog_on_the_optimize_table_page(qtbot, pdk, tmp_path):
    from PyQt6.QtWidgets import QListWidget

    order = ("vth", "delay_late_s", "family")
    hidden = ("sigma_early_s", "area_um2")
    w, tab = _window(qtbot, pdk, tmp_path, order=order, hidden=hidden)
    tab.columns_button.click()
    dialog = w._config_dialog
    assert dialog is not None and dialog.isVisible()
    qtbot.addWidget(dialog)
    page = dialog.optimize_table_page
    assert dialog.tabs.currentWidget() is page
    assert dialog.tabs.tabText(dialog.tabs.indexOf(page)) == "Optimize Table"
    assert page.hint_label.text() == (
        "Drag the handle on the right to reorder; uncheck to hide. Rank is always first.")
    assert page.list.dragDropMode() == QListWidget.DragDropMode.InternalMove
    expected_order, expected_hidden = arrange(
        OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS, order, hidden)
    assert _page_keys(dialog) == expected_order
    labels = tab.column_labels()
    for index, key in enumerate(expected_order):
        item = page.list.item(index)
        assert item.text() == labels[key]
        assert item.checkState() == (
            Qt.CheckState.Unchecked if key in expected_hidden
            else Qt.CheckState.Checked)


def test_page_uncheck_and_apply_hides_the_column(qtbot, pdk, tmp_path):
    w, tab = _window(qtbot, pdk, tmp_path)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    _page_item(dialog, "n_stages").setCheckState(Qt.CheckState.Unchecked)
    dialog.apply_button.click()
    assert "n_stages" in w.tech.cfg.optimize_hidden_columns
    assert tab.results.horizontalHeader().isSectionHidden(
        _logical_for_text(tab, "Stages"))
    assert _page_item(dialog, "n_stages").checkState() == Qt.CheckState.Unchecked


def test_page_reorder_and_apply_reorders_the_table(qtbot, pdk, tmp_path):
    w, tab = _window(qtbot, pdk, tmp_path)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    page = dialog.optimize_table_page
    energy = _page_item(dialog, "energy_cycle_j")
    row = page.list.row(energy)
    taken = page.list.takeItem(row)
    page.list.insertItem(0, taken)
    assert _page_keys(dialog)[0] == "energy_cycle_j"
    dialog.apply_button.click()
    assert w.tech.cfg.optimize_column_order[0] == "energy_cycle_j"
    assert _page_keys(dialog) == list(w.tech.cfg.optimize_column_order)
    visible = _visual_headers(tab, include_hidden=False)
    assert visible[1] == tab.results.horizontalHeaderItem(
        _logical_for_text(tab, "Energy (pJ)")).text()


def test_page_last_checked_column_cannot_be_unchecked(qtbot, pdk, tmp_path):
    hidden = tuple(key for key in OPTIMIZE_COLUMN_IDS if key != "energy_cycle_j")
    w, _tab = _window(qtbot, pdk, tmp_path, hidden=hidden)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    item = _page_item(dialog, "energy_cycle_j")
    assert item.checkState() == Qt.CheckState.Checked
    item.setCheckState(Qt.CheckState.Unchecked)
    assert item.checkState() == Qt.CheckState.Checked


def test_page_save_adds_gui_section_and_reloads(qtbot, pdk, tmp_path):
    import tomllib

    from helpers import _demo_text

    original = _demo_text()
    w, _tab = _window(qtbot, pdk, tmp_path, config_text=original)
    copy = w.tech.cfg.path
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    page = dialog.optimize_table_page
    _page_item(dialog, "area_um2").setCheckState(Qt.CheckState.Unchecked)
    vth = _page_item(dialog, "vth")
    taken = page.list.takeItem(page.list.row(vth))
    page.list.insertItem(0, taken)
    dialog.save_button.click()
    assert "Error:" not in dialog.status_label.text()
    data = tomllib.loads(copy.read_text())
    order = data["gui"]["optimize_column_order"]
    hidden = data["gui"]["optimize_hidden_columns"]
    assert order[0] == "vth"
    assert "area_um2" in hidden
    assert "# " in copy.read_text()  # comments kept
    assert copy.with_name(copy.name + ".bak").read_text() == original
    reloaded = load_config(copy)
    assert reloaded.optimize_column_order == tuple(order)
    assert reloaded.optimize_hidden_columns == tuple(hidden)
    assert list(w.tech.cfg.optimize_column_order) == order


def test_header_drag_refreshes_only_the_columns_page(qtbot, pdk, tmp_path):
    w, tab = _window(qtbot, pdk, tmp_path)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    dialog.tabs.setCurrentIndex(1)
    dialog.probe_window_edit.setText("7")
    header = tab.results.horizontalHeader()
    energy = _logical_for_text(tab, "Energy (pJ)")
    header.moveSection(header.visualIndex(energy), 1)
    assert dialog.probe_window_edit.text() == "7"
    assert _page_keys(dialog) == list(w.tech.cfg.optimize_column_order)
    keys = _page_keys(dialog)
    assert keys.index("energy_cycle_j") < keys.index("n_stages")

    action = next(a for a in tab._build_column_menu().actions()
                  if a.text() == "Energy (pJ)")
    action.setChecked(False)
    assert dialog.probe_window_edit.text() == "7"
    assert _page_item(dialog, "energy_cycle_j").checkState() == Qt.CheckState.Unchecked


def test_page_reset_restores_the_config_values(qtbot, pdk, tmp_path):
    from helpers import _demo_text

    text = _demo_text() + (
        '\n[gui]\n'
        'optimize_column_order = ["vth", "delay_late_s", "family"]\n'
        'optimize_hidden_columns = ["sigma_early_s"]\n'
    )
    w, _tab = _window(qtbot, pdk, tmp_path, config_text=text)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    original_keys = _page_keys(dialog)
    assert _page_item(dialog, "sigma_early_s").checkState() == Qt.CheckState.Unchecked
    item = _page_item(dialog, "n_stages")
    item.setCheckState(Qt.CheckState.Unchecked)
    taken = dialog.optimize_table_page.list.takeItem(0)
    dialog.optimize_table_page.list.addItem(taken)
    dialog.reset_button.click()
    assert _page_keys(dialog) == original_keys
    assert _page_item(dialog, "sigma_early_s").checkState() == Qt.CheckState.Unchecked
    assert _page_item(dialog, "n_stages").checkState() == Qt.CheckState.Checked
    assert w.tech.cfg.optimize_column_order == ("vth", "delay_late_s", "family")


def test_density_and_shielded_columns_and_picker_ids(qtbot, pdk, tmp_path):
    from longhaul.column_layout import known_ids

    w, tab = _window(qtbot, pdk, tmp_path)
    labels = tab.column_labels()
    assert labels["um_per_bit"] == "Signal pitch (µm/bit)"
    assert labels["tracks_per_bit"] == "Tracks / bit"
    assert labels["spacing_factor"] == "Spacing (× min)"
    assert labels["shielded"] == "Shielded"
    for key in ("um_per_bit", "tracks_per_bit", "spacing_factor", "shielded"):
        assert key in OPTIMIZE_COLUMN_IDS
        assert known_ids([key, "bogus"], OPTIMIZE_COLUMN_IDS) == ((key,), ("bogus",))
    tab._set_free("spacing_factor", True)
    tab._set_free("shielded", True)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    visible = _visual_headers(tab)
    assert "Spacing (× min)" in visible
    assert "Shielded" in visible
    assert "Signal pitch (µm/bit)" in visible
    assert "Tracks / bit" in visible
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    keys = _page_keys(dialog)
    for key in ("um_per_bit", "tracks_per_bit", "spacing_factor", "shielded"):
        assert key in keys


def test_sweep_column_ids_match_params_and_listed_outputs():
    from longhaul import outputs
    from longhaul.column_layout import SWEEP_COLUMN_IDS
    from longhaul.sweep_spec import PARAMS

    expected = {"status", "reason", *PARAMS, *(o.name for o in outputs.REGISTRY if o.listed)}
    assert set(SWEEP_COLUMN_IDS) == expected
    assert len(SWEEP_COLUMN_IDS) == len(expected)


def test_sweep_columns_button_opens_config_dialog_and_persists(qtbot, pdk, tmp_path):
    from helpers import _demo_text

    from longhaul.config import load_config
    from longhaul.config_update import _drop_unknown_gui_columns

    text = _demo_text() + (
        '\n[gui]\n'
        'sweep_column_order = ["status", "delay_late_s", "bogus_col"]\n'
        'sweep_hidden_columns = ["reason", "also_bad"]\n'
    )
    cleaned, dropped = _drop_unknown_gui_columns(text)
    assert set(dropped) == {"bogus_col", "also_bad"}
    assert "bogus_col" not in cleaned and "also_bad" not in cleaned

    w, _tab = _window(qtbot, pdk, tmp_path, config_text=text)
    loaded = load_config(w.tech.cfg.path)
    assert loaded.sweep_column_order == ("status", "delay_late_s")
    assert loaded.sweep_hidden_columns == ("reason",)

    w.main_tabs.setCurrentIndex(1)
    dialog = w.sweep_tab.open_columns_dialog()
    qtbot.addWidget(dialog)
    assert dialog.tabs.currentWidget() is dialog.sweep_table_page
    assert dialog.sweep_table_page.list.count() > 20
    # Clicking Columns… button routes to the same page.
    dialog.tabs.setCurrentIndex(0)
    w.sweep_tab.results_table.columns_button.click()
    assert dialog.tabs.currentWidget() is dialog.sweep_table_page

    # Toggle a column and Save to config.toml persists sweep_hidden_columns.
    page = dialog.sweep_table_page
    target = next(
        page.list.item(i)
        for i in range(page.list.count())
        if page.list.item(i).data(Qt.ItemDataRole.UserRole) == "n_stages"
    )
    target.setCheckState(Qt.CheckState.Unchecked)
    dialog.save_button.click()
    reloaded = load_config(w.tech.cfg.path)
    assert "n_stages" in reloaded.sweep_hidden_columns
    assert "n_stages" in w.tech.cfg.sweep_hidden_columns


def test_column_list_uses_hand_cursor_only_on_drag_handle(qtbot, pdk, tmp_path):
    from PyQt6.QtCore import QPoint

    w, _tab = _window(qtbot, pdk, tmp_path)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    lst = dialog.optimize_table_page.list
    viewport = lst.viewport()
    assert viewport is not None

    handle = lst.handle_rect(0)
    assert handle.isValid()
    handle_pos = handle.center()
    lst._set_cursor_for(handle_pos)
    assert viewport.cursor().shape() == Qt.CursorShape.OpenHandCursor

    # Over the checkbox / label on the left, cursor stays a normal arrow.
    checkbox_pos = QPoint(8, handle_pos.y())
    lst._set_cursor_for(checkbox_pos)
    assert viewport.cursor().shape() == Qt.CursorShape.ArrowCursor

    # Pressing on the checkbox does not arm row drag; pressing on handle does.
    qtbot.mousePress(viewport, Qt.MouseButton.LeftButton, pos=checkbox_pos)
    assert not lst._dragging_handle
    qtbot.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=checkbox_pos)

    qtbot.mousePress(viewport, Qt.MouseButton.LeftButton, pos=handle_pos)
    assert lst._dragging_handle
    assert viewport.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    qtbot.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=handle_pos)
    assert not lst._dragging_handle


def test_column_list_drops_between_rows_without_losing_items(qtbot, pdk, tmp_path):
    from PyQt6.QtCore import QMimeData, QPointF
    from PyQt6.QtGui import QDropEvent

    w, _tab = _window(qtbot, pdk, tmp_path)
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    page = dialog.optimize_table_page
    lst = page.list
    original = _page_keys(dialog)
    assert len(original) > 4

    # No item accepts OnItem drops; only between-row insertion is allowed.
    for row in range(lst.count()):
        item = lst.item(row)
        assert item is not None
        assert not (item.flags() & Qt.ItemFlag.ItemIsDropEnabled)

    # Check gap geometry: top half of row 0 -> 0, bottom half -> 1, bottom of last -> count.
    r0 = lst.visualRect(lst.model().index(0, 0))
    assert lst._drop_row(r0.topLeft() + QPointF(10, 1).toPoint()) == 0
    assert lst._drop_row(r0.bottomLeft() - QPointF(-10, 1).toPoint()) == 1
    assert lst._drop_indicator_row is None
    assert lst._drop_line_y(0) is not None
    assert lst._drop_line_y(1) is not None
    assert lst._drop_line_y(lst.count()) is not None

    edited = []
    page.edited.connect(lambda: edited.append(True))

    # Drop row 3 directly onto the top half of row 0 -> lands at index 0, row 0 kept!
    moved_key = original[3]
    lst.setCurrentRow(3)
    lst._drag_source_row = 3
    drop_pos = QPointF(r0.center().x(), r0.top() + 2)
    event = QDropEvent(
        drop_pos,
        Qt.DropAction.MoveAction,
        QMimeData(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    # Simulate internal drag source (QDropEvent.source() reads Qt's widget pointer).
    assert lst._move_row_to_gap(3, lst._drop_row(drop_pos.toPoint()))
    after_top = _page_keys(dialog)
    assert len(after_top) == len(original)
    assert sorted(after_top) == sorted(original)
    assert after_top[0] == moved_key
    assert after_top[1] == original[0]
    assert edited

    # Drop row 0 past the bottom -> moves to last slot, nothing lost!
    assert lst._move_row_to_gap(0, lst.count())
    after_bottom = _page_keys(dialog)
    assert len(after_bottom) == len(original)
    assert sorted(after_bottom) == sorted(original)
    assert after_bottom[-1] == moved_key
    assert after_bottom[0] == original[0]

    # Verify external drop events are ignored and clear indicator.
    lst._set_drop_indicator_row(1)
    lst.dropEvent(event)
    assert lst._drop_indicator_row is None
    assert len(_page_keys(dialog)) == len(original)


def test_sweep_picker_uses_live_defaults_on_open_reset_and_apply(qtbot, pdk, tmp_path):
    from types import SimpleNamespace

    from longhaul.column_layout import SWEEP_COLUMN_IDS, SWEEP_CORE_METRICS

    w, _ = _window(qtbot, pdk, tmp_path)
    tab = w.sweep_tab
    plan = SimpleNamespace(x_param="length_um", spec=SimpleNamespace(
        group_by=[SimpleNamespace(param="layer")]))
    tab.results_table.set_points(plan, [], ["delay_rise_s"])
    dialog = tab.open_columns_dialog()
    page = dialog.sweep_table_page
    expected = {"status", "reason", "length_um", "layer", "delay_rise_s", *SWEEP_CORE_METRICS}

    def checked():
        return {item.data(Qt.ItemDataRole.UserRole) for i in range(page.list.count())
                if (item := page.list.item(i)).checkState() == Qt.CheckState.Checked}

    assert checked() == expected
    assert page.values()["sweep_column_order"] == []
    stage = page.list.item(SWEEP_COLUMN_IDS.index("n_stages"))
    stage.setCheckState(Qt.CheckState.Unchecked)
    dialog.reset_button.click()
    assert checked() == expected
    page.list.item(SWEEP_COLUMN_IDS.index("n_stages")).setCheckState(Qt.CheckState.Unchecked)
    dialog.apply_button.click()
    assert set(w.tech.cfg.sweep_hidden_columns) == set(SWEEP_COLUMN_IDS) - (expected - {"n_stages"})
    assert set(tab.results_table.column_layout()[1]) == set(w.tech.cfg.sweep_hidden_columns)

"""The Sweep tab: building, planning, saving and loading a sweep."""

import json
import threading
import time
from dataclasses import replace

import pytest
from helpers import canned_result, fake_solve, fake_sweep_solve, fake_tech, keep_alive
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog
from test_gui import make_fake

from longhaul import outputs
from longhaul.errors import Cancelled
from longhaul.gui import sweep_tab as sweep_tab_module
from longhaul.gui.jobs import Job
from longhaul.gui.main_window import MainWindow
from longhaul.sweep import pending_preview
from longhaul.sweep_plot import MIN_PLOT_WIDTH
from longhaul.sweep_spec import Axis, dump_sweep, load_sweep


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    return w


def test_the_window_has_solve_and_sweep_tabs(win):
    assert [win.main_tabs.tabText(i) for i in range(2)] == ["Solve", "Sweep"]


def test_sweep_plot_surfaces_are_dark_before_any_results(win):
    tab = win.sweep_tab
    tab.refresh_plots()
    name, panel = next(iter(tab.plot_panels.items()))
    dialog = tab.enlarge(name)
    try:
        bg = panel.plot.backgroundBrush().color()
        assert max(bg.redF(), bg.greenF(), bg.blueF()) < 0.25
        assert dialog.panel.plot.backgroundBrush().color() == bg
    finally:
        dialog.close()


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


def test_import_solve_tab_parameters_adds_no_sides_row(win):
    from longhaul.sweep_spec import PARAMS

    win.main_tabs.setCurrentIndex(1)
    win.sweep_tab.copy_button.click()
    assert "sides" not in win.sweep_tab.fixed_values()
    assert win.sweep_tab.fixed_table.rowCount() == len(PARAMS)


def choose(combo, param):
    """Pick a parameter by its raw name; the visible text is a label."""
    index = combo.findData(param)
    assert index >= 0, (param, [combo.itemData(i) for i in range(combo.count())])
    combo.setCurrentIndex(index)


def configure(tab, max_points=6):
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    tab._x.by_count.setChecked(True)
    tab._x.count.setValue(3)
    choose(tab.group_rows[0].param, "drive")
    tab.group_rows[0].values.setText("1, 4")
    tab.set_max_points(max_points)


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
    row = tab._fixed_row["supply_pin_ohms"]
    tab.fixed_table.item(row, 1).setText("lots")
    tab.plan_button.click()
    assert "Supply R" in tab.preview_label.text()


def test_layer_rules_show_only_when_layer_varies(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    choose(tab.x_combo, "length_um")
    assert not tab.rules_row.isVisibleTo(tab)
    choose(tab.group_rows[1].param, "layer")
    assert tab.rules_row.isVisibleTo(tab)


def test_save_and_load_round_trip(win, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    saved = tab.spec()
    tab.save_to(tmp_path / "s.toml")
    tab.set_max_points(99)
    choose(tab.group_rows[0].param, "(none)")
    tab.load_from(tmp_path / "s.toml")
    assert tab.spec() == saved


def test_big_floats_keep_every_digit_in_the_fixed_table(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.set_fixed({"supply_pin_ohms": 1234567.0, "shielded": True})
    row = tab._fixed_row["supply_pin_ohms"]
    assert tab.fixed_table.item(row, 1).text() == "1234567.0"
    assert tab.fixed_values()["shielded"] is True


def test_values_and_a_range_together_are_refused(win):
    from longhaul.errors import PlanError

    tab = win.sweep_tab
    configure(tab)
    tab.x_values.setText("1000, 2000")
    with pytest.raises(PlanError, match="Primary axis"):
        tab.spec()


def test_a_swept_parameter_is_not_also_fixed(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab, max_points=200)
    choose(tab.group_rows[1].param, "layer")
    fixed = tab.spec().fixed
    assert not {"length_um", "drive", "layer", "below_layer", "above_layer"} & set(fixed)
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
    choose(tab.x_combo, "width_factor")
    tab.x_from.setText("1.0")
    tab.x_to.setText("2.0")
    choose(tab.group_rows[0].param, "layer")
    choose(tab.group_rows[1].param, "below_scale")
    tab.group_rows[1].start.setText("1.0")
    tab.group_rows[1].stop.setText("1.2")
    tab.group_rows[1].count.setValue(3)
    tab.set_max_points(77)
    tab.below_check.setChecked(False)
    tab.above_check.setChecked(False)
    tab.outputs_list.item(1).setCheckState(Qt.CheckState.Checked)
    tab.set_fixed({"drive": 2, "supply_pin_ohms": 123.5, "end_load": True})
    saved = tab.spec()
    assert saved.below == "fox" and saved.above == "none" and saved.fixed["drive"] == 2
    tab.save_to(tmp_path / "s.toml")
    tab.set_spec(replace(
        saved, max_points=5, below="one_below", above="one_above", fixed={"drive": 4},
        x=Axis("length_um"), group_by=(), outputs=saved.outputs[:1]))
    tab.load_from(tmp_path / "s.toml")
    assert tab.spec() == saved


def test_a_loaded_sweep_keeps_its_sides(win):
    from longhaul.sides import SideRoutes
    from longhaul.sweep_spec import parse_sweep

    tab = win.sweep_tab
    sides = SideRoutes(period_ns=9.0, mode="same")
    loaded = parse_sweep({"sweep": {"x": {"param": "drive"}}})
    tab.set_spec(replace(loaded, sides=sides))
    assert tab.spec().sides == sides


def test_the_tab_has_inline_side_routes(win):
    tab = win.sweep_tab
    assert tab.side_routes.plan_view is None
    assert tab.side_routes.settings().mode == "opposite"
    assert tab.side_routes.settings().left.mode == "opposite"
    assert tab.side_routes.settings().right.mode == "opposite"


def test_spec_carries_the_entered_settings(win):
    from longhaul.sides import SideRoutes

    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    combo = tab.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    tab.side_routes.phase_spin.setValue(45.0)

    # The entered values land in the spec: side routes are always simulated.
    assert tab.spec().sides == SideRoutes(mode="same", phase_deg=45.0)


def test_loading_a_study_sets_the_editor(win):
    from longhaul.sides import SideRoutes
    from longhaul.sweep_spec import parse_sweep

    tab = win.sweep_tab
    sides = SideRoutes(period_ns=9.0, mode="same", phase_deg=45.0, stagger=0.1)
    tab.set_spec(replace(parse_sweep({"sweep": {"x": {"param": "drive"}}}),
                         sides=sides))

    assert tab.side_routes.settings() == sides
    assert tab.side_routes.period_spin.value() == 9.0


def test_import_copies_the_solve_settings(win):
    tab = win.sweep_tab
    combo = win.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))

    tab.copy_from_main()

    assert tab.side_settings() == win.side_settings()


def test_edits_after_import_stay_in_their_tab(win):
    tab = win.sweep_tab
    combo = win.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    main_before = win.side_settings()
    tab.copy_from_main()
    assert tab.side_settings() == main_before

    tab_combo = tab.side_routes.mode_combo
    tab_combo.setCurrentIndex(tab_combo.findData("opposite"))
    assert tab.side_settings().mode == "opposite"
    assert win.side_settings() == main_before

    combo.setCurrentIndex(combo.findData("static0"))
    assert tab.side_settings().mode == "opposite"


def test_shielded_fixed_disables_and_axis_enables_the_switching_group(win):
    from longhaul.sweep_spec import parse_sweep

    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    assert tab.side_routes.mode_combo.isEnabled()
    assert not tab.side_routes.shielded_check.isEnabled()
    tab.set_fixed({"shielded": True})
    assert tab.side_routes.shielded_check.isChecked()
    assert not tab.side_routes.mode_combo.isEnabled()
    assert not tab.side_routes.phase_spin.isEnabled()
    assert not tab.side_routes.timing_combo.isEnabled()
    assert tab.side_routes.mode_combo.isVisibleTo(tab.side_routes)
    tab.set_fixed({"shielded": False})
    assert tab.side_routes.mode_combo.isEnabled()
    tab.set_spec(parse_sweep({"sweep": {
        "x": {"param": "shielded", "values": [False, True]}}}))
    assert tab.side_routes.mode_combo.isEnabled()
    assert not tab.side_routes.shielded_check.isEnabled()


def test_a_side_edit_is_a_draft_edit(win):
    tab = win.sweep_tab
    configure(tab)
    before = tab.revision

    tab.side_routes.period_spin.setValue(9.0)
    assert tab.revision != before


def test_study_file_round_trip_through_the_tab(win, tmp_path):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    combo = tab.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    tab.side_routes.phase_spin.setValue(45.0)
    saved = tab.spec().sides
    path = tmp_path / "sweep.toml"
    tab.save_to(path)

    combo.setCurrentIndex(combo.findData("opposite"))
    tab.load_from(path)
    assert tab.spec().sides == saved


def test_a_file_with_an_unknown_key_leaves_the_tab_unchanged(win, tmp_path, monkeypatch):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    before = tab.spec()
    bad = tmp_path / "bad.toml"
    bad.write_text(tab_text(tab).replace("[sweep]\n", "[sweep]\nbogus = 1\n"))
    _load_via_dialog(tab, monkeypatch, bad)
    assert "bogus" in tab.status_label.text()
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
                     .replace('below = "one_below"', 'below = "nowhere"')
                     .replace("max_points = 6", "max_points = 9"))
    _load_via_dialog(tab, monkeypatch, other)
    assert "below" in tab.status_label.text()
    assert tab.spec() == before and tab.x_combo.currentData() == "length_um"


def test_primary_count_survives_gui_load(win, tmp_path):
    from longhaul.errors import PlanError

    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("2000")
    tab._x.by_count.setChecked(True)
    tab._x.count.setValue(1500)
    assert tab.spec().x.count == 1500
    path = tmp_path / "count.toml"
    tab.save_to(path)
    assert load_sweep(path).x.count == 1500
    # Loading it back keeps the count instead of clamping it to the old maximum.
    tab.set_spec(load_sweep(path))
    assert tab.spec().x.count == 1500

    before = tab.spec()
    too_many = replace(before, x=replace(
        before.x, count=tab._x.count.maximum() + 1))
    with pytest.raises(PlanError, match=r"sweep\.x\.count"):
        tab.set_spec(too_many)
    assert tab.spec() == before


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
    tab.set_max_points(99)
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
    assert len(tab.points) == 6 and tab.status_label.text().startswith("Done: 6 points finished")
    assert tab.plot_panels["delay_base_s"].has_data()
    assert len(tab.plot_panels["delay_base_s"]._plotted) == 6
    (run,) = (win.tech.cache_dir / "sweeps").iterdir()
    assert len((run / "points.csv").read_text().splitlines()) == 7


def test_running_status_counts_active_simulations(qtbot, pdk, tmp_path):
    from longhaul.compute import LOCAL, ComputeBudget

    tech = fake_tech(pdk, tmp_path)
    tech.workers = 2
    client = ComputeBudget(local=2).client("sweep", interactive=False)
    tech.client = lambda: client
    started, release = threading.Event(), threading.Event()

    def solve(tech_, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
              **kwargs):
        with tech_.client().slot(LOCAL, cancel):
            started.set()
            release.wait(5)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0, sweep_solve_fn=solve)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    try:
        assert started.wait(5)
        qtbot.waitUntil(
            lambda: w.sweep_tab.status_label.text().startswith(
                "0 of 6 finished · 2 of 2 ngspice jobs running · "),
            timeout=5000)
        job = w.jobs.job("sweep")
        assert job is not None and job.progress == (
            "0 of 6 finished · 2 of 2 ngspice jobs running")
    finally:
        release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)


def test_running_status_throttles_to_at_most_once_per_second(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    tab = w.sweep_tab
    tab._total = 10
    tab._capacity = 4
    tab._last_status_at = 0.0
    repaints = []
    orig = tab.status_label.setText
    tab.status_label.setText = lambda t: (repaints.append(t), orig(t))  # type: ignore[method-assign]

    tab._simulations = 1
    tab._set_running_status()
    assert len(repaints) == 1
    # Rapid burst inside 1 second is suppressed and deferred to _status_timer.
    for sims in (2, 3, 4):
        tab._simulations = sims
        tab._set_running_status()
    assert len(repaints) == 1
    assert tab._status_timer.isActive()
    # Once >= 1 second has elapsed, the flush updates once with the latest value.
    tab._last_status_at -= 1.05
    tab._status_timer.stop()
    tab._set_running_status()
    assert len(repaints) == 2
    assert "4 of 4 ngspice jobs running" in repaints[-1]


def test_stop_kills_an_in_flight_simulation(qtbot, pdk, tmp_path):
    started = threading.Event()
    cancelled = threading.Event()

    def gated(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        started.set()
        deadline = time.monotonic() + 5
        while not (cancel is not None and cancel.cancelled) \
                and time.monotonic() < deadline:
            time.sleep(0.01)
        if cancel is not None and cancel.cancelled:
            cancelled.set()
            raise Cancelled("stopped")
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=gated)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    assert started.wait(5)
    assert w.cancel_button.text() == "Stop sweep"
    w.cancel_button.click()
    assert cancelled.wait(2), "the in-flight simulation did not see its cancel token set"
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert w.sweep_tab.status_label.text().startswith("Stopped after 0 of 6 finished")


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
    w.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert [p.status for p in w.sweep_tab.points][:2] == ["met", "met"]
    assert w.sweep_tab.status_label.text().startswith("Stopped after 2 of 6 finished")


def test_the_main_tab_solves_during_a_sweep(qtbot, pdk, tmp_path):
    release, main_calls = threading.Event(), []
    fake, _ = blocking_solve(release, after=0)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(main_calls), debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: len(main_calls) == 1)
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: w.sweep_tab.running, timeout=5000)
    # An edit now solves at once, beside the still-running sweep.
    w.length_edit.setText("4321")
    qtbot.waitUntil(lambda: len(main_calls) == 2, timeout=5000)
    assert main_calls[-1].length_um == 4321.0
    assert w.sweep_tab.running
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert len(main_calls) == 2 and main_calls[-1].length_um == 4321.0


@pytest.mark.parametrize("cancel_first", [False, True])
def test_a_manual_solve_keeps_running_during_a_study_with_auto_off(
        qtbot, pdk, tmp_path, cancel_first):
    release_solve = threading.Event()
    release_study = threading.Event()
    solve_calls = []
    study_calls = []

    def manual(tech, route, max_tran_ns, cancel=None, progress=None):
        solve_calls.append(route)
        if len(solve_calls) == 2:
            release_solve.wait(5)
            if cancel is not None and cancel.cancelled:
                return canned_result(route, max_tran_ns, status="cancelled")
        return canned_result(route, max_tran_ns)

    def study(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        study_calls.append(route)
        if len(study_calls) == 1:
            release_study.wait(5)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=manual, debounce_ms=0,
                   sweep_solve_fn=study)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: len(solve_calls) == 1 and w.solve_state == "met", timeout=5000)
    w.auto_update_check.setChecked(False)
    w.length_edit.setText("4000")
    w.run_button.click()
    qtbot.waitUntil(lambda: len(solve_calls) == 2 and w.solve_state == "running", timeout=5000)
    if cancel_first:
        w.cancel_button.click()

    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: w.sweep_tab.running, timeout=5000)
    # The study neither cancels nor pauses the running manual solve.
    solve_job = w.jobs.job("solve")
    assert solve_job is not None and solve_job.token.cancelled is cancel_first
    # With Auto update off, editing still does not start a solve by itself.
    w.length_edit.setText("4321")
    qtbot.wait(100)
    assert len(solve_calls) == 2

    # The solve finishes beside the still-blocked study; the edit made
    # during it superseded its snapshot, and Auto update off leaves the
    # new inputs pending rather than restarting.
    release_solve.set()
    qtbot.waitUntil(lambda: w.jobs.job("solve") is None, timeout=5000)
    assert w.sweep_tab.running
    release_study.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    assert len(solve_calls) == 2
    assert w.solve_state == "pending"


def test_the_sweep_tab_cancel_cancels_only_the_sweep_with_solve_in_front(
        qtbot, pdk, tmp_path):
    release_solve = threading.Event()
    release_study = threading.Event()
    solve_calls = []

    def manual(tech, route, max_tran_ns, cancel=None, progress=None):
        solve_calls.append(route)
        if len(solve_calls) == 2:
            release_solve.wait(5)
            if cancel is not None and cancel.cancelled:
                return canned_result(route, max_tran_ns, status="cancelled")
        return canned_result(route, max_tran_ns)

    def study(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        release_study.wait(5)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=manual, debounce_ms=0,
                   sweep_solve_fn=study)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: len(solve_calls) == 1 and w.solve_state == "met",
                    timeout=5000)
    w.length_edit.setText("4000")
    w.run_button.click()
    qtbot.waitUntil(lambda: len(solve_calls) == 2 and w.solve_state == "running",
                    timeout=5000)
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: w.sweep_tab.running, timeout=5000)

    # The Sweep tab's own Cancel names its mode, even from the Solve tab.
    w.main_tabs.setCurrentIndex(0)
    w.sweep_tab.cancel()
    sweep_job = w.jobs.job("sweep")
    solve_job = w.jobs.job("solve")
    assert sweep_job is not None and sweep_job.token.cancelled
    assert solve_job is not None and not solve_job.token.cancelled

    release_solve.set()
    qtbot.waitUntil(lambda: w.jobs.job("solve") is None, timeout=5000)
    release_study.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)


def test_closing_cancels_both_but_cancelling_the_study_spares_the_solve(qtbot, pdk, tmp_path):
    def interrupted_window():
        release_solve = threading.Event()
        release_study = threading.Event()
        solve_calls = []

        def manual(tech, route, max_tran_ns, cancel=None, progress=None):
            solve_calls.append(route)
            if len(solve_calls) == 2:
                release_solve.wait(5)
                if cancel is not None and cancel.cancelled:
                    return canned_result(route, max_tran_ns, status="cancelled")
            return canned_result(route, max_tran_ns)

        def study(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
            release_study.wait(5)
            return canned_result(route, max_tran_ns, sweep_id=sweep_id)

        w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=manual, debounce_ms=0,
                       sweep_solve_fn=study)
        qtbot.addWidget(keep_alive(w))
        qtbot.waitUntil(lambda: len(solve_calls) == 1 and w.solve_state == "met",
                       timeout=5000)
        w.auto_update_check.setChecked(False)
        w.length_edit.setText("4000")
        w.run_button.click()
        qtbot.waitUntil(lambda: len(solve_calls) == 2 and w.solve_state == "running",
                       timeout=5000)
        w.main_tabs.setCurrentIndex(1)
        configure(w.sweep_tab)
        w.sweep_tab.run_button.click()
        qtbot.waitUntil(lambda: w.sweep_tab.running, timeout=5000)
        return w, release_solve, release_study, solve_calls

    # Closing the window cancels the solve running beside the study too.
    w, release_solve, release_study, solve_calls = interrupted_window()
    solve_job = w.jobs.job("solve")
    assert solve_job is not None and not solve_job.token.cancelled
    threading.Timer(0.05, lambda: (release_solve.set(), release_study.set())).start()
    w.close()
    qtbot.wait(200)
    assert len(solve_calls) == 2 and solve_job.token.cancelled

    # Cancelling the study (the front tab) leaves the solve to finish.
    w, release_solve, release_study, solve_calls = interrupted_window()
    w.cancel_front_job()
    release_solve.set()
    release_study.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert len(solve_calls) == 2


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


def test_enlarged_plot_renders_with_legend_and_selection(win, qtbot):
    win.show()
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.add_metric("n_stages")
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    dialog = win.sweep_tab.enlarge("n_stages")
    assert dialog.panel.has_data()
    assert dialog.legend.isVisible()
    dialog.close()


def test_sweep_finished_on_a_hidden_tab_redraws_when_shown(win, qtbot):
    win.show()
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    win.main_tabs.setCurrentIndex(0)  # leave the sweep running behind Solve
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    qtbot.wait(100)

    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    qtbot.waitUntil(
        lambda: bool(tab.plot_panels) and all(p.has_data() for p in tab.plot_panels.values()),
        timeout=5000,
    )
    assert not tab._redraw_pending


def test_clicking_a_plot_point_selects_row_and_highlights_all_panels(win, qtbot):
    win.show()
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.add_metric("n_stages")
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    tab = win.sweep_tab
    target = tab.points[0]
    dialog = tab.enlarge("n_stages")
    try:
        tab.plot_panels["n_stages"].pointClicked.emit(target)
        selected = tab.results_table.selected_point()
        assert selected is not None
        assert selected.point == target.point
        for panel in (*tab.plot_panels.values(), dialog.panel):
            assert len(panel._selection_ring.getData()[0]) == 1
        tab.plot_panels["n_stages"].pointClicked.emit(None)
        assert tab.results_table.selected_point() is None
        assert not tab.results_table.solve_button.isEnabled()
        for panel in (*tab.plot_panels.values(), dialog.panel):
            assert len(panel._selection_ring.getData()[0]) == 0
    finally:
        dialog.close()


def test_export_writes_pngs_csv_and_html(win, qtbot, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    win.sweep_tab.export_to(tmp_path / "exp")
    names = {p.name for p in (tmp_path / "exp").iterdir()}
    assert {"points.csv", "sweep.toml", "index.html", "delay_base_s.png"} <= names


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
    assert not win.jobs.busy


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
    worker = w.sweep_tab._worker
    assert worker.receivers(worker.phase) > 0
    w.sweep_tab.shutdown()
    assert worker.receivers(worker.phase) == 0
    text, count = w.sweep_tab.status_label.text(), len(w.sweep_tab.points)
    qtbot.wait(100)
    assert not w.jobs.busy
    assert (w.sweep_tab.status_label.text(), len(w.sweep_tab.points)) == (text, count)


def test_a_parameter_used_twice_is_refused_in_the_preview(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    choose(tab.x_combo, "drive")
    tab._x.values.setText("1, 4")
    choose(tab.group_rows[0].param, "drive")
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
    with qtbot.waitExposed(win):
        win.show()
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    choose(tab.group_rows[0].param, "below_layer")
    tab._x.count.setValue(6)
    tab.set_max_points(500)
    tab.plan_button.click()
    assert tab.plan is not None and len(tab.plan.skipped) > 20
    win.repaint()
    qtbot.wait(50)
    assert tab.controls_scroll.height() > 300
    assert tab.preview_label.text().count("\n") < 20


# --- Task 11: plan, geometry, run and plots together ---------------------------


def test_a_new_study_starts_with_delay_and_loaded_selections_survive(win, tmp_path):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    assert tab.chosen_metrics() == ("delay_base_s",)
    spec = replace(tab.spec(), outputs=("n_stages", "energy_cycle_j"))
    path = tmp_path / "s.toml"
    path.write_text(dump_sweep(spec))
    tab.load_from(path)
    assert tab.chosen_metrics() == ("n_stages", "energy_cycle_j")


def test_metrics_are_added_one_at_a_time(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    tab.add_metric("n_stages")
    tab.add_metric("n_stages")
    assert tab.chosen_metrics() == ("delay_base_s", "n_stages")
    assert set(tab.plot_panels) == {"delay_base_s", "n_stages"}


def test_grouping_sits_behind_the_first_axis(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    assert tab.group_rows[0].isHidden()
    tab.add_group_button.click()
    assert not tab.group_rows[0].isHidden()
    choose(tab.group_rows[0].param, "drive")
    tab.group_rows[0].values.setText("1, 4")
    assert [a.param for a in tab.spec().group_by] == ["drive"]


def test_a_loaded_grouping_is_shown(win, tmp_path):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.save_to(tmp_path / "s.toml")
    choose(tab.group_rows[0].param, "(none)")
    tab.group_rows[0].hide()
    tab.load_from(tmp_path / "s.toml")
    assert not tab.group_rows[0].isHidden()
    assert tab.group_rows[0].chosen() == "drive"


def test_numeric_axes_offer_explicit_range_and_list_modes(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "length_um")
    assert [tab._x.mode.itemText(i) for i in range(tab._x.mode.count())] == ["Range", "List"]
    assert not tab._x.range_box.isHidden() and tab._x.values.isHidden()
    tab._x.set_mode("List")
    assert tab._x.values.isHidden() is False and tab._x.range_box.isHidden()
    tab._x.values.setText("1000, 2000")
    assert tab._x.axis("length_um", "sweep.x", with_count=False).values == (1000.0, 2000.0)


def test_a_mode_change_clears_the_other_editor(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab._x.set_mode("List")
    assert tab._x.start.text() == "" and tab._x.stop.text() == ""
    assert tab._x.axis("length_um", "sweep.x", with_count=False) == Axis("length_um")


def test_categorical_axes_offer_typed_choices(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.group_rows[0].param, "layer")
    row = tab.group_rows[0]
    assert [row.choices.item(i).text() for i in range(row.choices.count())] == \
        list(win.tech.stack.names())
    assert not row.choices.isHidden() and row.values.isHidden()
    row.choices.item(0).setCheckState(Qt.CheckState.Checked)
    assert row.axis("sweep.group_by[0]").values == ("Metal1",)


def test_the_parameter_table_shows_fixed_values_and_swept_rows(win):
    from PyQt6.QtCore import Qt

    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    # One table is always visible; there is no Edit toggle or separate summary.
    assert not tab.fixed_table.isHidden()
    assert not hasattr(tab, "fixed_summary") and not hasattr(tab, "edit_fixed_button")

    # The primary axis starts on length, so its row is read-only and shows the
    # numeric axis as from:to:step.
    tab._x.start.setText("1000")
    tab._x.stop.setText("3000")
    tab._x.changed.emit()
    length_value = tab.fixed_table.item(tab._fixed_row["length_um"], 1)
    assert not length_value.flags() & Qt.ItemFlag.ItemIsEditable
    # Number of points is the default sampling mode: five samples.
    assert length_value.text() == "1000:3000:500"
    tab._x.by_count.setChecked(True)
    assert length_value.text() == "1000:3000:500"
    # ...and a step size is the other; both endpoints stay in range.
    tab._x.by_step.setChecked(True)
    tab._x.step.setText("100")
    assert tab._x.axis("length_um", "sweep.x", with_count=False).step == 100.0
    assert length_value.text() == "1000:3000:100"

    # A parameter that is not swept stays editable and holds the fixed value.
    tab.set_fixed({"supply_pin_ohms": 4321.0})
    supply = tab.fixed_table.item(tab._fixed_row["supply_pin_ohms"], 1)
    assert supply.flags() & Qt.ItemFlag.ItemIsEditable
    assert supply.text() == "4321.0"

    assert tab.copy_button.text() == "Import Solve tab parameters"
    win.length_edit.setText("5000")
    tab.copy_button.click()
    assert tab.fixed_values()["length_um"] == 5000.0


def test_the_plan_shows_the_actual_below_and_above_of_every_layer(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "layer")
    tab._x.values.setText("Metal2")
    tab.below_combo.setCurrentText("Metal1")
    tab.plan_button.click()
    text = tab.geometry_label.text()
    assert "Metal2: layer below Metal1" in text
    assert "skipped" not in text


def test_a_layer_axis_with_a_concrete_plane_shows_an_inline_error_and_disables_run(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "layer")
    tab._x.values.setText("Metal2, Metal1, Metal3")
    tab.below_combo.setCurrentText("Metal1")
    tab.plan_button.click()
    text = tab.preview_label.text()
    assert "Routing layer is free but Metal below is fixed to Metal1" in text
    assert "Metal1, Metal3 dropped" in text and "lock the layer" in text
    assert not tab.run_button.isEnabled()

    tab.below_combo.setCurrentText("One below")
    tab.plan_button.click()
    assert "Routing layer is free" not in tab.preview_label.text()
    assert tab.run_button.isEnabled()


def test_a_fixed_layer_shows_its_actual_below_and_above(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    tab.plan_button.click()
    route = tab.plan.routes[0].route
    assert route.below_layer in tab.geometry_label.text()
    assert route.above_layer in tab.geometry_label.text()


def test_the_run_summary_sits_beside_run_sweep(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    text = tab.summary_label.text()
    for word in ("routes", "points", "cached", "skipped", "elapsed"):
        assert word in text
    assert tab.run_button.text() == "Run sweep"
    host = tab.summary_label.parentWidget()
    assert tab.run_button.parentWidget() is host
    assert tab.plan_button.parentWidget() is host


def test_planning_and_running_keep_independent_spec_snapshots(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.plan_button.click()
    planned = tab.plan
    tab.set_max_points(12)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.plan is planned and tab.plan.spec.max_points == 6
    assert tab.last_run.plan.spec.max_points == 12
    tab.set_max_points(30)
    assert tab.plan.spec.max_points == 6 and tab.last_run.plan.spec.max_points == 12


def test_editing_the_draft_cannot_relabel_or_export_the_run_as_current(win, qtbot, tmp_path):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.run_is_current and tab.draft_label.text() == ""
    tab.set_max_points(9)
    assert not tab.run_is_current
    assert "draft" in tab.draft_label.text().lower()
    assert tab.status_label.text().startswith("Done: 6 points finished")
    tab.export_to(tmp_path / "exp")
    exported = load_sweep(tmp_path / "exp" / "sweep.toml")
    assert exported.max_points == 6
    assert exported.provenance is not None
    assert (tmp_path / "exp" / "points.csv").exists()


def test_a_later_failed_run_leaves_the_completed_export_coherent(win, qtbot, tmp_path,
                                                                monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    good = tab.last_run

    def boom(*a, **k):
        raise OSError("no room left")
    monkeypatch.setattr(sweep_tab_module, "new_sweep_dir", boom)
    tab.set_max_points(8)
    tab.run_button.click()
    assert tab.status_label.text().startswith("error: ")
    assert tab.last_run is good
    tab.export_to(tmp_path / "exp")
    assert load_sweep(tmp_path / "exp" / "sweep.toml").max_points == 6


def test_failed_sweep_worker_restores_the_previous_plots(win, qtbot, tmp_path, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    good = tab.last_run
    assert good.points

    def fail_manifest(*args, **kwargs):
        raise OSError("cannot write manifest")

    monkeypatch.setattr(sweep_tab_module, "write_sweep_toml", fail_manifest)
    tab.set_spec(replace(good.spec, outputs=("n_stages",)))
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert "cannot write manifest" in tab.status_label.text()
    assert tab.last_run is good
    assert tuple(tab.plot_panels) == ("n_stages",)
    assert tab.plot_panels["n_stages"].has_data()
    tab.export_to(tmp_path / "export")
    assert load_sweep(tmp_path / "export" / "sweep.toml").outputs == good.spec.outputs


def test_a_cancelled_run_exports_its_partial_output(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=2)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: len(w.sweep_tab.points) == 2, timeout=5000)
    w.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    w.sweep_tab.export_to(tmp_path / "exp")
    rows = (tmp_path / "exp" / "points.csv").read_text().splitlines()
    assert len(rows) - 1 == len(w.sweep_tab.points)
    assert (tmp_path / "exp" / "index.html").exists()
    assert load_sweep(tmp_path / "exp" / "sweep.toml").provenance is not None


def test_the_plot_grid_fits_the_window_width_with_four_metrics(win, qtbot):
    win.resize(1200, 760)
    with qtbot.waitExposed(win):
        win.show()
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    for name in ("delay_base_s", "n_stages", "energy_cycle_j", "area_um2"):
        tab.add_metric(name)
    tab.refresh_plots()
    qtbot.wait(50)
    assert len(tab.plot_panels) == 4
    assert tab.plot_columns() == 2
    assert min(c.width() for c in tab.plot_panels.values()) >= MIN_PLOT_WIDTH
    assert tab.plot_grid_width() <= tab.plot_viewport_width() + 1


def test_adding_a_second_metric_redistributes_plot_width_evenly(win, qtbot):
    win.resize(1500, 760)
    with qtbot.waitExposed(win):
        win.show()
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.refresh_plots()
    first = next(iter(tab.plot_panels.values()))
    qtbot.waitUntil(lambda: first.width() > 2 * MIN_PLOT_WIDTH)

    tab.add_metric("ir_drop_pct")
    assert len(tab.plot_panels) == 2
    assert tab.plot_columns() == 2
    second = tab.plot_panels["ir_drop_pct"]
    qtbot.waitUntil(lambda: first.width() + second.width() <= tab.plot_viewport_width())
    assert abs(first.width() - second.width()) <= 1

    for row in range(tab.outputs_list.count()):
        item = tab.outputs_list.item(row)
        if item.data(Qt.ItemDataRole.UserRole) == "ir_drop_pct":
            item.setCheckState(Qt.CheckState.Unchecked)
            break
    assert len(tab.plot_panels) == 1
    qtbot.waitUntil(lambda: first.width() > 2 * MIN_PLOT_WIDTH)


def test_the_legend_takes_no_space_until_there_is_something_to_say(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    assert tab.legend_widget.isHidden()
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert not tab.legend_widget.isHidden()


def test_enlarge_is_an_explicit_action_that_keeps_the_output_name(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.add_metric("n_stages")
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.enlarge_combo.setCurrentText(outputs.by_name("n_stages").label)
    tab.enlarge_button.click()
    dialog = tab.findChild(QDialog)
    assert dialog is not None and dialog.isVisible()
    assert dialog.windowTitle() == outputs.by_name("n_stages").label


def test_adding_plot_metrics_after_sweep_is_instant_without_resweep(qtbot, pdk, tmp_path):
    calls = []

    def counting_sweep_solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append(route)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=counting_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    with qtbot.waitExposed(w):
        w.show()
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running and w.solve_state == "met", timeout=5000)
    qtbot.wait(50)
    assert len(calls) == 6
    assert tuple(tab.plot_panels) == ("delay_base_s",)
    delay_panel = tab.plot_panels["delay_base_s"]
    geometry_before = tab.geometry_label.text()
    preview_before = tab.preview_label.text()
    count_before = tab.point_count_label.text()
    preview_height_before = tab.preview_scroll.height()
    controls_height_before = tab.controls_scroll.height()

    # Ticking extra metrics plots them immediately from the completed sweep,
    # without triggering a re-plan or bouncing the left-column layout.
    tab.add_metric("n_stages")
    for i in range(tab.outputs_list.count()):
        item = tab.outputs_list.item(i)
        if item.data(Qt.ItemDataRole.UserRole) == "delay_per_um_s":
            item.setCheckState(Qt.CheckState.Checked)
            break
    assert tab.point_count_label.text() == count_before
    assert tab.preview_scroll.height() == preview_height_before
    assert tab.controls_scroll.height() == controls_height_before
    qtbot.wait(220)  # longer than COUNT_MS so any delayed re-plan bounce would show up

    assert len(calls) == 6
    assert not tab.running
    assert tuple(tab.plot_panels) == ("delay_base_s", "delay_per_um_s", "n_stages")
    assert tab.plot_panels["delay_base_s"] is delay_panel
    for name in ("delay_base_s", "delay_per_um_s", "n_stages"):
        assert tab.plot_panels[name].has_data(), name
    assert tab.run_is_current and tab.draft_label.text() == ""
    assert tab.geometry_label.text() == geometry_before
    assert tab.preview_label.text() == preview_before
    assert tab.point_count_label.text() == count_before
    assert tab.preview_scroll.height() == preview_height_before
    assert tab.controls_scroll.height() == controls_height_before
    assert not tab._count_timer.isActive()
    assert tab.enlarge_button.isEnabled()
    assert [tab.enlarge_combo.itemData(i) for i in range(tab.enlarge_combo.count())] == [
        "delay_base_s", "delay_per_um_s", "n_stages"]

    # Export includes the newly added plots.
    exp_dir = tmp_path / "exp"
    tab.export_to(exp_dir)
    exported_names = {p.name for p in exp_dir.iterdir()}
    assert {"delay_base_s.png", "n_stages.png", "delay_per_um_s.png", "index.html"} <= exported_names

    # Unchecking all metrics hides plots and legend; re-checking restores immediately.
    for i in range(tab.outputs_list.count()):
        tab.outputs_list.item(i).setCheckState(Qt.CheckState.Unchecked)
    assert tab.plot_panels == {}
    assert not tab.enlarge_button.isEnabled()
    assert not tab.enlarge_combo.isEnabled()
    assert tab.legend_widget.isHidden()
    assert not tab.plot_hint.isHidden()
    assert tab.geometry_label.text() == geometry_before
    assert tab.preview_label.text() == preview_before
    assert tab.point_count_label.text() == count_before
    assert tab.preview_scroll.height() == preview_height_before
    assert tab.controls_scroll.height() == controls_height_before
    assert tab.draft_label.text() == ""

    tab.add_metric("delay_late_s")
    assert tuple(tab.plot_panels) == ("delay_late_s",)
    assert tab.enlarge_button.isEnabled()
    assert not tab.legend_widget.isHidden()
    assert tab.plot_panels["delay_late_s"].has_data()
    assert len(calls) == 6


def test_adding_metric_while_running_is_included_at_completion(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=2)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: len(tab.points) == 2, timeout=5000)

    tab.add_metric("n_stages")
    assert tuple(tab.plot_panels) == ("delay_base_s", "n_stages")

    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tuple(tab.plot_panels) == ("delay_base_s", "n_stages")
    for name in ("delay_base_s", "n_stages"):
        assert tab.plot_panels[name].has_data(), name


def test_added_metrics_after_sweep_survive_capture_and_restore(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    tab.add_metric("n_stages")
    state = tab.capture_state()

    w2 = MainWindow(fake_tech(pdk, tmp_path / "other"), solve_fn=fake_solve, debounce_ms=0,
                    sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w2))
    w2.sweep_tab.restore_state(state)
    tab2 = w2.sweep_tab
    assert tab2.chosen_metrics() == ("delay_base_s", "n_stages")
    assert tuple(tab2.plot_panels) == ("delay_base_s", "n_stages")
    assert tab2.run_is_current and tab2.draft_label.text() == ""
    for name in ("delay_base_s", "n_stages"):
        assert tab2.plot_panels[name].has_data(), name


def test_a_preview_for_an_older_revision_is_discarded(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.plan_button.click()
    qtbot.waitUntil(lambda: not tab.preview_busy, timeout=5000)
    shown = tab.preview_label.text()
    tab._on_preview(tab.revision - 1, ["a stale preview"])
    assert tab.preview_label.text() == shown


def test_importing_solve_invalidates_sweep_preview_and_revision(win, qtbot, tmp_path,
                                                                monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.set_fixed({"layer": "Metal3", "below_layer": "Metal2", "above_layer": "Metal4"})
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    good = tab.last_run
    assert good is not None and all(r.route.layer == "Metal3" for r in good.plan.routes)

    entered, release = threading.Event(), threading.Event()

    def preview(tech, plan, cancel=None):
        if not entered.is_set():
            entered.set()
            release.wait(5)
        return replace(pending_preview(plan), seconds=91, known=True)

    monkeypatch.setattr(sweep_tab_module, "preview", preview)
    tab.plan_button.click()
    qtbot.waitUntil(entered.is_set, timeout=5000)
    old_worker, old_revision = tab._preview_worker, tab.revision
    assert old_worker is not None

    # Import Solve's Metal2 route while the Metal3 preview is still running.
    win.layer_slider.setValue("Metal2")
    tab.copy_from_main()
    assert tab.revision != old_revision
    assert old_worker.token.cancelled
    assert tab.last_run is good
    assert not tab.run_is_current and "Draft" in tab.draft_label.text()
    assert "Metal3" not in tab.geometry_label.text()
    assert "6 routes" not in tab.preview_label.text()
    shown_preview = tab.preview_label.text()

    release.set()
    qtbot.waitUntil(lambda: not old_worker.isRunning(), timeout=5000)
    qtbot.wait(100)
    # The old preview can never be accepted as the current draft's answer.
    assert tab.preview_label.text() == shown_preview

    tab.plan_button.click()
    qtbot.waitUntil(lambda: not tab.preview_busy, timeout=5000)
    assert tab.plan is not None and tab.plan.routes[0].route.layer == "Metal2"
    assert "Metal2" in tab.geometry_label.text()

    # The retained run's export still describes the Metal3 snapshot it ran.
    tab.export_to(tmp_path / "export")
    assert load_sweep(tmp_path / "export" / "sweep.toml").fixed["layer"] == "Metal3"


@pytest.mark.parametrize("action", ["plan_button", "run_button"])
def test_replacing_a_slow_preview_returns_without_waiting(win, qtbot, monkeypatch, action):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    entered = threading.Event()
    release = threading.Event()

    def preview(tech, plan, cancel=None):
        if not entered.is_set():
            entered.set()
            release.wait(2)
            seconds = 91
        else:
            seconds = 13
        return replace(pending_preview(plan), seconds=seconds, known=True)

    monkeypatch.setattr(sweep_tab_module, "preview", preview)
    tab.plan_button.click()
    retired = tab._preview_worker
    try:
        qtbot.waitUntil(entered.is_set)
        getattr(tab, action).click()
        assert retired.token.cancelled
        assert retired.isRunning(), "replacing the preview blocked until it finished"
        qtbot.waitUntil(lambda: "about 13 s" in tab.preview_label.text())
        if action == "run_button":
            qtbot.waitUntil(lambda: not tab.running)
            assert "about 13 s" in tab.summary_label.text()
        assert retired in tab.stop_previews()
    finally:
        release.set()
        retired.wait(5000)
    qtbot.waitUntil(lambda: retired not in tab.stop_previews())
    assert "about 13 s" in tab.preview_label.text()


def test_run_shows_the_geometry_and_estimate_of_its_plan(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    route = tab.last_run.plan.routes[0].route
    assert route.below_layer in tab.geometry_label.text()
    assert route.above_layer in tab.geometry_label.text()
    assert "6 points" in tab.preview_label.text()
    assert "about 12 s" in tab.preview_label.text()
    assert "about 12 s" in tab.summary_label.text()


def test_sweep_rejects_a_plan_changed_by_fresh_technology(win, qtbot, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    fresh = fake_tech(win.tech, win.tech.cache_dir)
    fresh.cfg = replace(fresh.cfg, length_step_um=1250)
    monkeypatch.setattr(Job, "technology", lambda job, tech: fresh, raising=False)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert "technology changed" in tab.status_label.text()
    assert not tab.points


def test_sweep_solve_and_estimate_use_the_same_fresh_technology(win, qtbot, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    fresh = fake_tech(win.tech, win.tech.cache_dir)
    seen = []
    monkeypatch.setattr(Job, "technology", lambda job, tech: fresh, raising=False)

    def solve(tech, route, limit, **kwargs):
        seen.append(tech)
        return fake_sweep_solve(tech, route, limit, **kwargs)

    def preview(tech, plan, cancel=None):
        seconds = 19 if tech is fresh else 31
        return replace(pending_preview(plan), seconds=seconds, known=True)

    monkeypatch.setattr(tab, "solve_fn", solve)
    monkeypatch.setattr(sweep_tab_module, "preview", preview)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert seen and all(tech is fresh for tech in seen)
    assert "about 19 s" in tab.summary_label.text()


def test_cancelling_a_run_during_estimation_keeps_the_previous_run(win, qtbot, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    previous = tab.last_run
    entered = threading.Event()
    finished = threading.Event()

    def preview(tech, plan, cancel=None):
        entered.set()
        finished.wait(3)
        if cancel.cancelled:
            raise Cancelled("the preview was cancelled")
        return pending_preview(plan)

    monkeypatch.setattr(sweep_tab_module, "preview", preview)
    try:
        tab.run_button.click()
        qtbot.waitUntil(entered.is_set)
        win.cancel_button.click()
    finally:
        finished.set()
        qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.status_label.text().startswith("Stopped after 0 of 6 finished")
    assert tab.last_run is previous


def _write_history(tech, records: int, route) -> None:
    from dataclasses import asdict

    from longhaul.cache import run_settings

    doc = {"route": asdict(route), "settings": run_settings(tech), "status": "met",
           "max_tran_s": 0.5e-9, "seconds": 2.0, "simulated": 1, "probe_keys": []}
    line = json.dumps(doc) + "\n"
    path = tech.cache_dir / "solves.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for _ in range(records):
            f.write(line)


def test_the_preview_runs_off_the_ui_thread_and_indexes_history_once(win, qtbot, monkeypatch):
    import longhaul.sweep as sweep_module
    from longhaul.model import default_route

    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("60000")
    tab._x.count.setValue(500)
    tab.set_max_points(500)
    route = default_route(win.tech.cfg, win.tech.catalog, win.tech.stack)
    _write_history(win.tech, 10_000, route)

    loads = []
    real = sweep_module.load_history

    def counting(tech_arg):
        loads.append(tech_arg)
        return real(tech_arg)

    monkeypatch.setattr(sweep_module, "load_history", counting)
    ticks = []
    try:
        tab.plan_button.click()
        assert tab.plan is not None and len(tab.plan.routes) == 500
        ticks.append(tab.preview_busy)
        while tab.preview_busy:
            qtbot.wait(1)
            ticks.append(tab.preview_busy)
        qtbot.waitUntil(lambda: not tab.preview_busy, timeout=60000)
    finally:
        pass
    assert len(loads) == 1
    assert any(ticks)


def test_the_numeric_axis_offers_step_or_point_count(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    choose(tab.x_combo, "supply_pin_ohms")
    tab._x.start.setText("10")
    tab._x.stop.setText("1000")
    tab._x.by_step.setChecked(True)
    tab._x.step.setText("50")
    assert tab._x.axis("supply_pin_ohms", "sweep.x", with_count=False).step == 50.0
    tab._x.by_count.setChecked(True)
    tab._x.count.setValue(7)
    axis = tab._x.axis("supply_pin_ohms", "sweep.x", with_count=False)
    assert axis.step is None and axis.count == 7


def test_the_plan_button_explains_itself(win):
    tab = win.sweep_tab
    assert "nothing runs" in tab.plan_button.toolTip()


def test_fixed_table_cells_carry_full_text_tooltips(win):
    tab = win.sweep_tab
    for r in range(tab.fixed_table.rowCount()):
        label = tab.fixed_table.item(r, 0)
        value = tab.fixed_table.item(r, 1)
        assert label is not None and label.toolTip() == label.text()
        assert value is not None
        if value.text():
            assert value.text() in value.toolTip()


def test_the_done_summary_counts_points_not_probes(qtbot, pdk, tmp_path):
    from dataclasses import replace

    calls = []

    def solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append(route)
        base = canned_result(route, max_tran_ns)
        # The first, third, fifth point simulated probes; the others were
        # answered entirely from cache, however many probes each reused.
        return (replace(base, simulated=5, cached=0) if len(calls) % 2
                else replace(base, simulated=0, cached=17))

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   sweep_solve_fn=solve)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    # 6 points: 3 simulated, 3 fully cached. Probe counts never enter this line.
    assert "(3 simulated, 3 cache hits)" in w.sweep_tab.status_label.text()


# --- executor policy at the GUI entry points -----------------------------------


def test_a_gui_sweep_inherits_the_study_executor(qtbot, pdk, tmp_path):
    from longhaul.config import LsfSettings
    from longhaul.pilot import PilotExecutor

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, execution_lsf=LsfSettings(
        enabled=True, queue="example-batch", project=None,
        max_jobs=2, memory_mb=64,
        timeout_s=10.0))
    seen = []

    def sweep_solve(tech, route, max_tran_ns, cancel=None, progress=None,
                    sweep_id=None, executor=None):
        seen.append(executor)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=sweep_solve)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert seen and all(isinstance(executor, PilotExecutor) for executor in seen)


def test_a_sweep_forwards_the_sigma_override(qtbot, pdk, tmp_path):
    seen = []

    def solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
              sigma=None):
        seen.append(sigma)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=solve)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    w.sweep_tab.set_fixed({"sigma": 1.0})
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert seen and all(value == 1.0 for value in seen)


def test_sigma_can_be_a_grouping_axis(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    configure(tab)
    choose(tab.group_rows[0].param, "sigma")
    tab.group_rows[0].values.setText("1, 3")

    spec = tab.spec()
    assert [axis.param for axis in spec.group_by] == ["sigma"]
    assert "sigma" not in spec.fixed
    item = tab.fixed_table.item(tab._fixed_row["sigma"], 1)
    assert not item.flags() & Qt.ItemFlag.ItemIsEditable


def test_the_metrics_list_tracks_real_hover(win):
    win.main_tabs.setCurrentIndex(1)
    outputs = win.sweep_tab.outputs_list
    assert outputs.viewport().testAttribute(Qt.WidgetAttribute.WA_Hover)
    assert outputs.viewport().hasMouseTracking()


def test_a_categorical_axis_pins_the_mode_to_a_disabled_list(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    choose(tab.x_combo, "drive")
    assert not tab._x.mode.isHidden()  # no layout jump between axis kinds
    assert tab._x.mode.currentText() == "List"
    assert not tab._x.mode.isEnabled()
    assert not tab._x.choices.isHidden()
    choose(tab.x_combo, "length_um")
    assert tab._x.mode.isEnabled() and tab._x.mode.currentText() == "Range"


def test_the_sweep_tab_shows_a_live_point_count_without_a_budget(win, qtbot):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    assert not hasattr(tab, "max_points")
    configure(tab)
    qtbot.waitUntil(lambda: "6 points" in tab.point_count_label.text(), timeout=15000)
    assert "6 routes" in tab.point_count_label.text()


def test_a_ten_thousand_point_request_is_planned_in_full(win, qtbot):
    # No confirmation, warning or thinning: the tab shows what will run and lets
    # the user cancel it. The cache makes a rerun after cancelling cheap.
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("100")
    tab.x_to.setText("1000000")
    tab._x.by_count.setChecked(True)
    tab._x.count.setValue(10_000)
    qtbot.waitUntil(
        lambda: "10,000 points" in tab.point_count_label.text(), timeout=30000)
    assert "10,000 routes" in tab.point_count_label.text()


# --- Phase 1: coalesced mailbox, adaptive pacing, immediate cancel ------------


def _blocking_sweep_window(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=2)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: len(w.sweep_tab.points) == 2, timeout=5000)
    return w, release


def test_worker_coalesces_a_burst_of_points(qtbot, pdk, tmp_path):
    w, release = _blocking_sweep_window(qtbot, pdk, tmp_path)
    tab = w.sweep_tab
    worker = tab.worker
    assert worker is not None
    emissions = []
    worker.updated.connect(lambda: emissions.append(1))
    point = tab.points[0]
    for _ in range(50):
        worker.on_point(point)
    qtbot.waitUntil(lambda: len(tab.points) == 52, timeout=5000)
    assert emissions == [1]
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)


def test_a_slow_redraw_backs_off_the_redraw_pacing(qtbot, pdk, tmp_path):
    from longhaul.gui.sweep_tab import MAX_REDRAW_MS, REDRAW_MS

    w, release = _blocking_sweep_window(qtbot, pdk, tmp_path)
    tab = w.sweep_tab
    worker = tab.worker
    assert worker is not None
    assert REDRAW_MS >= 200 and MAX_REDRAW_MS == 2000
    qtbot.waitUntil(lambda: not tab._redraw_timer.isActive(), timeout=5000)
    tab._last_redraw_ms = 400.0  # pretend the last redraw took 400 ms
    worker.on_point(tab.points[0])
    qtbot.waitUntil(lambda: len(tab.points) == 3, timeout=5000)
    assert tab._redraw_timer.isActive()
    assert tab._redraw_timer.interval() == min(MAX_REDRAW_MS, max(REDRAW_MS, 1600))
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)


def test_cancel_gives_immediate_feedback(qtbot, pdk, tmp_path):
    w, release = _blocking_sweep_window(qtbot, pdk, tmp_path)
    tab = w.sweep_tab
    w.cancel_button.click()
    # Feedback is synchronous with the click, while the worker still drains.
    assert tab.status_label.text().startswith("Stopping…")
    assert not tab._redraw_timer.isActive()
    assert not w.cancel_button.isEnabled()
    assert w.cancel_button.text() == "Stopping…"
    assert "sweep stopping…" in w.activity_text
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert w.cancel_button.text() == "Cancel" and not w.cancel_button.isEnabled()
    assert tab.status_label.text().startswith("Stopped after 2 of 6 finished")


def test_cancelling_from_the_main_button_updates_the_tab(qtbot, pdk, tmp_path):
    w, release = _blocking_sweep_window(qtbot, pdk, tmp_path)
    tab = w.sweep_tab
    w.cancel_button.click()
    # The tab owned by the stopped job hears about it too, synchronously.
    assert tab.status_label.text().startswith("Stopping…")
    assert not tab._redraw_timer.isActive()
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.status_label.text().startswith("Stopped after 2 of 6 finished")


def test_abort_on_failure_shows_the_status(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, abort_on_failure=True, local_max_jobs=1)
    seen = []

    def fake(tech_, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        seen.append(route)
        if len(seen) == 2:
            return canned_result(route, max_tran_ns, status="failed")
        return canned_result(route, max_tran_ns)

    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0, sweep_solve_fn=fake)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    text = w.sweep_tab.status_label.text()
    assert text.startswith("Stopped on first failure after 2 of 6 finished:")
    assert "boom" in text
    assert len(w.sweep_tab.points) == 2


def _write_sweep(path, *, max_points=5):
    from longhaul.sweep_spec import dump_sweep, parse_sweep

    spec = parse_sweep({
        "sweep": {
            "name": "loaded",
            "max_points": max_points,
            "x": {"param": "drive", "values": [1, 4]},
            "outputs": ["delay_base_s"],
        }
    })
    path.write_text(dump_sweep(spec))
    return path


def test_save_is_gray_until_a_file_is_loaded_then_overwrites_it(
        win, tmp_path, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    assert not tab.save_now_button.isEnabled()
    assert tab.save_now_button.text() == "Save"
    assert tab.save_button.text() == "Save as…"
    assert tab.load_button.text() == "Load…"
    assert tab.save_now_button.toolTip() == "Load a file or use Save as first"
    path = _write_sweep(tmp_path / "sweep.toml")
    _load_via_dialog(tab, monkeypatch, path)
    assert tab.current_path == path.resolve()
    assert tab.save_now_button.isEnabled()
    assert tab.save_now_button.toolTip() == f"Save to {path.resolve()}"
    monkeypatch.setattr(sweep_tab_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: pytest.fail("Save opened a dialog")))
    tab.set_max_points(17)
    tab.save_now_button.click()
    assert load_sweep(path).max_points == 17
    assert tab.status_label.text() == f"Saved {path.resolve()}"


def test_save_as_moves_the_current_file(win, tmp_path, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    old = _write_sweep(tmp_path / "old.toml")
    new = tmp_path / "new.toml"
    _load_via_dialog(tab, monkeypatch, old)
    tab.set_max_points(11)
    monkeypatch.setattr(sweep_tab_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(new), "")))
    tab.save_button.click()
    assert tab.current_path == new.resolve()
    assert load_sweep(old).max_points == 5
    assert load_sweep(new).max_points == 11
    tab.set_max_points(23)
    monkeypatch.setattr(sweep_tab_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: pytest.fail("Save opened a dialog")))
    tab.save_now_button.click()
    assert load_sweep(new).max_points == 23
    assert load_sweep(old).max_points == 5
    assert tab.status_label.text() == f"Saved {new.resolve()}"


def test_a_failed_load_keeps_the_current_file(win, tmp_path, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    good = _write_sweep(tmp_path / "good.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [toml")
    _load_via_dialog(tab, monkeypatch, good)
    assert tab.current_path == good.resolve()
    monkeypatch.setattr(sweep_tab_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(bad), "")))
    tab.load_button.click()
    assert tab.current_path == good.resolve()
    assert tab.status_label.text()


def test_vdd_boost_is_a_sweep_axis_and_an_editable_fixed(win):
    from longhaul.model import applied_vdd

    tab = win.sweep_tab
    lib = tab.tech.pvt.voltage
    win.main_tabs.setCurrentIndex(1)
    assert tab.x_combo.findData("vdd_boost_pct") >= 0
    assert tab.group_rows[0].param.findData("vdd_boost_pct") >= 0

    choose(tab.x_combo, "vdd_boost_pct")
    assert tab._x_param() == "vdd_boost_pct"
    assert tab._x.start.text().strip() not in ("", "0")
    assert tab.fixed_values()["vdd_boost_pct"] == 0.0

    choose(tab.x_combo, "length_um")
    item = tab.fixed_table.item(tab._fixed_row["vdd_boost_pct"], 1)
    assert item.flags() & Qt.ItemFlag.ItemIsEditable
    item.setText("6")
    tab._on_fixed_changed(item)
    assert tab.fixed_values()["vdd_boost_pct"] == 6.0
    text = tab.vdd_boost_voltage_label.text()
    assert f"{applied_vdd(lib, 6.0):.4g} V" in text
    assert "above" in text
    assert "extrapolat" not in text.lower()


def test_enlarge_dialog_cleans_up_on_close(win, qtbot):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication

    win.show()
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)

    dialog = win.sweep_tab.enlarge("delay_base_s")
    assert dialog in win.sweep_tab._dialogs

    dialog.close()
    dialog.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    qtbot.wait(50)
    assert dialog not in win.sweep_tab._dialogs


def test_send_unsolvable_sweep_row_to_solve_tab(qtbot, pdk, tmp_path):
    def failing_sweep(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        if route.length_um == 2000.0:
            return replace(
                canned_result(route, max_tran_ns, sweep_id=sweep_id),
                status="cannot_meet",
                n_stages=None,
                probe=None,
                error="cannot meet transition limit",
            )
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=failing_sweep)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    unsolvable = [p for p in tab.points if p.status == "cannot_meet"]
    assert unsolvable
    # Simulate user selecting the row in the results table (emits pointSelected -> plot ring).
    table = tab.results_table.table
    target_row = next(
        r for r in range(table.rowCount())
        if table.item(r, 1) is not None and table.item(r, 1).text() == "cannot_meet"
    )
    table.selectRow(target_row)
    for panel in tab.plot_panels.values():
        assert len(panel._selection_ring.getData()[0]) == 1

    tab.results_table.solveRequested.emit(unsolvable[0])
    assert w.main_tabs.currentIndex() == 0
    assert w.route().length_um == unsolvable[0].route.length_um


def test_vdd_boost_label_hides_while_swept_and_clears_when_invalid(win):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    assert not tab.vdd_boost_voltage_label.isHidden()

    choose(tab.x_combo, "vdd_boost_pct")
    assert tab.vdd_boost_voltage_label.isHidden()

    choose(tab.x_combo, "length_um")
    assert not tab.vdd_boost_voltage_label.isHidden()

    item = tab.fixed_table.item(tab._fixed_row["vdd_boost_pct"], 1)
    for invalid in ("inf", "-inf", "nan", "-100", "-150"):
        item.setText("6")
        tab._on_fixed_changed(item)
        assert tab.vdd_boost_voltage_label.text()
        item.setText(invalid)
        tab._on_fixed_changed(item)
        assert tab.vdd_boost_voltage_label.text() == "", invalid
        assert tab.vdd_boost_voltage_label.styleSheet() == "", invalid


def test_vdd_boost_copies_from_solve_and_round_trips_a_sweep_file(win, tmp_path):
    tab = win.sweep_tab
    win.vdd_boost_slider.setValue(4.0)
    tab.copy_from_main()
    assert tab.fixed_values()["vdd_boost_pct"] == 4.0

    configure(tab)
    saved = tab.spec()
    assert saved.fixed["vdd_boost_pct"] == 4.0
    tab.set_fixed({"vdd_boost_pct": 0.0})
    tab.set_spec(saved)
    assert tab.fixed_values()["vdd_boost_pct"] == 4.0


def test_decap_params_copy_and_sweep_across_axis_and_fixed(win):
    tab = win.sweep_tab
    for param in ("decap_cell", "decap_count", "decap_pin_ohms"):
        assert tab.x_combo.findData(param) >= 0
        assert tab.group_rows[0].param.findData(param) >= 0

    win.decap_combo.setCurrentText("sg13cmos5l_decap_8")
    win.decap_count_slider.setValue(3.0)
    win.decap_pin_slider.setValue(100.0)
    tab.copy_from_main()
    fixed = tab.fixed_values()
    assert fixed["decap_cell"] == "sg13cmos5l_decap_8"
    assert fixed["decap_count"] == 3
    assert fixed["decap_pin_ohms"] == 100.0

    choose(tab.x_combo, "decap_cell")
    for i in range(tab._x.choices.count()):
        tab._x.choices.item(i).setCheckState(Qt.CheckState.Checked)
    tab._x_changed_spec = tab.spec()
    assert tab._x_changed_spec.x.values == (
        "sg13cmos5l_decap_4", "sg13cmos5l_decap_8")

    choose(tab.x_combo, "decap_pin_ohms")
    assert tab._x.start.text() == "0.0"
    assert tab._x.stop.text() == "500.0"


def test_a_finished_preview_worker_is_joined_before_it_is_released(win, qtbot, monkeypatch):
    from longhaul.gui.sweep_tab import PreviewWorker

    joined = []
    original = PreviewWorker.wait

    def spy(self, *args):
        joined.append(args)
        return original(self, *args)

    monkeypatch.setattr(PreviewWorker, "wait", spy)
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.plan_button.click()
    qtbot.waitUntil(lambda: not tab.preview_busy and not tab._preview_workers, timeout=5000)
    assert () in joined


def test_final_clock_and_one_units_refresh(win, qtbot, monkeypatch):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    tab._run.started -= 65
    tab._elapsed_timer.stop()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab._run.elapsed >= 65
    assert tab.status_label.text().endswith(sweep_tab_module.gui_format.format_clock(tab._run.elapsed))
    calls = []
    original = tab.results_table._refresh

    def count(*args, **kwargs):
        calls.append(True)
        original(*args, **kwargs)

    monkeypatch.setattr(tab.results_table, "_refresh", count)
    tab.refresh_units()
    assert len(calls) == 1

"""Global GUI/report display & input unit preferences (`[gui] time_unit`, `length_unit`)."""

from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest
from helpers import canned, fake_tech, keep_alive

from longhaul import config_update, outputs
from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.gui import format as gui_format
from longhaul.gui.main_window import MainWindow
from longhaul.gui.optimize_tab import FilterRange, _column_specs, hover_card
from longhaul.gui.solve_report import build_solve_report_html
from longhaul.optimize import ScoredCandidate
from longhaul.sweep import plan_sweep
from longhaul.sweep_plot import _y_scale, x_axis_label, x_position
from longhaul.sweep_spec import Axis


@pytest.fixture(autouse=True)
def _reset_units():
    gui_format.set_units(time="auto", length="um")
    yield
    gui_format.set_units(time="auto", length="um")


# -- config loading and persistence -------------------------------------------


def test_config_loads_gui_units_and_warns_on_unknown(pdk, tmp_path, caplog):
    cfg_path = tmp_path / "config.toml"
    base_text = pdk.cfg.path.read_text(encoding="utf-8")

    # Defaults when absent
    cfg_path.write_text(base_text, encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.time_unit == "auto"
    assert cfg.length_unit == "um"

    # Explicit valid values
    cfg_path.write_text(
        base_text + '\n[gui]\ntime_unit = "ps"\nlength_unit = "mm"\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.time_unit == "ps"
    assert cfg.length_unit == "mm"

    # Unknown strings fall back with warning
    cfg_path.write_text(
        base_text + '\n[gui]\ntime_unit = "ms"\nlength_unit = "cm"\n',
        encoding="utf-8",
    )
    with caplog.at_level("WARNING"):
        cfg = load_config(cfg_path)
    assert cfg.time_unit == "auto"
    assert cfg.length_unit == "um"

    # Non-string raises ConfigError
    cfg_path.write_text(base_text + "\n[gui]\ntime_unit = 123\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="gui.time_unit"):
        load_config(cfg_path)


def test_update_gui_units_writes_config_and_keeps_backup(pdk, tmp_path):
    cfg_path = tmp_path / "config.toml"
    shutil.copyfile(pdk.cfg.path, cfg_path)

    config_update.update_gui_units(cfg_path, time_unit="ns", length_unit="mm")
    cfg = load_config(cfg_path)
    assert cfg.time_unit == "ns"
    assert cfg.length_unit == "mm"
    assert (tmp_path / "config.toml.bak").is_file()

    # Updating one key keeps the other intact
    config_update.update_gui_units(cfg_path, time_unit="ps")
    cfg = load_config(cfg_path)
    assert cfg.time_unit == "ps"
    assert cfg.length_unit == "mm"

    with pytest.raises(ConfigError, match="gui.time_unit"):
        config_update.update_gui_units(cfg_path, time_unit="fs")
    with pytest.raises(ConfigError, match="gui.length_unit"):
        config_update.update_gui_units(cfg_path, length_unit="nm")


# -- shared formatters --------------------------------------------------------


def test_format_helpers_respect_global_units():
    # Default: time="auto", length="um"
    assert gui_format.format_time(250e-12) == "250 ps"
    assert gui_format.format_time(1.5e-9) == "1.50 ns"
    assert gui_format.format_route_length(5000.0) == "5000 µm"
    assert gui_format.format_delay_per_mm(500e-15) == "500 ps/mm"
    assert gui_format.time_column_unit(500e-12) == ("ps", 1e12)
    assert gui_format.time_column_unit(2e-9) == ("ns", 1e9)
    assert gui_format.delay_per_mm_column_unit() == ("ps/mm", 1e15)

    # Explicit ps + mm
    gui_format.set_units(time="ps", length="mm")
    assert gui_format.format_time(1.5e-9) == "1500 ps"
    assert gui_format.format_route_length(5000.0) == "5.00 mm"
    assert gui_format.format_route_length(500.0) == "0.500 mm"
    assert gui_format.format_limit_ns(0.4e-9) == "400 ps"
    assert gui_format.format_period_ns(20.0) == "20000 ps"
    assert gui_format.format_delay_per_mm(500e-15) == "500 ps/mm"
    assert gui_format.time_column_unit(2e-9) == ("ps", 1e12)

    # Explicit ns + auto length
    gui_format.set_units(time="ns", length="auto")
    assert gui_format.format_time(250e-12) == "0.250 ns"
    assert gui_format.format_route_length(5000.0) == "5.00 mm"
    assert gui_format.format_route_length(500.0) == "500 µm"
    assert gui_format.format_limit_ns(0.4e-9) == "0.4 ns"
    assert gui_format.format_period_ns(20.0) == "20 ns"
    assert gui_format.format_delay_per_mm(500e-15) == "0.500 ns/mm"
    assert gui_format.time_column_unit(250e-12) == ("ns", 1e9)
    assert gui_format.delay_per_mm_column_unit() == ("ns/mm", 1e12)

    # format_output: stage_length_um follows length unit, wire space stays µm
    gui_format.set_units(time="ns", length="mm")
    assert gui_format.format_output(outputs.by_name("stage_length_um"), 500.0) == "0.500 mm"
    assert gui_format.format_output(outputs.by_name("space_um"), 0.28) == "0.280 µm"
    assert gui_format.format_output(outputs.by_name("delay_per_um_s"), 500e-15) == "0.500 ns/mm"
    assert gui_format.format_output(outputs.by_name("delay_late_s"), 250e-12) == "0.250 ns"


# -- live GUI switching across Solve, Schematic, Waveform, Report, Optimize, Sweep


def test_main_window_view_units_updates_solve_inputs_results_and_report(
    qtbot, pdk, tmp_path
):
    tech = fake_tech(pdk, tmp_path)
    cfg_path = tmp_path / "config.toml"
    shutil.copyfile(pdk.cfg.path, cfg_path)
    session = SimpleNamespace(config_path=cfg_path)

    def solve_fn(tech_, route, max_tran_ns, cancel=None, progress=None):
        return canned(route, max_tran_ns, "met")

    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=600000, session=session)
    qtbot.addWidget(keep_alive(w))

    # Run a solve in default units (auto time, um length)
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    orig_length_um = w.route().length_um
    orig_tran_ns = w.max_tran_ns()
    orig_period_ns = w.side_routes.settings().period_ns
    assert w.length_unit_label.text() == "µm"
    assert w.tran_slider._unit == "ns"
    assert w.side_routes.period_spin.suffix() == " ns"

    # Switch Length -> mm live (persists to config.toml without reload)
    w._on_unit_action("length", "mm")
    assert load_config(cfg_path).length_unit == "mm"
    assert w.length_unit_label.text() == "mm"
    assert float(w.length_edit.text()) == pytest.approx(orig_length_um / 1000.0)
    assert w.route().length_um == pytest.approx(orig_length_um)
    assert "mm route" in w.diagram.data.title

    # Editing Length in mm converts back to canonical um
    w.length_edit.setText("2.5")
    assert w.route().length_um == pytest.approx(2500.0)

    # Switch Time -> ps live
    w._on_unit_action("time", "ps")
    assert load_config(cfg_path).time_unit == "ps"
    assert w.tran_slider._unit == "ps"
    assert w.max_tran_ns() == pytest.approx(orig_tran_ns)
    assert float(w.tran_slider._readout.text()) == pytest.approx(orig_tran_ns * 1000.0)
    assert w.side_routes.period_spin.suffix() == " ps"
    assert w.side_routes.settings().period_ns == pytest.approx(orig_period_ns)
    assert w.wave_axes.get_xlabel() == "Time (ps)" or (
        w.side_axes is not None and w.side_axes.get_xlabel() == "Time (ps)"
    )

    # Editing Max transition in ps updates canonical ns; re-solve with new inputs
    w.tran_slider._readout.setText("300")
    w.tran_slider._on_value_edited()
    assert w.max_tran_ns() == pytest.approx(0.3)
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)

    # HTML Solve Report honours active units (ps + mm)
    html = build_solve_report_html(tech, w.accepted_result, max_tran_ns=0.3)
    assert gui_format.format_route_length(2500.0) in html
    assert f"{orig_period_ns * 1000.0:g} ps" in html

    # Switch Time -> ns live: Delay / length switches to ns/mm
    w._on_unit_action("time", "ns")
    assert load_config(cfg_path).time_unit == "ns"
    assert "ns/mm" in w.result_label.text()
    assert w.tran_slider._unit == "ns"
    assert w.side_routes.period_spin.suffix() == " ns"


def test_optimize_tab_live_unit_switch_and_filter_remapping(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    w = MainWindow(tech, solve_fn=lambda t, r, m, **k: canned(r, m, "met"),
                   debounce_ms=600000)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab

    # Configure max_tran_ns knob as Range in default ns
    opt.knobs["max_tran_ns"].set_spec_text("0.1:0.5:0.1")
    opt.length_edit.setText("5000")
    opt._commit_length()
    prob_before = opt.problem()
    assert prob_before.locked["length_um"] == pytest.approx(5000.0)

    # Switch to mm + ps
    w._on_unit_action("length", "mm")
    w._on_unit_action("time", "ps")
    assert opt.length_unit_label.text() == "mm"
    assert float(opt.length_edit.text()) == pytest.approx(5.0)
    assert opt.knobs["max_tran_ns"].unit_label.text() == "ps"
    assert float(opt.knobs["max_tran_ns"].lo.text()) == pytest.approx(100.0)
    assert float(opt.knobs["max_tran_ns"].hi.text()) == pytest.approx(500.0)
    assert float(opt.knobs["max_tran_ns"].step.text()) == pytest.approx(100.0)

    # Problem returned is still canonical um and ns
    prob_after = opt.problem()
    assert prob_after.locked["length_um"] == pytest.approx(5000.0)
    assert prob_after.free["max_tran_ns"].min == pytest.approx(0.1)
    assert prob_after.free["max_tran_ns"].max == pytest.approx(0.5)
    assert prob_after.free["max_tran_ns"].step == pytest.approx(0.1)

    # Table columns & filter remapping between ps/mm and ns/mm
    opt._column_filters["Delay / length (ps/mm)"] = FilterRange(lo=100.0, hi=500.0)
    opt._column_filters["Late variation delay (ps)"] = FilterRange(lo=200.0, hi=1500.0)
    w._on_unit_action("time", "ns")
    assert "Delay / length (ns/mm)" in opt._column_filters
    assert opt._column_filters["Delay / length (ns/mm)"].lo == pytest.approx(0.1)
    assert opt._column_filters["Delay / length (ns/mm)"].hi == pytest.approx(0.5)
    assert "Late variation delay (ns)" in opt._column_filters
    assert opt._column_filters["Late variation delay (ns)"].lo == pytest.approx(0.2)
    assert opt._column_filters["Late variation delay (ns)"].hi == pytest.approx(1.5)

    specs = _column_specs(prob_after, ())
    headers = {s.header for s in specs}
    assert "Delay / length (ns/mm)" in headers
    assert "Late variation delay (ns)" in headers
    assert "Max transition (ns)" in headers

    # Hover card respects global units (ns + mm)
    res = canned(w.route(), 0.4, "met")
    cand = ScoredCandidate(
        row=SimpleNamespace(
            route=res.route, max_tran_ns=0.4, result=res,
            delay_late_s=1e-9,
            delay_base_s=0.9e-9,
            delay_worst_s=1e-9, window_s=0.1e-9,
            sigma_early_s=0.05e-9, sigma_late_s=0.05e-9,
            energy_cycle_j=1e-12, area_um2=100.0, n_stages=3,
            polarity_fix=None, feasible=True, transition_met=True,
            eligible=True, metric=lambda name: 1.0 if name == "um_per_bit" else None,
        ),
        score=0.5, pareto=True, transition_met=True, feasible=True,
        eligible=True, rejections=(),
    )
    card = hover_card(cand, prob_after, True, end_load_name="sg13cmos5l_buf_4")
    all_rows = dict((*card.plotted, *card.details, *card.locked))
    assert "ns/mm" in all_rows["Delay / length"]
    assert "mm" in all_rows["Length"]


def test_sweep_tab_and_plots_respect_global_units(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    w = MainWindow(tech, solve_fn=lambda t, r, m, **k: canned(r, m, "met"),
                   debounce_ms=600000)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    sw = w.sweep_tab

    # Put length_um on the primary axis and fill 1000..5000 um
    idx = sw.x_combo.findData("length_um")
    sw.x_combo.setCurrentIndex(idx)
    sw._x.fill(Axis("length_um", start=1000.0, stop=5000.0, count=5))

    # Switch to mm + ps
    w._on_unit_action("length", "mm")
    w._on_unit_action("time", "ps")
    assert sw._x.unit_label.text() == "mm"
    assert float(sw._x.start.text()) == pytest.approx(1.0)
    assert float(sw._x.stop.text()) == pytest.approx(5.0)
    # Axis returns canonical um
    ax = sw._x.axis("length_um", "sweep.x", with_count=False)
    assert ax.start == pytest.approx(1000.0)
    assert ax.stop == pytest.approx(5000.0)

    # Fixed table shows max_tran_ns in ps while keeping canonical storage in ns
    mt_row = sw._fixed_row["max_tran_ns"]
    assert sw.fixed_table.item(mt_row, 0).text() == "Max transition (ps)"
    sw.fixed_table.item(mt_row, 1).setText("450")
    assert sw.fixed_values()["max_tran_ns"] == pytest.approx(0.45)

    # Sweep plot scales x-axis and y-axis according to global units
    plan = plan_sweep(sw.spec(), tech.cfg, tech.catalog, tech.stack, tech.th)
    assert x_position(plan, 5000.0) == pytest.approx(5.0)
    assert x_axis_label("length_um", plan) == "Length (mm)"
    assert _y_scale(outputs.by_name("stage_length_um"), [500.0, 1000.0]) == (1e-3, "mm")
    assert _y_scale(outputs.by_name("delay_late_s"), [2e-9]) == (1e12, "ps")

    gui_format.set_units(time="ns", length="um")
    assert _y_scale(outputs.by_name("delay_per_um_s"), [500e-15]) == (1e12, "ns/mm")
    assert _y_scale(outputs.by_name("delay_late_s"), [200e-12]) == (1e9, "ns")
    assert x_position(plan, 5000.0) == pytest.approx(5000.0)
    assert x_axis_label("length_um", plan) == "Length (µm)"

"""Regression tests for always-on pre-drivers, boundary_regex, and neighbor end loads."""

import re
from dataclasses import replace

import pytest
from conftest import DEMO_CONFIG
from helpers import fake_cap, fake_tech, route

from longhaul.catalog import build_catalog
from longhaul.config import load_config
from longhaul.config_update import (
    _drop_obsolete_keys,
    check_study_file,
    obsolete_options,
)
from longhaul.deck import build_deck, max_tran_ramp_seconds
from longhaul.liberty import liberty_cell_pattern, load_libraries
from longhaul.model import end_spec, wire_model
from longhaul.sides import SideRoutes


def _pwl_points(line: str) -> list[tuple[float, float]]:
    inside = line[line.index("PWL(") + 4 : line.rindex(")")]
    vals = [float(x) for x in inside.split()]
    return list(zip(vals[0::2], vals[1::2]))


def _deck_for(pdk, r, n_stages=2, *, max_tran_ns=0.5, cfg=None):
    cfg_ = cfg or pdk.cfg
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg_, pdk.catalog, r)
    pd = pdk.catalog.resolve_predriver(
        r.predriver or cfg_.predriver, r.vth, cfg_.end_load_family, cfg_.end_load_drive
    )
    cells = [pdk.catalog.get(r.vth, r.family, r.drive), pd]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg_.netlists[0] for c in cells}
    return build_deck(
        cfg_, pdk.pvt, pdk.th, pdk.catalog, r, wire, n_stages, "cycle",
        end=end, netlists=netlists, max_tran_ns=max_tran_ns, drive_ohms=1000.0,
    )


def test_boundary_regex_limits_pool_and_falls_back_to_cell_regex():
    cfg = load_config(DEMO_CONFIG)
    assert cfg.boundary_regex == r"^sg13cmos5l_(?P<family>buf|inv)_(?P<drive>[1-8])$"
    libs, _pvt, _th = load_libraries(cfg)
    cat = build_catalog(cfg, libs)
    names = set(cat.boundary_names("std"))
    assert {"sg13cmos5l_buf_1", "sg13cmos5l_buf_8", "sg13cmos5l_inv_1", "sg13cmos5l_inv_8"} <= names
    assert "sg13cmos5l_buf_16" not in names
    assert "sg13cmos5l_inv_16" not in names
    # Reuses the same Cell object when matching both cell_regex and boundary_regex.
    assert cat.boundary_cell("std", "buf", 4) is cat.get("std", "buf", 4)
    # Named groups are stripped when OR-ing cell_regex and boundary_regex.
    pattern = liberty_cell_pattern(cfg)
    assert "(?P<" not in pattern

    # Empty boundary_regex falls back to cell_regex.
    fallback_cfg = replace(cfg, boundary_regex="")
    fallback_cat = build_catalog(fallback_cfg, load_libraries(fallback_cfg)[0])
    assert "sg13cmos5l_buf_16" in fallback_cat.boundary_names("std")


def test_inverter_predriver_inverts_victim_and_launched_neighbor_pwl(pdk):
    r_opp = route(
        pdk, family="buf", drive=4, predriver="sg13cmos5l_inv_2",
        sides=SideRoutes(period_ns=20.0, timing="launched", mode="opposite"),
    )
    text_opp = _deck_for(pdk, r_opp).text
    lines = text_opp.splitlines()
    vin = _pwl_points(next(ln for ln in lines if ln.startswith("VIN pre 0 PWL(")))
    vl = _pwl_points(next(ln for ln in lines if ln.startswith("Vlsrc lpre 0 PWL(")))
    vr = _pwl_points(next(ln for ln in lines if ln.startswith("Vrsrc rpre 0 PWL(")))
    # Victim pre-driver inverts: pre starts high and falls so `in` rises.
    assert vin[0][1] == pytest.approx(pdk.pvt.voltage)
    assert vin[3][1] == pytest.approx(0.0)
    # Opposite neighbor + inverting pre-driver cancel: lpre/rpre start low and rise.
    assert vl[0][1] == pytest.approx(0.0) and vl[3][1] == pytest.approx(pdk.pvt.voltage)
    assert vr[0][1] == pytest.approx(0.0) and vr[3][1] == pytest.approx(pdk.pvt.voltage)
    # Same pre-driver cell on victim (vdd) and launched neighbors (vddn).
    assert re.search(r"^XP in pre vdd 0 sg13cmos5l_inv_2$", text_opp, re.MULTILINE)
    assert re.search(r"^XlP lsrc lpre vddn 0 sg13cmos5l_inv_2$", text_opp, re.MULTILINE)
    assert re.search(r"^XrP rsrc rpre vddn 0 sg13cmos5l_inv_2$", text_opp, re.MULTILINE)

    r_same = route(
        pdk, family="buf", drive=4, predriver="sg13cmos5l_inv_2",
        sides=SideRoutes(period_ns=20.0, timing="launched", mode="same"),
    )
    same_lines = _deck_for(pdk, r_same).text.splitlines()
    vl_same = _pwl_points(next(ln for ln in same_lines if ln.startswith("Vlsrc lpre 0 PWL(")))
    assert vl_same[0][1] == pytest.approx(pdk.pvt.voltage)
    assert vl_same[3][1] == pytest.approx(0.0)


def test_max_tran_ramp_feeds_predriver_and_neighbors_end_in_load(pdk):
    r = route(pdk, family="buf", drive=4, predriver="sg13cmos5l_buf_2")
    d = _deck_for(pdk, r, max_tran_ns=0.2)
    ramp = max_tran_ramp_seconds(pdk.th, "rise", 0.2)
    assert "VIN pre 0 PWL(" in d.text
    assert f"{1e-10 + ramp:.12g}" in d.text
    assert re.search(r"^XP in pre vdd 0 sg13cmos5l_buf_2$", d.text, re.MULTILINE)
    # Delay triggers from pre-driver output `in`.
    assert "meas tran a_rise when v(in)=" in d.text
    # Neighbor far ends terminate in the end-load cell on vddn.
    assert re.search(r"^XlL leo lep vplL vglL sg13cmos5l_buf_4$", d.text, re.MULTILINE)
    assert re.search(r"^XrL reo rep vprL vgrL sg13cmos5l_buf_4$", d.text, re.MULTILINE)


def test_obsolete_end_load_keys_are_reported_and_removed(tmp_path):
    cfg_path = tmp_path / "c.toml"
    cfg_path.write_text('[end_load]\nenabled = true\nfamily = "buf"\ndrive = 4\n')
    obs = obsolete_options(cfg_path)
    assert [key for key, _reason in obs] == ["end_load.enabled"]
    updated, dropped = _drop_obsolete_keys(cfg_path.read_text())
    assert dropped == ("end_load.enabled",)
    assert "enabled" not in updated

    opt_path = tmp_path / "o.toml"
    opt_path.write_text(
        "[optimize]\nname = \"o\"\n"
        "[objective]\ndelay = 1.0\n"
        "[lock]\nlength_um = 1000.0\nmax_tran_ns = 0.5\nend_load = true\n"
        "[free]\ndrive = [1, 2]\n"
    )
    msg = check_study_file(opt_path, "optimize", update=True)
    assert msg is not None and "end_load" in msg
    assert "end_load" not in opt_path.read_text()

    solve_path = tmp_path / "s.toml"
    solve_path.write_text("[solve]\nlength_um = 1000.0\nend_load = true\n")
    msg = check_study_file(solve_path, "solve", update=True)
    assert msg is not None and "end_load" in msg
    assert "end_load" not in solve_path.read_text()

    sweep_path = tmp_path / "w.toml"
    sweep_path.write_text(
        '[sweep]\n[sweep.x]\nparam = "drive"\nvalues = [1, 2]\n'
        "[sweep.fixed]\nlength_um = 1000.0\nend_load = true\n"
    )
    msg = check_study_file(sweep_path, "sweep", update=True)
    assert msg is not None and "end_load" in msg
    assert "end_load" not in sweep_path.read_text()


def test_gui_predriver_combo_refreshes_on_vth_change(qtbot, pdk, tmp_path):
    from longhaul.gui.main_window import MainWindow

    tech = fake_tech(pdk, tmp_path)
    w = MainWindow(tech, solve_fn=lambda *a, **kw: None, debounce_ms=60000)
    qtbot.addWidget(w)
    items = [w.predriver_combo.itemText(i) for i in range(w.predriver_combo.count())]
    assert "sg13cmos5l_buf_4" in items and "sg13cmos5l_inv_2" in items
    assert "sg13cmos5l_buf_16" not in items
    w.predriver_combo.setCurrentText("sg13cmos5l_inv_2")
    assert w.route().predriver == "sg13cmos5l_inv_2"
    assert w.route().end_load is True
    # Triggering vth refresh keeps the combo populated with valid choices.
    w._refresh_predrivers("std")
    assert w.predriver_combo.currentText() == "sg13cmos5l_inv_2"
    assert w.end_load_label.text() == "sg13cmos5l_buf_4"

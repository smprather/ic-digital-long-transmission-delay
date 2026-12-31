"""Tests for automatic NLDM Vth strength ordering and `longhaul init`."""

from __future__ import annotations

import tomllib
from dataclasses import replace

import pytest
from conftest import CONFIG

from longhaul import config_init, config_update
from longhaul.catalog import Catalog, Cell
from longhaul.cli import main
from longhaul.config import load_config_text


def _dummy_cell(vth: str, drive: int = 4) -> Cell:
    return Cell(
        name=f"buf_{vth}_{drive}",
        vth=vth,
        family="buf",
        drive=drive,
        inverting=False,
        input_pin="A",
        output_pin="X",
        power_pin="VDD",
        ground_pin="VSS",
        subckt_ports=("A", "X", "VDD", "VSS"),
        pin_layer="Metal1",
        width_um=2.0,
        height_um=3.0,
        input_cap_f=5e-15,
    )


def test_catalog_vths_follows_strength_order_and_appends_unlisted():
    cells = {
        (vth, "buf", 4): _dummy_cell(vth)
        for vth in ("ulvt", "hvt", "lvt", "svt", "extra")
    }
    # Without vth_order: alphabetical.
    assert Catalog(cells).vths() == ["extra", "hvt", "lvt", "svt", "ulvt"]
    # With vth_order: configured weakest -> strongest, unlisted appended alphabetically.
    ordered = Catalog(cells, vth_order=("hvt", "svt", "lvt", "ulvt"))
    assert ordered.vths() == ["hvt", "svt", "lvt", "ulvt", "extra"]
    # Missing flavors in vth_order are silently skipped.
    subset = {(vth, "buf", 4): _dummy_cell(vth) for vth in ("lvt", "hvt")}
    assert Catalog(subset, vth_order=("hvt", "svt", "lvt", "ulvt")).vths() == ["hvt", "lvt"]


def test_optimize_scatter_orders_vth_axis_by_vth_order(qtbot, pdk, tmp_path):
    from helpers import canned_result, fake_tech, keep_alive
    from helpers import route as make_route

    from longhaul.gui.main_window import MainWindow
    from longhaul.optimize import CandidateRow, OptimizeResult

    tech = fake_tech(pdk, tmp_path)
    # Build a multi-Vth catalog with explicit strength order (non-alphabetical).
    base_cells = dict(tech.catalog.cells)
    multi_cells = {}
    for vth in ("hvt", "svt", "lvt", "ulvt"):
        for (_v, fam, drv), cell in base_cells.items():
            multi_cells[(vth, fam, drv)] = replace(cell, vth=vth)
    tech.catalog = Catalog(
        multi_cells,
        decaps=tech.catalog.decaps,
        boundary_cells=multi_cells,
        vth_order=("hvt", "svt", "lvt", "ulvt"),
    )

    def _row(vth: str, delay_ns: float) -> CandidateRow:
        r = make_route(pdk, vth=vth)
        res = canned_result(r, 0.5)
        return CandidateRow(
            route=r, status="met", max_tran_ns=0.5, n_stages=3,
            delay_worst_s=delay_ns * 1e-9, delay_base_s=delay_ns * 1e-9,
            delay_late_s=delay_ns * 1e-9, window_s=0.0,
            energy_cycle_j=2e-12, area_um2=20.0, result=res,
        )

    rows = [_row("ulvt", 0.4), _row("hvt", 0.9), _row("lvt", 0.55), _row("svt", 0.7)]
    opt_result = OptimizeResult(
        rows=rows, best=rows[0], refs={"delay": 0.9e-9},
        waves=1, simulated=4, cached=0, stopped="exhausted",
    )

    def _fake_search(_schedule, _problem, *, on_row=None, refs=None, **_kw):
        if refs is not None:
            refs.update({"delay": 0.9e-9})
        if on_row is not None:
            for row in rows:
                on_row(row)
        return opt_result

    w = MainWindow(tech, solve_fn=lambda _t, r, lim, **_kw: canned_result(r, lim),
                   optimize_search_fn=_fake_search, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    w.main_tabs.setCurrentWidget(tab)
    tab._set_free("vth", True)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    vth_idx = tab.y_combo.findData("Vth")
    assert vth_idx >= 0, [tab.y_combo.itemData(i) for i in range(tab.y_combo.count())]
    tab.y_combo.setCurrentIndex(vth_idx)
    assert tab.plot.scene.y_categories == ("hvt", "svt", "lvt", "ulvt")
    assert not tab.log_y.isEnabled()


@pytest.mark.parametrize("template", config_init.TEMPLATES)
def test_init_templates_are_valid_toml_with_no_missing_or_obsolete_options(template, tmp_path):
    text = config_init.render_config_template(template)
    path = tmp_path / f"{template}.toml"
    path.write_text(text)
    doc = tomllib.loads(text)
    assert config_update.missing_options(path).options == ()
    assert config_update.obsolete_options(path) == ()
    assert "vth_order" not in doc["cells"]
    assert doc["spice"]["simulator"] == template


def test_nldm_vth_ordering_auto_ranks_weakest_to_strongest(pdk, tmp_path):
    from longhaul.catalog import build_catalog
    from longhaul.liberty import load_libraries

    demo_lib_path = (
        CONFIG.parent / "ihp-sg13cmos5l/liberty/sg13cmos5l_stdcell_slow_1p08V_125C.lib"
    )
    base_lib_text = demo_lib_path.read_text()

    def _scale_delays(text: str, factor: float) -> str:
        """Scale all numeric delay entries inside cell_rise/cell_fall values()."""
        import re as _re

        def _scale_block(m):
            block = m.group(0)
            return _re.sub(
                r"(?<![A-Za-z0-9_])(\d+\.\d+)(?![A-Za-z0-9_])",
                lambda nm: f"{float(nm.group(1)) * factor:.5f}",
                block,
            )

        return _re.sub(
            r"(cell_rise|cell_fall)\s*\([^)]*\)\s*\{[^}]*\}",
            _scale_block,
            text,
        )

    # Write three synthetic Vth libs: hvt (slowest 1.4x), svt (1.0x), lvt (fastest 0.7x).
    lib_dir = tmp_path / "libs"
    lib_dir.mkdir()
    for vth, scale in (("hvt", 1.4), ("svt", 1.0), ("lvt", 0.7)):
        (lib_dir / f"stdcell_{vth}_slow_1p08V_125C.lib").write_text(
            _scale_delays(base_lib_text, scale)
        )

    # Put liberty.sources in scrambled order (lvt, hvt, svt) so NLDM must re-rank!
    raw = CONFIG.read_text()
    raw = raw.replace(
        'search_paths = ["ihp-sg13cmos5l/liberty"]',
        f'search_paths = ["{lib_dir.as_posix()}"]',
    )
    raw = raw.replace(
        "[[liberty.sources]]\nregex = '/sg13cmos5l_stdcell_slow_1p08V_125C\\.lib$'\nvth = \"std\"",
        '[[liberty.sources]]\nregex = \'stdcell_lvt\'\nvth = "lvt"\n\n'
        '[[liberty.sources]]\nregex = \'stdcell_hvt\'\nvth = "hvt"\n\n'
        '[[liberty.sources]]\nregex = \'stdcell_svt\'\nvth = "svt"',
    )
    cfg = load_config_text(CONFIG, raw)
    libs, _pvt, _th = load_libraries(cfg, index_dir=tmp_path / "idx")
    cat = build_catalog(cfg, libs, index_dir=tmp_path / "idx")
    assert cat.vths() == ["hvt", "svt", "lvt"]
    assert cat.vth_nldm_cell == "buf_4"
    assert cat.vth_nldm_delays["hvt"] > cat.vth_nldm_delays["svt"] > cat.vth_nldm_delays["lvt"]


def test_cli_init_writes_refuses_overwrite_supports_force_and_stdout_with_no_run_dir(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)

    # Default path writes config.toml and creates no ./longhaul run directory.
    assert main(["init"]) == 0
    dest = tmp_path / "config.toml"
    assert dest.is_file()
    assert not (tmp_path / "longhaul").exists()
    assert "wrote config.toml" in capsys.readouterr().out

    # Second run without --force fails cleanly.
    assert main(["init"]) == 1
    assert "--force" in capsys.readouterr().err

    # --force overwrites with the requested template.
    assert main(["init", "--template", "spectre", "--force"]) == 0
    assert tomllib.loads(dest.read_text())["spice"]["simulator"] == "spectre"
    capsys.readouterr()

    # '-' writes to stdout without creating a file.
    assert main(["init", "-", "--template", "ngspice"]) == 0
    out = capsys.readouterr().out
    assert tomllib.loads(out)["spice"]["simulator"] == "ngspice"
    assert not (tmp_path / "-").exists()
    assert not (tmp_path / "longhaul").exists()

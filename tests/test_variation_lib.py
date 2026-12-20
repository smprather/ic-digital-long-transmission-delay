"""The synthetic LVF demo library: generation, parsing and an end-to-end solve."""

import shutil
from pathlib import Path
from types import SimpleNamespace

import liberty_tools
import pytest
from conftest import Pdk, ROOT

from longhaul.catalog import build_catalog
from longhaul.config import load_config, load_config_text
from longhaul.errors import ConfigError
from longhaul.liberty import load_libraries
from longhaul.magic_rules import read_magic_rules
from longhaul.model import end_spec
from longhaul.probe import simulate
from longhaul.solve import solve
from longhaul.techlef import read_tech_lef

from scripts.make_variation_lib import add_variation

DEMO = ROOT / "src/longhaul/demo"
VARIATION_CONFIG = DEMO / "demo-variation.toml"
VARIATION_LIB = (DEMO / "ihp-sg13cmos5l/liberty-variation/"
                        "sg13cmos5l_stdcell_slow_1p08V_125C.lib")

SNIPPET = '''
library (t) {
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  lu_table_template (tt) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
  }
  cell (buf) {
    pin (Y) {
      direction : output;
      function : "A";
      timing () {
        related_pin : "A";
        cell_rise (tt) { index_1("1, 2"); index_2("10, 20"); values("1, 2", "3, 4"); }
        cell_fall (tt) { index_1("1, 2"); index_2("10, 20"); values("2, 4", "6, 8"); }
      }
    }
  }
}
'''


def _arc(path: Path, cell="buf"):
    doc = liberty_tools.parse_file(str(path))
    for name in doc.cell(cell).pins():
        pin = doc.cell(cell).pin(name)
        if pin.direction == "output":
            arcs = pin.timing_arcs()
            if arcs:
                return arcs[0]
    raise AssertionError(f"{cell}: no output timing arc")


def test_the_generator_adds_early_and_late_at_the_requested_percent(tmp_path):
    out = tmp_path / "v.lib"
    out.write_text(add_variation(SNIPPET, early=0.02, late=0.03))
    arc = _arc(out)
    rise = {t.sigma_type: t for t in arc.sigma_tables() if t.name == "ocv_sigma_cell_rise"}
    fall = {t.sigma_type: t for t in arc.sigma_tables() if t.name == "ocv_sigma_cell_fall"}
    assert set(rise) == {"early", "late"} and set(fall) == {"early", "late"}
    assert rise["early"].values == pytest.approx([0.02, 0.04, 0.06, 0.08])
    assert rise["late"].values == pytest.approx([0.03, 0.06, 0.09, 0.12])
    assert fall["early"].values == pytest.approx([0.04, 0.08, 0.12, 0.16])
    # The same template and axes as the nominal table.
    nominal = arc.table("cell_rise")
    assert rise["early"].index_1 == nominal.index_1
    assert rise["early"].index_2 == nominal.index_2
    assert rise["early"].template == nominal.template


def test_the_generator_is_idempotent(tmp_path):
    once = add_variation(SNIPPET)
    assert add_variation(once) == once


def test_the_generator_keeps_sigmas_non_negative_and_ignores_comments(tmp_path):
    snippet = SNIPPET.replace(
        'values("1, 2", "3, 4")',
        'values("-1, 2", "3, 4")',
        1,
    ).replace(
        "cell_rise (tt)",
        "/* ocv_sigma_cell_rise (ignored) { } cell_rise (ignored) { } */\n        cell_rise (tt)",
        1,
    )
    out = tmp_path / "neg.lib"
    out.write_text(add_variation(snippet, early=0.02, late=0.03))
    arc = _arc(out)
    early = arc.sigma_table("ocv_sigma_cell_rise", "early")
    assert early is not None
    assert early.values == pytest.approx([0.02, 0.04, 0.06, 0.08])


@pytest.fixture(scope="module")
def variation_pdk():
    cfg = load_config(VARIATION_CONFIG)
    libs, pvt, th = load_libraries(cfg)
    return Pdk(cfg, pvt, th, build_catalog(cfg, libs),
               read_tech_lef(cfg.lef_files[0]),
               read_magic_rules(cfg.magic_tech, cfg.magic_style))


def test_every_demo_cell_carries_all_four_sigma_tables(variation_pdk):
    assert variation_pdk.catalog.cells
    for cell in variation_pdk.catalog.cells.values():
        t = cell.variation
        assert t is not None, cell.name
        assert all(table is not None for table in
                   (t.rise_early, t.rise_late, t.fall_early, t.fall_late)), cell.name


def test_the_shipped_library_values_are_the_expected_percent(variation_pdk):
    arc = _arc(VARIATION_LIB, "sg13cmos5l_buf_4")
    nominal = arc.table("cell_rise")
    early = arc.sigma_table("ocv_sigma_cell_rise", "early")
    late = arc.sigma_table("ocv_sigma_cell_rise", "late")
    assert early.values == pytest.approx([v * 0.02 for v in nominal.values], rel=1e-6)
    assert late.values == pytest.approx([v * 0.03 for v in nominal.values], rel=1e-6)
    assert early.template == nominal.template


def test_the_demo_variation_config_only_changes_the_liberty_source():
    base = (DEMO / "demo.toml").read_text()
    variation = VARIATION_CONFIG.read_text()
    # Both configs carry the same [variation] block; only the Liberty source differs.
    expected = base.replace(
        'search_paths = ["ihp-sg13cmos5l/liberty"]',
        'search_paths = ["ihp-sg13cmos5l/liberty-variation"]')
    assert variation == expected


def test_the_base_library_has_no_variation():
    arc = _arc(DEMO / "ihp-sg13cmos5l/liberty/"
                       "sg13cmos5l_stdcell_slow_1p08V_125C.lib",
               "sg13cmos5l_buf_4")
    assert arc.sigma_tables() == []


def test_a_variation_solve_reports_a_real_window(variation_pdk, tmp_path, monkeypatch):
    from helpers import fake_tech, patch_runner, route
    from test_probe import good_runner

    tech = fake_tech(variation_pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(variation_pdk, length_um=2000.0)
    p = simulate(tech, r, 3, max_tran_ns=2.0)
    assert len(p.stage_sigma_rise_late_s) == 3
    assert all(v > 0 for v in p.stage_sigma_rise_late_s)
    result = solve(tech, r, 2.0, simulate_fn=simulate, batch=1)
    from longhaul import outputs

    values = outputs.values(result)
    assert values["window_s"] > 0
    assert values["delay_early_s"] < values["delay_worst_s"] < values["delay_late_s"]
    assert values["sigma_early_s"] > 0 and values["sigma_late_s"] > 0


def test_ocv_sigma_is_read_by_default_and_only_an_explicit_skip_removes_it():
    base = load_config(VARIATION_CONFIG)
    assert "ocv_sigma" not in base.liberty_skip_kinds
    libs, _pvt, _th = load_libraries(base)
    cat = build_catalog(base, libs)
    assert any(cell.variation is not None for cell in cat.cells.values())

    # sigma = 0 still reads the LVF tables; later sigma overrides can use them.
    text = VARIATION_CONFIG.read_text().replace("sigma = 3.0", "sigma = 0.0", 1)
    cfg = load_config_text(VARIATION_CONFIG, text)
    assert "ocv_sigma" not in cfg.liberty_skip_kinds
    libs, _pvt, _th = load_libraries(cfg)
    cat = build_catalog(cfg, libs)
    assert any(cell.variation is not None for cell in cat.cells.values())

    # An explicit ocv_sigma skip is allowed only with sigma = 0, and removes
    # the tables from the catalog.
    skipped_text = text.replace('"cell_delay", "transition"]',
                                '"cell_delay", "transition", "ocv_sigma"]', 1)
    skipped = load_config_text(VARIATION_CONFIG, skipped_text)
    assert "ocv_sigma" in skipped.liberty_skip_kinds
    libs, _pvt, _th = load_libraries(skipped)
    cat = build_catalog(skipped, libs)
    assert all(cell.variation is None for cell in cat.cells.values())

    # Positive sigma with that explicit skip is a config error naming the
    # skip key and check, never a silent zero-sigma result.
    with pytest.raises(ConfigError, match=r"liberty\.skip_kinds.*longhaul check"):
        load_config_text(VARIATION_CONFIG, skipped_text.replace(
            "sigma = 0.0", "sigma = 3.0", 1))

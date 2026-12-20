"""Layer density, adjacent-only neighbor rules, backend capability gating and GUI states."""

from dataclasses import replace

import pytest
from helpers import (
    FakeWireRCBackend,
    SiteWireRCBackend,
    fake_solve,
    fake_tech,
    keep_alive,
)
from helpers import route as make_route

from longhaul.errors import ConfigError, PlanError, RouteError
from longhaul.magic_cap import (
    CapGeometry,
    _extraction_lengths,
    _rounded,
    _script,
    density_pattern,
)
from longhaul.model import (
    above_choices,
    below_choices,
    default_route,
    validate_route,
    wire_from_backend,
)
from longhaul.optimize_spec import Problem, check_problem, dump_problem, load_problem
from longhaul.solve_file import load_solve
from longhaul.sweep import plan_sweep
from longhaul.sweep_spec import parse_sweep
from longhaul.wire_rc import AnalyticalWireRCBackend, MagicWireRCBackend


# -- pattern generator and Magic geometry --------------------------------------

@pytest.mark.parametrize("density", [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0])
def test_density_pattern_is_exact_on_tenth_grid(density):
    pat = density_pattern(density)
    assert all(b in (0, 1) for b in pat)
    assert sum(pat) / len(pat) == pytest.approx(density, abs=1e-12)
    assert pat[0] == 1


@pytest.mark.parametrize("density", [0.15, 0.25, 0.33, 0.35, 0.47, 0.67, 0.85])
def test_density_pattern_is_within_five_percent_relative(density):
    pat = density_pattern(density)
    achieved = sum(pat) / len(pat)
    assert abs(achieved - density) <= 0.05 * density + 1e-12


@pytest.mark.parametrize("bad", [0.0, -0.2, 1.05, float("nan"), float("inf")])
def test_density_pattern_rejects_out_of_range(bad):
    with pytest.raises(ValueError, match="density"):
        density_pattern(bad)


def test_magic_script_paints_orthogonal_stripes_with_busbar_and_fox_omits_metal():
    striped = CapGeometry(
        "metal4", 0.2, 0.28, "metal3", "metal5", "hrhc",
        below_width_um=0.20, below_pitch_um=0.42, below_density=0.5,
        above_width_um=1.64, above_pitch_um=3.28, above_density=0.3,
    )
    script = _script(striped, 100.0, "ngspice")
    # Every metal3/metal5 stripe is painted and tied to one gp/op net label.
    assert script.count("label gp c metal3") == 1
    assert script.count("label op c metal5") == 1
    assert script.count("paint metal3") > 100
    assert script.count("paint metal5") > 5

    # FOX (below=None) and none (above=None) paint no neighbor metal at all.
    fox_only = CapGeometry("metal4", 0.2, 0.28, None, None, "hrhc")
    fox_script = _script(fox_only, 100.0, "ngspice")
    assert "label gp" not in fox_script and "label op" not in fox_script


def test_extraction_lengths_snap_to_coarser_stripe_period():
    # TopMetal1 at 0.3 density has period 10 * 3.28 = 32.8 um -> span = 4 * 32.8 = 131.2 um.
    geom = CapGeometry(
        "metal4", 0.2, 0.28, "metal3", "metal5", "hrhc",
        below_width_um=0.20, below_pitch_um=0.42, below_density=0.3,
        above_width_um=1.64, above_pitch_um=3.28, above_density=0.3,
    )
    l1, l2 = _extraction_lengths(geom)
    span = l2 - l1
    assert span >= 100.0
    assert (span / 32.8) == pytest.approx(round(span / 32.8), abs=1e-6)


def test_unused_density_for_fox_and_none_normalizes_to_same_geometry():
    a = _rounded(CapGeometry("metal4", 0.2, 0.28, None, None, "hrhc",
                             below_density=0.2, above_density=0.4))
    b = _rounded(CapGeometry("metal4", 0.2, 0.28, None, None, "hrhc",
                             below_density=0.9, above_density=0.8))
    assert a == b
    assert a.below_density == 1.0 and a.above_density == 1.0


@pytest.mark.slow
def test_real_magic_capacitance_increases_monotonically_with_density(tech):
    base = default_route(tech.cfg, tech.catalog, tech.stack)
    fox = tech.wire(replace(base, below_layer="FOX", above_layer="none"))
    caps = [
        tech.wire(replace(base, below_density=d, above_density=d)).c_ground_f_per_um
        for d in (0.1, 0.3, 0.5, 1.0)
    ]
    assert fox.c_ground_f_per_um < caps[0] < caps[1] < caps[2] < caps[3]
    # Below and above densities act independently.
    low_below = tech.wire(replace(base, below_density=0.1, above_density=0.5))
    high_below = tech.wire(replace(base, below_density=1.0, above_density=0.5))
    assert high_below.c_ground_f_per_um > low_below.c_ground_f_per_um


# -- backend capability flag ---------------------------------------------------

def test_backend_density_capability_defaults_false_and_magic_is_true():
    assert SiteWireRCBackend().supports_layer_density() is False
    assert AnalyticalWireRCBackend().supports_layer_density() is False
    assert FakeWireRCBackend().supports_layer_density() is True
    assert MagicWireRCBackend.supports_layer_density(FakeWireRCBackend()) is True


def test_wire_from_backend_forwards_density_only_when_supported(pdk):
    seen = {}

    class DensityAwareSite(SiteWireRCBackend):
        def supports_layer_density(self) -> bool:
            return True

        def rc_per_um(self, **kwargs):
            seen.update(kwargs)
            return super().rc_per_um(**kwargs)

    r = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                   below_density=0.4, above_density=0.8)
    wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None,
                      DensityAwareSite(), r)
    assert seen["below_density"] == pytest.approx(0.4)
    assert seen["above_density"] == pytest.approx(0.8)

    # FOX / none normalize forwarded density to 1.0.
    seen.clear()
    r_fox = make_route(pdk, below_layer="FOX", above_layer="none",
                       below_density=0.2, above_density=0.2)
    wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None,
                      DensityAwareSite(), r_fox)
    assert seen["below_layer"] is None and seen["above_layer"] is None
    assert seen["below_density"] == 1.0 and seen["above_density"] == 1.0

    # A LUT backend with supports_layer_density() == False does not receive density kwargs.
    lut_seen = {}

    class PlainLutBackend(SiteWireRCBackend):
        def rc_per_um(self, **kwargs):
            lut_seen.update(kwargs)
            return super().rc_per_um(**kwargs)

    wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None,
                      PlainLutBackend(), r)
    assert "below_density" not in lut_seen and "above_density" not in lut_seen


# -- adjacent-only rules & top/bottom layer edge cases in sweep & optimize -----

def test_adjacent_only_choices_across_stack(pdk):
    stack = pdk.stack
    assert below_choices(stack, "Metal1") == ("FOX",)
    assert above_choices(stack, "Metal1") == ("Metal2", "none")
    assert below_choices(stack, "Metal3") == ("FOX", "Metal2")
    assert above_choices(stack, "Metal3") == ("Metal4", "none")
    assert below_choices(stack, "TopMetal1") == ("FOX", "Metal4")
    assert above_choices(stack, "TopMetal1") == ("none",)


def test_sweep_density_across_all_layers_handles_bottom_and_top_cleanly(pdk):
    spec = parse_sweep({
        "sweep": {
            "x": {"param": "layer"},
            "group_by": [{"param": "below_density", "values": [0.3, 0.7]}],
            "below": "one_below",
            "above": "one_above",
        }
    })
    plan = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    assert plan.skipped == ()
    assert len(plan.routes) == 10  # 5 layers x 2 densities
    by_layer = {(r.route.layer, r.route.below_density): r.route for r in plan.routes}
    assert by_layer["Metal1", 0.3].below_layer == "FOX"
    assert by_layer["Metal1", 0.3].above_layer == "Metal2"
    assert by_layer["TopMetal1", 0.7].below_layer == "Metal4"
    assert by_layer["TopMetal1", 0.7].above_layer == "none"


def test_sweep_density_refuses_unsupported_backend_or_fox_or_none(pdk):
    spec = parse_sweep({"sweep": {
        "x": {"param": "below_density", "from": 0.1, "to": 1.0},
    }})
    with pytest.raises(PlanError, match="does not model layer density"):
        plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                   wire_rc_backend=SiteWireRCBackend())

    fox_spec = parse_sweep({"sweep": {
        "x": {"param": "below_density", "values": [0.3, 0.7]},
        "fixed": {"below_layer": "FOX"},
    }})
    with pytest.raises(PlanError, match="below_density.*FOX"):
        plan_sweep(fox_spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)

    none_spec = parse_sweep({"sweep": {
        "x": {"param": "above_density", "values": [0.3, 0.7]},
        "fixed": {"above_layer": "none"},
    }})
    with pytest.raises(PlanError, match="above_density.*none"):
        plan_sweep(none_spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def test_optimize_locks_density_and_refuses_free_density(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    base = """
[optimize]
name = "t"

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
below_layer = "one_below"
above_layer = "one_above"
below_density = 0.4
above_density = 0.6
family = "buf"
end_load = true
supply_pin_ohms = 50.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1

[free]
layer = "all"
drive = [4]
"""
    p_file = tmp_path / "opt.toml"
    p_file.write_text(base)
    problem = load_problem(p_file)
    check_problem(problem, tech)
    assert problem.locked["below_density"] == pytest.approx(0.4)
    assert problem.locked["above_density"] == pytest.approx(0.6)
    assert problem.grid(tech, "layer").values == tuple(tech.stack.names())

    # Round-trip preserves densities.
    rt = tmp_path / "rt.toml"
    rt.write_text(dump_problem(problem))
    assert load_problem(rt).locked["below_density"] == pytest.approx(0.4)

    # Freeing density is refused because capacitance is monotonic in density.
    bad = tmp_path / "bad.toml"
    bad.write_text(base.replace("below_density = 0.4\n", "").replace(
        "[free]\n", "[free]\nbelow_density = [0.2, 0.8]\n"))
    with pytest.raises(PlanError, match="density is always locked"):
        load_problem(bad)


def test_legacy_ground_plane_keys_raise_clear_migration_errors(tmp_path):
    from longhaul.config import load_config
    from conftest import DEMO_CONFIG

    bad_cfg = tmp_path / "old.toml"
    bad_cfg.write_text(DEMO_CONFIG.read_text().replace("below_layer =", "ground_plane ="))
    with pytest.raises(ConfigError, match="wire.ground_plane was renamed wire.below_layer"):
        load_config(bad_cfg)

    bad_solve = tmp_path / "solve.toml"
    bad_solve.write_text('[solve]\nground_plane = "Metal3"\n')
    with pytest.raises(PlanError, match="solve.ground_plane was renamed solve.below_layer"):
        load_solve(bad_solve)

    with pytest.raises(PlanError, match="sweep.plane was renamed sweep.below"):
        parse_sweep({"sweep": {"x": {"param": "drive"}, "plane": "one_below"}})


# -- GUI density graying out ---------------------------------------------------

def test_gui_grays_out_density_for_non_density_backend_and_fox_none(qtbot, pdk, tmp_path):
    from longhaul.gui.main_window import MainWindow

    # Layout-capable backend (Magic): enabled for metal layers, grayed out for FOX/none.
    magic_tech = fake_tech(pdk, tmp_path / "magic")
    w = MainWindow(magic_tech, solve_fn=fake_solve, debounce_ms=5000)
    qtbot.addWidget(keep_alive(w))
    assert w.below_density_slider.isEnabled()
    assert w.above_density_slider.isEnabled()
    w.below_check.setChecked(False)
    assert not w.below_density_slider.isEnabled()
    assert not w.below_scale_slider.isEnabled()
    assert w.above_density_slider.isEnabled()
    w.above_check.setChecked(False)
    assert not w.above_density_slider.isEnabled()
    assert not w.above_scale_slider.isEnabled()

    # Non-layout LUT backend (supports planes, does NOT support density): grayed out everywhere.
    lut_tech = fake_tech(pdk, tmp_path / "lut")
    lut_tech.wire_rc_backend = SiteWireRCBackend()
    w_lut = MainWindow(lut_tech, solve_fn=fake_solve, debounce_ms=5000)
    qtbot.addWidget(keep_alive(w_lut))
    assert w_lut.below_combo.currentText() == "Metal3"
    assert w_lut.above_combo.currentText() == "TopMetal1"
    assert not w_lut.below_density_slider.isEnabled()
    assert not w_lut.above_density_slider.isEnabled()
    assert "does not model" in w_lut.below_density_slider.toolTip()

    # Optimize tab also grays out density for LUT backend.
    opt = w_lut.optimize_tab
    assert not opt.below_density_slider.isEnabled()
    assert not opt.above_density_slider.isEnabled()

    # Sweep tab omits density from axis combos and disables its fixed cells for LUT backend.
    sw = w_lut.sweep_tab
    x_params = [sw.x_combo.itemData(i) for i in range(sw.x_combo.count())]
    assert "below_density" not in x_params and "above_density" not in x_params
    below_item = sw.fixed_table.item(sw._fixed_row["below_density"], 1)
    assert not bool(below_item.flags())

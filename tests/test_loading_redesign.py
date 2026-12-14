"""Wire loading redesign Tasks 1-2: plane scales, identities, refusals and text."""

import dataclasses
import inspect
import re
from pathlib import Path

import pytest
from conftest import DEMO_CONFIG, REFERENCE_CONFIG
from helpers import (
    FixedTransientBackend,
    SiteWireRCBackend,
    _demo_text,
    config_with_key,
    fake_tech,
)
from helpers import route as make_route

from longhaul import outputs
from longhaul.cache import _config_settings, probe_key
from longhaul.config import Range, load_config
from longhaul.deck import _wire_header, build_deck
from longhaul.errors import ConfigError, PlanError, RouteError
from longhaul.magic_cap import CapPerUm
from longhaul.model import (
    RouteInputs,
    end_spec,
    route_facts,
    scale_refusal,
    validate_route,
    wire_from_backend,
    wire_model,
)
from longhaul.optimize import Schedule, run_wave
from longhaul.optimize_spec import load_problem
from longhaul.probe import extracted_cap_per_um
from longhaul.solve_file import load_solve, parse_solve
from longhaul.sweep import plan_sweep, run_sweep
from longhaul.sweep_spec import dump_sweep, parse_sweep
from longhaul.tech import load_tech
from longhaul.wire_rc import (
    AnalyticalWireRCBackend,
    MagicWireRCBackend,
    RCPerUm,
    WireRCBackend,
)


def exact(value):
    return pytest.approx(value, rel=1e-12, abs=0.0)


class SplitBackend(SiteWireRCBackend):
    """A site backend with an explicit 10/20/30 aF/um split and 100 aF/um coupling."""

    def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um, below_layer, above_layer,
                  below_density=1.0, above_density=1.0, rules=None, stack=None,
                  cancel=None):
        return RCPerUm(
            r_ohm_per_um=0.05,
            c_f_per_um=160e-18,
            c_ground_f_per_um=60e-18,
            c_couple_f_per_um=100e-18,
            c_below_f_per_um=10e-18,
            c_above_f_per_um=20e-18,
            c_sub_f_per_um=30e-18,
        )


def fake_split_cap(_geometry=None):
    return CapPerUm(100.0, 10.0, 20.0, 30.0)


# -- decision 1 & 3 & 4: route fields and the scaling rule ----------------------


def test_route_fields_replace_cap_multiplier_with_scales():
    names = [f.name for f in dataclasses.fields(RouteInputs)]
    assert "cap_multiplier" not in names
    assert names.index("below_scale") == names.index("above_density") + 1
    assert names.index("above_scale") == names.index("below_scale") + 1
    assert RouteInputs.__dataclass_fields__["below_scale"].default == 1.0
    assert RouteInputs.__dataclass_fields__["above_scale"].default == 1.0


def test_below_scale_scales_only_the_cap_below(pdk):
    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       below_scale=2.0)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    assert wire.c_ground_f_per_um == exact(70e-18)
    assert wire.c_couple_f_per_um == exact(100e-18)
    assert wire.c_f_per_um == exact(170e-18)
    assert wire.c_ground_raw_f_per_um == exact(60e-18)
    assert wire.c_below_f_per_um == exact(10e-18)
    assert wire.c_above_f_per_um == exact(20e-18)
    assert wire.c_sub_f_per_um == exact(30e-18)
    assert (wire.below_scale, wire.above_scale) == (2.0, 1.0)
    assert not hasattr(wire, "cap_multiplier")
    assert not hasattr(wire, "c_couple_unscaled_f_per_um")
    assert extracted_cap_per_um(wire) == exact(160e-18)


def test_above_scale_scales_only_the_cap_above(pdk):
    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       above_scale=2.0)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    assert wire.c_ground_f_per_um == exact(80e-18)
    assert wire.c_couple_f_per_um == exact(100e-18)
    assert wire.c_f_per_um == exact(180e-18)
    assert wire.c_ground_raw_f_per_um == exact(60e-18)


def test_wire_from_backend_applies_the_same_rule_and_forwards_no_multiplier(pdk):
    class RecordingSplit(SplitBackend):
        def __init__(self):
            self.seen = {}

        def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um, below_layer,
                      above_layer, below_density=1.0, above_density=1.0,
                      rules=None, stack=None, cancel=None):
            self.seen = {
                "cfg": cfg, "pvt": pvt, "layer": layer, "width_um": width_um,
                "spacing_um": spacing_um, "below_layer": below_layer,
                "above_layer": above_layer, "below_density": below_density,
                "above_density": above_density, "rules": rules, "stack": stack,
                "cancel": cancel,
            }
            return super().rc_per_um(
                cfg, pvt, layer, width_um, spacing_um, below_layer, above_layer,
                below_density, above_density, rules, stack, cancel)

    backend = RecordingSplit()
    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       below_scale=2.0, above_scale=1.5)
    wire = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                             backend, route)
    assert wire.c_ground_f_per_um == exact(10e-18 * 2 + 20e-18 * 1.5 + 30e-18)
    assert wire.c_couple_f_per_um == exact(100e-18)
    assert wire.c_f_per_um == exact(180e-18)
    assert wire.c_below_f_per_um == exact(10e-18)
    assert wire.c_above_f_per_um == exact(20e-18)
    assert wire.c_sub_f_per_um == exact(30e-18)
    assert wire.c_ground_raw_f_per_um == exact(60e-18)
    assert (wire.below_scale, wire.above_scale) == (2.0, 1.5)
    assert "cap_multiplier" not in backend.seen


def test_the_substrate_is_never_scaled(pdk, tmp_path):
    route = make_route(pdk, below_layer="FOX", above_layer="TopMetal1",
                       below_scale=2.0)
    assert route.below_scale == 1.0
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    assert wire.c_ground_f_per_um == exact(60e-18)
    assert wire.c_f_per_um == exact(160e-18)
    assert wire.below_scale == 1.0
    none = make_route(pdk, below_layer="Metal3", above_layer="none", above_scale=2.0)
    assert none.above_scale == 1.0
    # The forced scale cannot split the probe key.
    tech = fake_tech(pdk, tmp_path)
    one = make_route(pdk, below_layer="FOX", above_layer="TopMetal1", below_scale=1.0)
    two = make_route(pdk, below_layer="FOX", above_layer="TopMetal1", below_scale=2.0)
    assert probe_key(tech, one, 2) == probe_key(tech, two, 2)


def test_route_facts_carry_extracted_values_and_scales(pdk):
    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       below_scale=2.0, above_scale=1.5)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    facts = route_facts(pdk.cfg, pdk.pvt, pdk.catalog, route, wire,
                        end_spec(pdk.cfg, pdk.catalog, route), 3)
    assert (facts.below_scale, facts.above_scale) == (2.0, 1.5)
    assert not hasattr(facts, "cap_multiplier")
    assert facts.c_couple_raw_f_per_um == exact(100e-18)
    assert facts.c_ground_raw_f_per_um == exact(60e-18)
    assert facts.c_below_raw_f_per_um == exact(10e-18)
    assert facts.c_above_raw_f_per_um == exact(20e-18)
    assert facts.c_sub_raw_f_per_um == exact(30e-18)
    assert facts.c_ground_f_per_um == exact(80e-18)
    assert facts.c_f_per_um == exact(180e-18)


def test_validate_route_checks_both_scales_against_the_config_minimum(pdk):
    with pytest.raises(RouteError, match=r"below_scale: .*below the minimum"):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack,
                       make_route(pdk, below_scale=-0.05))
    with pytest.raises(RouteError, match=r"above_scale: .*below the minimum"):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack,
                       make_route(pdk, above_scale=-0.05))


def test_a_scale_below_one_is_same_direction_switching(pdk):
    # The scale is an effective Miller factor on the crossing signal routes:
    # below 1 they switch with the route, so 0.5 is valid and halves the cap.
    assert pdk.cfg.below_scale.min == 0.0 and pdk.cfg.above_scale.min == 0.0
    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       below_scale=0.5, above_scale=0.0)
    validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    # 10 x 0.5 below + 20 x 0 above + 30 substrate; coupling as extracted.
    assert wire.c_ground_f_per_um == exact(35e-18)
    assert wire.c_f_per_um == exact(135e-18)


# -- decision 5: scales need the split -----------------------------------------


def test_scale_refusal_and_skipped_points(pdk, tmp_path):
    no_split = RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16)
    message = ("wire RC: site: reports no under/over/substrate split, so "
               "below_scale and above_scale must be 1")
    scaled = make_route(pdk, below_scale=1.2)
    assert scale_refusal(no_split, scaled, "site") == message
    assert scale_refusal(no_split, make_route(pdk), "site") is None
    split = RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16, 1e-16, 0.1e-16, 0.1e-16)
    assert scale_refusal(split, scaled, "site") is None
    with pytest.raises(ConfigError, match=re.escape(message)):
        wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                          SiteWireRCBackend(), scaled)

    # A sweep skips the refused point with that reason instead of raising mid-run.
    tech = fake_tech(pdk, tmp_path, wire_rc_backend=SiteWireRCBackend())
    spec = parse_sweep({"sweep": {
        "x": {"param": "length_um", "values": [1000.0]},
        "fixed": {"below_scale": 1.2},
    }})
    planned = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                         wire_rc_backend=tech.wire_rc_backend)
    calls = []

    def fake_solve(*args, **kwargs):
        calls.append(1)
        raise AssertionError("a refused route must not run")

    got = list(run_sweep(tech, planned, "s", solve_fn=fake_solve))
    assert calls == []
    assert len(got) == 1 and got[0].result is None
    assert got[0].error == message

    # The optimizer records a skipped candidate with the same reason.
    route = planned.routes[0].route
    with Schedule(tech, jobs=1) as schedule:
        wave = run_wave(schedule, [(route, 0.5)], wave=1,
                        solve_fn=lambda *a, **k: pytest.fail("must be skipped"))
    assert wave.rows[0].status == "skipped"
    assert wave.rows[0].reason == message


# -- decision 2: config ---------------------------------------------------------


@pytest.mark.parametrize("path", [
    DEMO_CONFIG,
    DEMO_CONFIG.parent / "demo-variation.toml",
    DEMO_CONFIG.parent / "lsf.toml",
    REFERENCE_CONFIG,
])
def test_shipped_configs_have_both_scale_ranges_and_no_cap_multiplier(path):
    cfg = load_config(path)
    expected = Range(default=1.0, min=0.0, max=2.0, step=0.05)
    assert cfg.below_scale == expected
    assert cfg.above_scale == expected
    assert not hasattr(cfg, "cap_multiplier")


def test_absent_scale_tables_use_the_default_range(tmp_path):
    text = _demo_text()
    text = re.sub(r"(?ms)^\[wire\.below_scale\].*?(?=^\[)", "", text)
    text = re.sub(r"(?ms)^\[wire\.above_scale\].*?(?=^\[)", "", text)
    path = tmp_path / "c.toml"
    path.write_text(text)
    cfg = load_config(path)
    expected = Range(default=1.0, min=0.0, max=2.0, step=0.05)
    assert (cfg.below_scale, cfg.above_scale) == (expected, expected)


def test_a_config_still_declaring_wire_cap_multiplier_is_refused(tmp_path):
    text = _demo_text()
    text = re.sub(r"(?ms)^\[wire\.below_scale\].*?(?=^\[)", "", text)
    text = re.sub(r"(?ms)^\[wire\.above_scale\].*?(?=^\[)", "", text)
    text += ("\n[wire.cap_multiplier]\ndefault = 1.1\nmin = 1.0\n"
             "max = 2.0\nstep = 0.05\n")
    path = tmp_path / "old.toml"
    path.write_text(text)
    expected = ("wire.cap_multiplier was removed in 0.10.0: same-layer coupling "
                "is never scaled (Active side routes simulate switching neighbors); "
                "[wire.below_scale] and [wire.above_scale] scale the caps to the "
                "layers below and above. Delete [wire.cap_multiplier].")
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert str(caught.value) == expected


def test_config_settings_record_both_scale_ranges(pdk, tmp_path):
    settings = _config_settings(fake_tech(pdk, tmp_path))
    assert "cap_multiplier" not in settings
    assert settings["below_scale"] == dataclasses.asdict(pdk.cfg.below_scale)
    assert settings["above_scale"] == dataclasses.asdict(pdk.cfg.above_scale)


def test_example_optimize_file_no_longer_names_cap_multiplier():
    path = Path(__file__).parents[1] / "configs" / "delay-example.optimize.toml"
    assert "cap_multiplier" not in path.read_text()


# -- decision 6: backend API ---------------------------------------------------


def test_no_rc_backend_api_declares_cap_multiplier(pdk):
    for backend in (WireRCBackend, MagicWireRCBackend, AnalyticalWireRCBackend):
        assert "cap_multiplier" not in inspect.signature(
            backend.rc_per_um).parameters
    backend = AnalyticalWireRCBackend()
    rc = backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer="Metal4", width_um=0.2,
        spacing_um=0.5, below_layer=None, above_layer=None)
    assert rc.c_below_f_per_um == 0.0 and rc.c_above_f_per_um == 0.0
    assert rc.c_sub_f_per_um == rc.c_ground_f_per_um


def test_a_site_backend_declaring_cap_multiplier_is_refused_at_load(
        tmp_path, monkeypatch):
    module = tmp_path / "legacy_rc.py"
    module.write_text(
        "from longhaul.wire_rc import RCPerUm, WireRCBackend\n"
        "class Legacy(WireRCBackend):\n"
        "    name = 'legacy'\n"
        "    identity = 'legacy:1'\n"
        "    def supports_over_under_planes(self): return True\n"
        "    def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um,\n"
        "                  below_layer, above_layer, cap_multiplier, **kwargs):\n"
        "        return RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16)\n"
        "def make_backend(cfg): return Legacy()\n")
    monkeypatch.syspath_prepend(tmp_path)
    path = config_with_key(tmp_path, "rc.backend", "legacy_rc:make_backend")
    expected = ("wire RC backend legacy: rc_per_um still takes cap_multiplier, "
                "which was removed in 0.10.0; delete the parameter (longhaul scales "
                "the plane caps itself)")
    with pytest.raises(ConfigError) as caught:
        load_tech(path, cache_dir=tmp_path / "cache",
                  transient_backend=FixedTransientBackend())
    assert str(caught.value) == expected

    # **kwargs alone passes the signature check.
    kw = tmp_path / "kwargs_rc.py"
    kw.write_text(
        "from longhaul.wire_rc import RCPerUm, WireRCBackend\n"
        "class Kw(WireRCBackend):\n"
        "    name = 'kwargs'\n"
        "    identity = 'kwargs:1'\n"
        "    def supports_over_under_planes(self): return True\n"
        "    def rc_per_um(self, **kwargs):\n"
        "        return RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16)\n"
        "def make_backend(cfg): return Kw()\n")
    path = config_with_key(tmp_path, "rc.backend", "kwargs_rc:make_backend")
    tech = load_tech(path, cache_dir=tmp_path / "cache",
                     transient_backend=FixedTransientBackend())
    assert tech.wire_rc_backend.name == "kwargs"


# -- decision 7: study files ---------------------------------------------------


def test_old_solve_file_cap_multiplier_is_refused(tmp_path):
    path = tmp_path / "solve.toml"
    path.write_text("[solve]\ncap_multiplier = 1.1\n")
    message = ("solve.cap_multiplier was removed in 0.10.0: coupling is never "
               "scaled; use below_scale and above_scale for the layers below and "
               "above")
    with pytest.raises(PlanError) as caught:
        load_solve(path)
    assert str(caught.value) == message


@pytest.mark.parametrize("doc", [
    {"sweep": {"x": {"param": "cap_multiplier"}}},
    {"sweep": {"x": {"param": "drive"},
               "fixed": {"cap_multiplier": 1.1}}},
])
def test_old_sweep_cap_multiplier_is_refused_naming_key_and_replacement(doc):
    with pytest.raises(PlanError) as caught:
        parse_sweep(doc)
    text = str(caught.value)
    assert "cap_multiplier" in text and "was removed in 0.10.0" in text
    assert "coupling is never scaled" in text
    assert "below_scale and above_scale" in text


def test_old_optimizer_cap_multiplier_is_refused(tmp_path):
    for table in ("lock", "free"):
        path = tmp_path / f"{table}.toml"
        path.write_text(
            f"[optimize]\nname = 'old'\n\n[objective]\ndelay = 1.0\n\n"
            f"[{table}]\ncap_multiplier = 1.1\n")
        with pytest.raises(PlanError) as caught:
            load_problem(path)
        text = str(caught.value)
        assert f"{table}.cap_multiplier was removed in 0.10.0" in text
        assert "below_scale and above_scale" in text


def test_new_scales_are_accepted_in_solve_sweep_and_optimize(tmp_path):
    solve = parse_solve({"solve": {"below_scale": 1.2, "above_scale": 1.1}})
    assert solve.values == {"below_scale": 1.2, "above_scale": 1.1}
    assert parse_solve({"solve": {}}).values == {}
    spec = parse_sweep({"sweep": {
        "x": {"param": "below_scale", "values": [1.0, 1.2]},
        "fixed": {"above_scale": 1.1},
    }})
    assert spec.x.param == "below_scale"
    assert parse_sweep(
        __import__("tomllib").loads(dump_sweep(spec))) == spec
    path = tmp_path / "opt.toml"
    path.write_text(
        "[optimize]\nname = 'new'\n[objective]\ndelay = 1.0\n"
        "[lock]\nmax_tran_ns = 0.5\nbelow_scale = 1.2\nabove_scale = 1.1\n"
        "[free]\ndrive = [4]\n")
    problem = load_problem(path)
    assert problem.locked["below_scale"] == 1.2
    assert problem.locked["above_scale"] == 1.1
    assert "below_scale" not in problem.free


@pytest.mark.parametrize("sweep, match", [
    ({"x": {"param": "layer"}, "group_by": [{"param": "below_scale"}],
      "below": "fox"}, r"below_scale.*FOX"),
    ({"x": {"param": "layer"}, "group_by": [{"param": "above_scale"}],
      "above": "none"}, r"above_scale.*none"),
    ({"x": {"param": "below_scale", "values": [1.0, 1.2]},
      "fixed": {"below_layer": "FOX"}}, r"below_scale.*FOX"),
    ({"x": {"param": "above_scale", "values": [1.0, 1.2]},
      "fixed": {"above_layer": "none"}}, r"above_scale.*none"),
])
def test_sweeping_a_scale_on_an_absent_plane_is_refused(pdk, sweep, match):
    with pytest.raises(PlanError, match=match):
        plan_sweep(parse_sweep({"sweep": sweep}), pdk.cfg, pdk.catalog,
                   pdk.stack, pdk.th)


# -- decision 8: text ----------------------------------------------------------


def test_deck_wire_header_states_each_scale(pdk):
    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       below_scale=1.2, above_scale=1.1)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    text = " ".join(line.lstrip("* ").strip() for line in _wire_header(route, wire))
    assert ("x 1.2 on the cap to Metal3 below; x 1.1 on the cap to TopMetal1 above"
            " (extracted: 0.06 fF ground + 0.1 fF coupling)") in text
    one = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                     below_scale=1.2)
    one_wire = wire_model(*pdk.model_args, one, cap_fn=fake_split_cap)
    one_text = " ".join(line.lstrip("* ").strip() for line in _wire_header(one, one_wire))
    assert "x 1.2 on the cap to Metal3 below (extracted:" in one_text
    assert "above" not in one_text.split("(extracted:")[0]
    plain = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1")
    plain_wire = wire_model(*pdk.model_args, plain, cap_fn=fake_split_cap)
    plain_text = " ".join(
        line.lstrip("* ").strip() for line in _wire_header(plain, plain_wire))
    assert "on the cap to" not in plain_text


def _facts_result(pdk, *, below_scale=1.0, above_scale=1.0, active=False):
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    route = make_route(pdk, below_layer="Metal3", above_layer="TopMetal1",
                       below_scale=below_scale, above_scale=above_scale)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    facts = route_facts(pdk.cfg, pdk.pvt, pdk.catalog, route, wire,
                        end_spec(pdk.cfg, pdk.catalog, route), 4)
    probe = ProbeResult(
        key="k", n_stages=4, stage_length_um=route.length_um / 4,
        delay_rise_s=1e-9, delay_fall_s=1e-9,
        tran_rise_s=(1e-10,) * 4, tran_fall_s=(1e-10,) * 4,
        run_dir=Path("/tmp"), seconds=1.0, ngspice_runs=1, cached=False,
        mode="active" if active else "lumped")
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=4, probe=probe,
        best_n=4, best_worst_tran_s=1e-10, probe_keys=(), simulated=1, cached=0,
        ngspice_runs=1, seconds=1.0, cell_count=4, cell_area_um2=40.32,
        error=None, facts=facts)


def test_rc_detail_closing_line_names_scaled_planes(pdk):
    detail = outputs.by_name("c_stage_f").detail
    assert detail is not None
    both = detail(_facts_result(pdk, below_scale=1.2, above_scale=1.1))
    assert both is not None
    assert both.splitlines()[-1] == (
        "under x 1.2, over x 1.1; substrate and coupling as extracted")
    active = detail(_facts_result(pdk, below_scale=1.2, above_scale=1.1, active=True))
    assert active is not None
    assert active.splitlines()[-1] == (
        "under x 1.2, over x 1.1; substrate and coupling as extracted; "
        "the active deck simulates the neighbors")
    plain = detail(_facts_result(pdk))
    assert plain is not None and plain.splitlines()[-1] == "as extracted"
    plain_active = detail(_facts_result(pdk, active=True))
    assert plain_active is not None
    assert plain_active.splitlines()[-1] == (
        "as extracted; the active deck simulates the neighbors")
    # The effective rows scale under/over only; coupling and substrate stay extracted.
    values = outputs.values(_facts_result(pdk, below_scale=1.2, above_scale=1.1))
    stage = 5000.0 / 4
    assert values["c_couple_stage_f"] == exact(100e-18 * stage)
    assert values["c_below_stage_f"] == exact(10e-18 * 1.2 * stage)
    assert values["c_above_stage_f"] == exact(20e-18 * 1.1 * stage)
    assert values["c_sub_stage_f"] == exact(30e-18 * stage)


def test_scale_labels_are_shared_and_cap_multiplier_is_gone():
    from longhaul.gui import labels

    assert labels.setting_label("below_scale") == "Below scale"
    assert labels.setting_label("above_scale") == "Above scale"
    assert "cap_multiplier" not in labels.SETTING_LABELS


def test_lumped_deck_at_scale_one_uses_no_multiplier(pdk):
    route = make_route(pdk, family="buf", drive=4)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_split_cap)
    end = end_spec(pdk.cfg, pdk.catalog, route)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: pdk.cfg.lpe_prebuilt[0] / f"{c.name}.spice" for c in cells}
    deck = build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, 3, "rise",
                      end=end, netlists=netlists, max_tran_ns=0.5)
    assert "cap multiplier" not in deck.text
    caps = []
    for line in deck.text.splitlines():
        if re.match(r"^C[ab]\d+_\d+ ", line):
            caps.append(float(line.split()[-1]))
    assert sum(caps) == pytest.approx(wire.c_f_per_um * route.length_um, rel=1e-6, abs=0.0)

"""Every Config field is classified, and its effect on the probe key is tested."""

import dataclasses
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import fake_tech, route

from longhaul.cache import probe_key
from longhaul.config import Config, LayerSetting, LsfSettings, Range
from longhaul.model import end_spec
from longhaul.sides import SideRoutes

# How each Config field can reach a probe key:
#   deck  - the deck text, its measures/waveform metadata, or the content of a
#           file a deck reads (directly or through the loaded catalog/stack);
#   post  - probe_key_parts["post"] explicitly (route, wire, pvt, th, end, cells);
#   run   - only run defaults, grids, search/execution policy or reporting;
#   path  - a file location whose content is covered through the files part.
COVERAGE: dict[str, str] = {
    "path": "run",
    "liberty_search_paths": "post",
    "liberty_sources": "post",
    "liberty_workers": "run",
    "liberty_skip_kinds": "run",
    "liberty_index_dir": "run",
    "pvt_regex": "post",
    "corner_names": "post",
    "cell_regex": "post",
    "boundary_regex": "post",
    "decap_regex": "post",
    "decap_default_cell": "run",
    "decap_count_default": "run",
    "decap_count_max": "run",
    "decap_pin_ohms": "run",
    "decap_neighbors_default": "run",
    "default_family": "run",
    "default_drive": "run",
    "default_length_um": "run",
    "mesh": "deck",
    "mesh_rc_fraction": "deck",
    "length_step_um": "run",
    "layer": "run",
    "below_layer": "run",
    "above_layer": "run",
    "below_density": "run",
    "above_density": "run",
    "below_scale": "run",
    "above_scale": "run",
    "via_cut_choices": "run",
    "via_cuts_default": "run",
    "width_factor": "run",
    "spacing_factor": "run",
    "magic_tech": "post",
    "magicrc": "post",
    "magic_style": "post",
    "rc_corner": "post",
    "tc_reference_c": "post",
    "magic_layers": "post",
    "magic_vias": "post",
    "tc1_ppm_per_k": "post",
    "supply_pin_ohms": "run",
    "vdd_boost_pct": "run",
    "default_max_tran_ns": "run",
    "max_tran_step_ns": "run",
    "stimulus_ramp_ns": "deck",
    "max_tran_range_ns": "run",
    "predriver": "run",
    "max_stages": "run",
    "tran_step_ps": "deck",
    "tran_step_auto": "deck",
    "tran_step_scale": "deck",
    "tran_step_divisor": "deck",
    "delay_target_swing_pct": "deck",
    "ir_window_start_pct": "deck",
    "ir_window_end_pct": "deck",
    "end_load_enabled": "run",
    "end_load_family": "post",
    "end_load_drive": "post",
    "polarity_policy": "run",
    "restore_family": "post",
    "restore_drive": "post",
    "restore_fanout": "post",
    "lef_files": "post",
    "netlists": "deck",
    "lpe_gds": "path",
    "lpe_prebuilt": "path",
    "reduce_algorithm": "deck",
    "reduce_tau": "deck",
    "reduce_max_fill": "deck",
    "reduce_r_threshold": "deck",
    "reduce_short_body_to_rail": "deck",
    "reduce_merge_devices": "deck",
    "reduce_merge_key_params": "deck",
    "reduce_merge_bucket": "deck",
    "reduce_merge_sort_param": "deck",
    "reduce_binary": "deck",
    "osdi": "deck",
    "models": "deck",
    "variation_sigma": "run",
    "variation_sigma_max": "run",
    "execution_lsf": "run",
    "local_max_jobs": "run",
    "abort_on_failure": "run",
    "rail_pins": "deck",
    "lpe_prebuilt_libraries": "path",
    "simulator": "deck",
    "simulator_args": "post",
    "deck_lines": "deck",
    "deck_timeout_min": "run",
    "rc_backend": "post",
    "shield_tap_um": "deck",
    "probe_window": "run",
    "theme": "run",
    "time_unit": "run",
    "length_unit": "run",
    "optimize_column_order": "run",
    "optimize_hidden_columns": "run",
    "lef_ignore_layers": "post",
    "rc_options": "post",
    "accurate_mesh": "deck",
    "mesh_pieces": "deck",
}

_RESTORER_FIELDS = {"restore_family", "restore_drive", "restore_fanout"}

# Deck/post fields whose value on the demo technology changes the key.
_COARSE = {3: 1e-8}

PERTURBATIONS: dict[str, object] = {
    "mesh": 250.0,
    "mesh_rc_fraction": LayerSetting(0.02),
    "shield_tap_um": 25.0,
    "stimulus_ramp_ns": 0.02,
    "tran_step_auto": False,
    "tran_step_ps": 7.0,
    "tran_step_scale": 0.5,
    "tran_step_divisor": LayerSetting(40.0),
    "delay_target_swing_pct": 40.0,
    "ir_window_start_pct": 20.0,
    "ir_window_end_pct": 80.0,
    "end_load_family": "inv",
    "end_load_drive": 8,
    "restore_family": "buf",
    "restore_drive": 4,
    "restore_fanout": 5,
    "magic_layers": lambda cfg: {**cfg.magic_layers, "Metal4": "metal5"},
    "magic_vias": lambda cfg: {**cfg.magic_vias, "Via1": "via4"},
    "tc1_ppm_per_k": lambda cfg: {**cfg.tc1_ppm_per_k, "Metal4": 1234},
    "tc_reference_c": 0.0,
    "rc_corner": "lrlc",
    "models": lambda cfg: (replace(cfg.models[0], section=cfg.models[0].section + "_x"),),
    "osdi": lambda cfg: (cfg.osdi[1],),
    "simulator_args": ("-n",),
    "deck_lines": (".option reltol=1e-4",),
    "accurate_mesh": True,
    "mesh_pieces": 3,
}

# Deck/post fields a config-only perturbation of the fixed demo technology
# cannot exercise; each reason says where the effect is keyed instead.
EXCUSED: dict[str, str] = {
    "liberty_search_paths": "selects the Liberty files at load; the loaded PVT/cells they yield are keyed in post",
    "liberty_sources": "selects the Liberty files at load; the loaded PVT/cells they yield are keyed in post",
    "pvt_regex": "parses the PVT at load; the loaded pvt is keyed in post",
    "corner_names": "parses the PVT at load; the loaded pvt is keyed in post",
    "cell_regex": "selects catalog cells at load; the used cells' digests are keyed in post",
    "boundary_regex": "selects pre-driver and end-load cells at load; the used cells' digests are keyed in post",
    "decap_regex": "selects catalog decaps at load; the used decaps' digests are keyed in post",
    "magic_tech": "read into Magic rules at load; its effect on wire RC is keyed in post.wire",
    "magicrc": "read by Magic extraction at load; its effect on wire RC is keyed in post.wire",
    "magic_style": "only the Magic capacitance extraction reads it; the test backend supplies fixed C",
    "lef_files": "read into the layer/cell stack at load; its effect on pins and wire is keyed in post/deck",
    "lef_ignore_layers": "drops layers from the tech-LEF stack at load; the loaded stack's effect on pins and wire is keyed in post/deck",
    "rc_backend": "selects the wire-RC backend at load; the demo uses Magic, not a site factory",
    "rc_options": "backend-owned options; the demo uses Magic, which reads none of them; a site backend's options reach wire values keyed in post.wire",
    "simulator": "selects the transient backend at load; the demo uses ngspice (Spectre needs an install); its backend identity is the simulator part",
    "rail_pins": "only changes catalog cells' auxiliary rail pins at load; the demo cells have none",
    "netlists": "read at load for cell port order; the loaded catalog reaches the deck text",
    "reduce_algorithm": "shapes the reduced cell netlist file the deck includes; the test technology fixes netlist files",
    "reduce_tau": "shapes the reduced cell netlist file the deck includes; the test technology fixes netlist files",
    "reduce_max_fill": "shapes the reduced cell netlist file the deck includes; the test technology fixes netlist files",
    "reduce_r_threshold": "shapes the reduced cell netlist file the deck includes; the test technology fixes netlist files",
    "reduce_short_body_to_rail": "shapes the reduced cell netlist file the deck includes; the test technology fixes netlist files",
    "reduce_merge_devices": "affects the reduced cell netlist included by the deck",
    "reduce_merge_key_params": "affects the reduced cell netlist included by the deck",
    "reduce_merge_bucket": "affects the reduced cell netlist included by the deck",
    "reduce_merge_sort_param": "affects the reduced cell netlist included by the deck",
    "reduce_binary": "shapes the reduced cell netlist file the deck includes; the test technology fixes netlist files",
}

# Every run field with a valid perturbation; none may change the key.
RUN_PERTURBATIONS: dict[str, object] = {
    "path": Path("/other/config.toml"),
    "default_family": "inv",
    "default_drive": 8,
    "default_length_um": 1234.0,
    "length_step_um": 50.0,
    "layer": "Metal2",
    "below_layer": "Metal1",
    "above_layer": "Metal3",
    "below_density": Range(0.4, 0.1, 1.0, 0.1),
    "above_density": Range(0.4, 0.1, 1.0, 0.1),
    "below_scale": Range(1.5, 1.0, 2.0, 0.05),
    "above_scale": Range(1.5, 1.0, 2.0, 0.05),
    "via_cut_choices": (2,),
    "via_cuts_default": 2,
    "width_factor": Range(2.0, 1.0, 10.0, 0.5),
    "spacing_factor": Range(2.0, 1.0, 10.0, 0.5),
    "supply_pin_ohms": Range(20.0, 0.0, 200.0, 10.0),
    "vdd_boost_pct": Range(5.0, -10.0, 20.0, 1.0),
    "decap_default_cell": "sg13cmos5l_decap_8",
    "decap_count_default": 2,
    "decap_count_max": 16,
    "decap_pin_ohms": Range(50.0, 0.0, 600.0, 50.0),
    "decap_neighbors_default": True,
    "default_max_tran_ns": 0.9,
    "max_tran_step_ns": 0.1,
    "max_tran_range_ns": (0.02, 1.5),
    "predriver": "sg13cmos5l_inv_2",
    "max_stages": 32,
    "end_load_enabled": False,
    "polarity_policy": "even",
    "variation_sigma": 2.0,
    "variation_sigma_max": 9.0,
    "execution_lsf": LsfSettings(
        enabled=True, queue="other", project=None,
        max_jobs=2, memory_mb=64, timeout_s=10.0, pilot_idle_min=0.5),
    "local_max_jobs": 3,
    "abort_on_failure": True,
    "deck_timeout_min": 1.0,
    "probe_window": 4,
    "theme": "racing",
    "time_unit": "ps",
    "length_unit": "mm",
    "optimize_column_order": ("vth", "family"),
    "optimize_hidden_columns": ("sigma_late_s",),
    "liberty_workers": 3,
    "liberty_skip_kinds": ("ccsn",),
    "liberty_index_dir": Path("/tmp/longhaul-liberty-index"),
}


def _key(tech, r, field):
    if field in _RESTORER_FIELDS:
        end = end_spec(tech.cfg, tech.catalog, r, "restorer")
        wire = tech.wire(r, end_cell=end.cell)
        return probe_key(tech, r, 3, wire=wire, end=end, coarse_tran_s=_COARSE)
    if field == "shield_tap_um":
        active = replace(r, shielded=True)
        return probe_key(tech, active, 3, coarse_tran_s=_COARSE)
    return probe_key(tech, r, 3, coarse_tran_s=_COARSE)


def _apply(tech, field, value):
    value = value(tech.cfg) if callable(value) else value
    if field == "tran_step_ps":
        # The parser derives both fields from solve.tran_step; a fixed step
        # only applies with tran_step_auto false.
        tech.cfg = replace(tech.cfg, tran_step_ps=value, tran_step_auto=False)
    elif field == "tran_step_auto":
        tech.cfg = replace(tech.cfg, tran_step_auto=value,
                           tran_step_ps=7.0 if value is False else None)
    else:
        tech.cfg = replace(tech.cfg, **{field: value})


def test_every_config_field_is_classified():
    fields = {field.name for field in dataclasses.fields(Config)}
    assert set(COVERAGE) == fields
    assert set(COVERAGE.values()) <= {"deck", "post", "run", "path"}
    deck_post = {name for name, kind in COVERAGE.items() if kind in ("deck", "post")}
    assert set(PERTURBATIONS) | set(EXCUSED) == deck_post
    assert not set(PERTURBATIONS) & set(EXCUSED)
    assert all(reason for reason in EXCUSED.values())
    run = {name for name, kind in COVERAGE.items() if kind == "run"}
    assert set(RUN_PERTURBATIONS) == run


@pytest.mark.parametrize("field,value", sorted(PERTURBATIONS.items()))
def test_a_deck_or_post_field_changes_the_key(pdk, tmp_path, field, value):
    r = route(pdk)
    base_tech = fake_tech(pdk, tmp_path)
    base = _key(base_tech, r, field)
    changed = fake_tech(pdk, tmp_path)
    _apply(changed, field, value)
    assert _key(changed, r, field) != base


def test_per_layer_rules_reach_the_key_through_the_deck_text(pdk, tmp_path):
    r = route(pdk)
    base = fake_tech(pdk, tmp_path)
    assert r.layer == "Metal4"
    base_key = probe_key(base, r, 3, coarse_tran_s=_COARSE)
    changed = fake_tech(pdk, tmp_path)
    changed.cfg = replace(
        changed.cfg,
        tran_step_divisor=LayerSetting(20.0, {"Metal4": 40.0}),
        mesh_rc_fraction=LayerSetting(0.01, {"Metal4": 0.02}))
    changed_key = probe_key(changed, r, 3, coarse_tran_s=_COARSE)
    assert changed_key != base_key
    # Ties: coarse N=2 and N=4 are equidistant from N=3, so the larger N wins.
    n2 = probe_key(changed, r, 3, coarse_tran_s={2: 50e-12, 4: 200e-12})
    n4 = probe_key(changed, r, 3, coarse_tran_s={4: 200e-12})
    assert n2 == n4
    assert probe_key(base, r, 3, coarse_tran_s=_COARSE) == base_key


def test_pilot_idle_min_never_reaches_the_probe_key(pdk, tmp_path):
    from longhaul.config import LsfSettings

    r = route(pdk)
    tech = fake_tech(pdk, tmp_path)
    base = probe_key(tech, r, 3, coarse_tran_s=_COARSE)
    for setting in (0.0, 2.5, 10.0):
        changed = fake_tech(pdk, tmp_path)
        changed.cfg = replace(changed.cfg, execution_lsf=LsfSettings(
            enabled=True, queue="q", project=None, max_jobs=2,
            memory_mb=64, timeout_s=10.0, pilot_idle_min=setting))
        assert probe_key(changed, r, 3, coarse_tran_s=_COARSE) == base


def test_a_route_vdd_boost_changes_the_key(pdk, tmp_path):
    # The Config range is a run default ("run" above), but the route's own
    # boost is part of the simulation: 0% and +6% are different decks.
    from longhaul.cache import probe_key_parts
    from longhaul.model import applied_vdd

    tech = fake_tech(pdk, tmp_path)
    r = route(pdk)
    assert r.vdd_boost_pct == 0.0
    base = probe_key(tech, r, 3)
    boosted = replace(r, vdd_boost_pct=6.0)
    assert probe_key(tech, boosted, 3) != base
    parts = probe_key_parts(tech, boosted, 3)
    assert parts["post"]["vdd_boost_pct"] == 6.0
    assert parts["post"]["applied_vdd"] == applied_vdd(tech.pvt.voltage, 6.0)


def test_a_route_decap_changes_the_key(pdk, tmp_path):
    from longhaul.cache import probe_key_parts

    tech = fake_tech(pdk, tmp_path)
    r = route(pdk)
    assert r.decap_count == 0
    base = probe_key(tech, r, 3)
    with_decap = replace(r, decap_cell="sg13cmos5l_decap_4", decap_count=2)
    assert probe_key(tech, with_decap, 3) != base
    parts = probe_key_parts(tech, with_decap, 3)
    assert parts["post"]["route"]["decap_cell"] == "sg13cmos5l_decap_4"
    assert parts["post"]["route"]["decap_count"] == 2
    assert "sg13cmos5l_decap_4" in parts["post"]["cells"]
    with_decap_r = replace(with_decap, decap_pin_ohms=50.0)
    assert probe_key(tech, with_decap_r, 3) != probe_key(tech, with_decap, 3)
    with_decap_nbr = replace(with_decap, decap_neighbors=True)
    assert probe_key(tech, with_decap_nbr, 3) != probe_key(tech, with_decap, 3)


@pytest.mark.parametrize("field,value", sorted(RUN_PERTURBATIONS.items()))
def test_a_run_field_keeps_the_key(pdk, tmp_path, field, value):
    r = route(pdk)
    base_tech = fake_tech(pdk, tmp_path)
    base = probe_key(base_tech, r, 3)
    changed = fake_tech(pdk, tmp_path)
    changed.cfg = replace(pdk.cfg, **{field: value})
    assert probe_key(changed, r, 3) == base


def test_route_shielded_and_symmetric_sides_reach_the_probe_key(pdk):
    from dataclasses import replace

    from helpers import route as make_route

    r = make_route(pdk)
    base = probe_key(fake_tech(pdk, Path("/tmp/lh-probe-key-test")), r, 3)
    tech = fake_tech(pdk, Path("/tmp/lh-probe-key-test"))
    shielded = replace(r, shielded=True)
    shielded_key = probe_key(tech, shielded, 3)
    assert shielded_key != base
    # All neighbor-switching settings are ignored on a shielded route...
    switched = replace(shielded, sides=SideRoutes(
        period_ns=r.sides.period_ns, mode="same", phase_deg=90.0, stagger=0.3))
    assert probe_key(tech, switched, 3) == shielded_key
    # ...but the period still shifts the cycle windows.
    assert probe_key(tech, replace(shielded, sides=SideRoutes(period_ns=5.0)), 3) != shielded_key
    # Symmetric unshielded settings each move the key; ignored fields do not.
    for mode, phase, stagger in (("same", 0.0, 0.0), ("static0", 0.0, 0.0),
                                 ("opposite", 45.0, 0.0),
                                 ("opposite", 0.0, 0.25)):
        variant = replace(r, sides=SideRoutes(period_ns=r.sides.period_ns, mode=mode,
                                              phase_deg=phase, stagger=stagger))
        key = probe_key(tech, variant, 3)
        if (mode, phase, stagger) == ("opposite", 0.0, 0.0):
            assert key == base
            continue
        assert key != base, (mode, phase, stagger)
    assert probe_key(tech, replace(r, sides=SideRoutes(
        period_ns=r.sides.period_ns, mode="static0", phase_deg=90.0)), 3) == \
        probe_key(tech, replace(r, sides=SideRoutes(
            period_ns=r.sides.period_ns, mode="static0")), 3)

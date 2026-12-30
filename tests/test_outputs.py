"""The output registry: names, derivations and SI formatting."""

import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from longhaul import outputs

SWEEP_NAMES = {
    "delay_rise_s", "delay_fall_s", "delay_base_s", "delay_per_um_s",
    "worst_tran_s", "n_stages", "stage_length_um",
    "cells", "area_um2", "area_per_mm_um2", "route_area_per_mm_um2",
    "energy_rise_j", "energy_fall_j",
    "energy_cycle_j", "power_per_ghz_w", "energy_per_mm_j", "ideal_ratio", "leakage_w",
    "delay_early_s", "delay_late_s", "sigma_early_s", "sigma_late_s", "window_s",
    "space_um", "um_per_bit", "tracks_per_bit", "ir_drop_pct", "ir_drop_rise_pct", "ir_drop_fall_pct", "cell_vdd_min_v",
    "c_raw_total_f", "c_total_f", "c_raw_stage_f", "c_stage_f", "load_stage_f",
    "r_stage_ohm",
}

PANEL_ONLY_NAMES = {
    "critical_edge", "delay_worst_s", "elmore_delay_s", "worst_tran_stage", "worst_tran_edge", "r_ohm_per_um",
    "c_f_per_um", "c_ground_f_per_um", "c_couple_f_per_um", "r_total_ohm",
    "polarity_fix", "polarity_alt_delay_s",
    "min_space_um", "track_pitch_um", "ir_drop_v", "ir_drop_stage", "ir_drop_edge", "vdd_v",
    "c_couple_stage_f", "c_below_stage_f", "c_above_stage_f", "c_sub_stage_f",
    "c_ground_stage_f", "via_r_stage_ohm",
}


def exact(value):
    """pytest.approx with no absolute floor.

    The default abs=1e-12 swamps femtojoule, picofarad and picosecond values, so
    a plain pytest.approx on them passes even when the result is wrong by a
    factor of two.
    """
    return pytest.approx(value, rel=1e-9, abs=0.0)


def sigma_result(result, n_sigma=3.0):
    """The fixture result with per-stage sigma on both edges and a sigma setting."""
    probe = replace(
        result.probe,
        stage_sigma_rise_early_s=(1e-12, 1e-12, 0.0),
        stage_sigma_rise_late_s=(2e-12, 0.0, 0.0),
        stage_sigma_fall_early_s=(3e-12,),
        stage_sigma_fall_late_s=(4e-12, 1e-12))
    return replace(result, probe=probe, sigma_multiplier=n_sigma)



def test_plottable_names_match_the_sweep_design():
    assert set(outputs.plottable_names()) == SWEEP_NAMES
    assert set(outputs.names()) - SWEEP_NAMES == PANEL_ONLY_NAMES


def test_groups():
    assert outputs.groups() == ("timing", "variation", "structure", "energy",
                                "supply", "rc", "wire", "polarity")


def test_probe_energy_labels(result):
    # Every probe is a cycle-window measurement, leakage included.
    assert outputs.label(outputs.by_name("energy_rise_j"), result) == \
        "E(0->1), incl. leakage"
    assert outputs.label(outputs.by_name("energy_fall_j"), result) == \
        "E(1->0), incl. leakage"
    assert outputs.label(outputs.by_name("energy_cycle_j"), result) == \
        "Energy / cycle, incl. leakage"
    # Without a probe the registry labels stand, and other names are untouched.
    no_probe = replace(result, probe=None)
    assert outputs.label(outputs.by_name("energy_rise_j"), no_probe) == "E(0->1)"
    assert outputs.label(outputs.by_name("delay_rise_s"), result) == "Rise delay"


def test_derived_values(result):
    v = outputs.values(result)
    worst = max(result.probe.delay_rise_s, result.probe.delay_fall_s)
    assert v["delay_worst_s"] == exact(worst)
    from longhaul.variation import summarize_probe

    late = summarize_probe(result.probe, result.sigma_multiplier).late_s
    assert v["delay_per_um_s"] == exact(late / result.route.length_um)
    assert v["worst_tran_s"] == exact(1.5e-11)
    assert v["worst_tran_stage"] == 3 and v["worst_tran_edge"] == "rise"
    assert v["area_per_mm_um2"] == exact(
        result.cell_area_um2 / (result.route.length_um / 1000))
    assert v["route_area_per_mm_um2"] is None
    assert v["energy_cycle_j"] == exact(v["energy_rise_j"] + v["energy_fall_j"])
    assert v["power_per_ghz_w"] == exact(v["energy_cycle_j"] * 1e9)
    assert v["energy_per_mm_j"] == exact(
        v["energy_cycle_j"] / (result.route.length_um / 1000))
    assert v["ideal_ratio"] == exact(
        v["energy_cycle_j"] / (result.facts.c_sw_f * result.facts.vdd ** 2))
    assert v["leakage_w"] == exact(
        result.facts.vdd * (result.probe.i_init_rise_a + result.probe.i_init_fall_a) / 2)


def test_route_area_per_mm_uses_um_per_bit_for_shielded_and_unshielded(result):
    from longhaul.model import TrackGeometry

    unshielded = TrackGeometry(
        layer="Metal4", direction="H", pitch_um=0.4, offset_um=0.0,
        width_um=0.2, min_space_um=0.2, tracks=2, space_um=0.6,
        um_per_bit=0.8, shielded=False,
    )
    shielded = TrackGeometry(
        layer="Metal4", direction="H", pitch_um=0.4, offset_um=0.0,
        width_um=0.2, min_space_um=0.2, tracks=2, space_um=0.6,
        um_per_bit=1.6, shielded=True,
    )
    assert outputs.values(replace(result, geometry=unshielded))["route_area_per_mm_um2"] == exact(800.0)
    assert outputs.values(replace(result, geometry=shielded))["route_area_per_mm_um2"] == exact(1600.0)


def test_elmore_matches_the_hand_formula(result):
    f = result.facts
    expected = ((f.drive_ohms + f.via_up_ohm + f.via_down_end_ohm)
                * (f.c_total_f + f.end_input_cap_f) + 0.5 * f.r_total_ohm * f.c_total_f)
    assert outputs.values(result)["elmore_delay_s"] == exact(expected)


def test_wire_values_come_from_the_facts(result):
    v = outputs.values(result)
    assert v["r_ohm_per_um"] == result.facts.r_ohm_per_um
    assert v["c_f_per_um"] == result.facts.c_f_per_um
    assert v["c_ground_f_per_um"] == result.facts.c_ground_f_per_um
    assert v["c_couple_f_per_um"] == result.facts.c_couple_f_per_um
    assert v["r_total_ohm"] == result.facts.r_total_ohm
    assert v["c_total_f"] == exact(result.facts.c_total_f)


def test_geometry_outputs(result):
    from longhaul.model import TrackGeometry

    geometry = TrackGeometry(layer="Metal1", direction="HORIZONTAL", pitch_um=0.42,
                             offset_um=0.0, width_um=0.16, min_space_um=0.18,
                             tracks=1, space_um=0.26)
    v = outputs.values(replace(result, geometry=geometry))
    assert v["space_um"] == geometry.space_um
    assert v["min_space_um"] == geometry.min_space_um
    assert v["track_pitch_um"] == geometry.pitch_um
    assert v["um_per_bit"] is None  # the old geometry carries no pitch
    with_bit = replace(geometry, um_per_bit=0.42, neighbor_width_um=0.16, shielded=False)
    shown = outputs.values(replace(result, geometry=with_bit))
    assert shown["um_per_bit"] == 0.42
    assert shown["tracks_per_bit"] == 1
    assert outputs.format_output(outputs.by_name("um_per_bit"), 0.42) == "0.420 um/bit"
    assert outputs.format_output(outputs.by_name("tracks_per_bit"), 1) == "1"
    shielded_bit = replace(geometry, tracks=2, um_per_bit=1.68, neighbor_width_um=0.16, shielded=True)
    assert outputs.values(replace(result, geometry=shielded_bit))["tracks_per_bit"] == 4
    bare = outputs.values(replace(result, geometry=None))
    assert bare["space_um"] is None and bare["min_space_um"] is None
    assert bare["track_pitch_um"] is None and bare["um_per_bit"] is None
    assert bare["tracks_per_bit"] is None
    assert "um_per_bit" in outputs.plottable_names()
    assert "tracks_per_bit" in outputs.plottable_names()
    assert "space_um" in outputs.plottable_names()
    assert "min_space_um" not in outputs.plottable_names()
    assert "track_pitch_um" not in outputs.plottable_names()
    assert outputs.format_output(outputs.by_name("space_um"), 0.26) == "0.260 um"
    assert outputs.by_name("gap_um") is outputs.by_name("space_um")
    assert outputs.by_name("min_gap_um") is outputs.by_name("min_space_um")
    assert outputs.format_output(outputs.by_name("gap_um"), 0.26) == "0.260 um"


def test_the_summary_metrics_and_the_per_stage_json_survive(result):
    """The schematic replaces the stage chart, so the per-stage numbers must still be
    reachable: the summary reads them from the registry and the JSON keeps them."""
    values = outputs.values(result)
    for name in ("delay_worst_s", "worst_tran_s", "n_stages", "energy_cycle_j",
                 "area_um2", "worst_tran_stage", "worst_tran_edge"):
        assert name in outputs.names() and values[name] is not None
    assert values["worst_tran_stage"] == 3 and values["worst_tran_edge"] == "rise"
    probe = result.to_json()["probe"]
    assert probe["tran_rise_s"] == list(result.probe.tran_rise_s)
    assert probe["tran_fall_s"] == list(result.probe.tran_fall_s)
    assert probe["stage_delay_rise_s"] == list(result.probe.stage_delay_rise_s)
    assert probe["stage_delay_fall_s"] == list(result.probe.stage_delay_fall_s)


def test_polarity_outputs(result):
    # No fix was needed (a buffer, or an even N): null, so a reader can tell it
    # apart from "none", an odd N that no fix could restore.
    assert outputs.values(result)["polarity_fix"] is None
    assert outputs.values(result)["polarity_alt_delay_s"] is None
    unfixed = replace(result, polarity_fix="none")
    assert outputs.values(unfixed)["polarity_fix"] == "none"
    fixed = replace(result, polarity_fix="even", polarity_delay_restorer_s=2.7e-10)
    assert outputs.values(fixed)["polarity_fix"] == "even"
    assert outputs.values(fixed)["polarity_alt_delay_s"] == exact(2.7e-10)


def test_missing_inputs_give_none(result):
    bare = replace(result, probe=None, facts=None)
    assert all(v is None for v in outputs.values(bare).values())


@pytest.mark.parametrize("value,unit,text", [
    (0.0, "s", "0 s"),
    (1e-12, "s", "1.00 ps"),
    (999.6e-12, "s", "1.00 ns"),
    (3.37198e-10, "s", "337 ps"),
    (1234.0, "ohm", "1.23 kohm"),
    (5000.0, "um", "5.00 mm"),
    (0.2, "um", "200 nm"),
    (1.1e-18 * 500, "F/um", "550 aF/um"),
    (-1.5e-12, "s", "-1.50 ps"),
    (2.5e-15, "J", "2.50 fJ"),
    (1e27, "m", "1.00 Rm"),
    (-1e27, "m", "-1.00 Rm"),
    (1e33, "m", "1.00e+03 Qm"),
    (-999.6e-12, "s", "-1.00 ns"),
])
def test_format_si(value, unit, text):
    assert outputs.format_si(value, unit) == text


def test_format_si_none_is_a_dash():
    assert outputs.format_si(None, "s") == outputs.EM_DASH


def test_format_output_display_and_template():
    assert outputs.format_output(outputs.by_name("delay_per_um_s"), 1.2e-12) == "1200 ps/mm"
    assert outputs.format_output(outputs.by_name("ideal_ratio"), 1.337) == "1.34x ideal"
    assert outputs.format_output(outputs.by_name("polarity_fix"), "restorer") == "restorer"
    assert outputs.format_output(outputs.by_name("cells"), 12.0) == "12"
    assert outputs.format_output(outputs.by_name("delay_rise_s"), None) == outputs.EM_DASH


@pytest.mark.parametrize("value,unit,text", [
    (float("nan"), "s", "nan s"),
    (float("inf"), "J", "inf J"),
    (float("-inf"), "W", "-inf W"),
])
def test_format_si_renders_non_finite_values(value, unit, text):
    assert outputs.format_si(value, unit) == text


def test_a_squared_unit_takes_no_prefix():
    # A prefix scales the metre before squaring, so 40.32 um2 is not "40.3 pm2".
    assert outputs.format_si(40.32, "um2") == "40.3 um2"


def test_a_zero_delay_still_reports_per_length(result):
    probe = replace(result.probe, delay_rise_s=0.0, delay_fall_s=0.0)
    values = outputs.values(replace(result, probe=probe))
    assert values["delay_per_um_s"] == 0.0


def test_delay_per_length_uses_late_variation_delay_in_ps_per_mm(result):
    varied = sigma_result(result, n_sigma=3.0)
    v = outputs.values(varied)
    assert v["delay_late_s"] > v["delay_base_s"]
    assert v["delay_per_um_s"] == exact(v["delay_late_s"] / varied.route.length_um)
    output = outputs.by_name("delay_per_um_s")
    assert output.label == "Late variation delay / length"
    assert output.display == ("ps/mm", 1e15)
    assert outputs.format_output(output, v["delay_per_um_s"]).endswith(" ps/mm")


@pytest.mark.parametrize("value, unit, expected", [
    (-1e27, "m", (1e-27, "Rm")), (1e30, "m", (1e-30, "Qm")),
    (7.31e-9, "s", (1e9, "ns")), (999.6e-12, "s", (1e9, "ns")),
    (3e-12, "W/GHz", (1e12, "pW/GHz")), (5.0, "x", (1.0, "x")), (0.0, "J", (1.0, "J")),
])
def test_si_prefix(value, unit, expected):
    assert outputs.si_prefix(value, unit) == expected


def test_variation_outputs_describe_the_late_critical_edge(result):
    import math

    r = sigma_result(result)
    v = outputs.values(r)
    # The fall edge has the larger late bound; every headline number is its own.
    assert v["delay_worst_s"] == exact(0.34e-9)
    assert v["delay_early_s"] == exact(0.34e-9 - 3 * 3e-12)
    assert v["delay_late_s"] == exact(0.34e-9 + 3 * math.sqrt(17) * 1e-12)
    assert v["sigma_early_s"] == exact(3e-12)
    assert v["sigma_late_s"] == exact(math.sqrt(17) * 1e-12)
    assert v["window_s"] == exact(3 * (3 + math.sqrt(17)) * 1e-12)


def test_zero_sigma_leaves_no_window_even_when_the_edges_differ(result):
    import math

    r = sigma_result(result, n_sigma=0.0)
    v = outputs.values(r)
    assert v["window_s"] == 0.0
    assert v["delay_early_s"] == v["delay_late_s"] == v["delay_worst_s"]
    # N scales the bounds, not the measurement: the 1σ spread is still reported.
    assert v["sigma_early_s"] == exact(3e-12)
    assert v["sigma_late_s"] == exact(math.sqrt(17) * 1e-12)


def test_a_probe_without_variation_reports_no_window(result):
    v = outputs.values(replace(result, sigma_multiplier=3.0))
    assert v["window_s"] == 0.0
    assert v["delay_early_s"] == v["delay_late_s"] == v["delay_worst_s"]


def test_the_base_delay_is_the_late_critical_edges_nominal(result):
    # Fall has the smaller nominal delay but the larger late bound.
    probe = replace(
        result.probe, delay_rise_s=1.0e-9, delay_fall_s=0.9e-9,
        stage_sigma_rise_early_s=(1e-12,), stage_sigma_rise_late_s=(1e-12,),
        stage_sigma_fall_early_s=(1e-12,), stage_sigma_fall_late_s=(40e-12,))
    r = replace(result, probe=probe, sigma_multiplier=3.0)
    v = outputs.values(r)
    assert v["critical_edge"] == "fall"
    assert v["delay_worst_s"] == exact(1.0e-9)  # the larger nominal edge
    assert v["delay_base_s"] == exact(0.9e-9)  # the late-critical edge
    assert v["delay_late_s"] == exact(0.9e-9 + 3 * 40e-12)
    assert v["window_s"] == exact(3 * (1e-12 + 40e-12))


def test_the_json_carries_the_critical_edge_and_both_edges(result):
    probe = replace(
        result.probe, delay_rise_s=1.0e-9, delay_fall_s=0.9e-9,
        stage_sigma_rise_early_s=(1e-12,), stage_sigma_rise_late_s=(1e-12,),
        stage_sigma_fall_early_s=(1e-12,), stage_sigma_fall_late_s=(40e-12,))
    doc = replace(result, probe=probe, sigma_multiplier=3.0).to_json()
    assert doc["variation"]["critical_edge"] == "fall"
    assert doc["variation"]["base_s"] == exact(0.9e-9)
    assert set(doc["variation"]["edges"]) == {"rise", "fall"}
    assert doc["variation"]["edges"]["fall"]["late_s"] == exact(0.9e-9 + 3 * 40e-12)
    assert doc["variation"]["stages"]["fall"]["sigma_late_s"] == [40e-12]


def _ir_result(result, vdd=1.2, rise=(0.010, 0.030), fall=(0.020, None)):
    probe = replace(result.probe, stage_ir_out_rise_v=rise,
                    stage_ir_out_fall_v=fall)
    return replace(result, probe=probe,
                   facts=replace(result.facts, vdd=vdd))


def test_ir_outputs_worst_and_where(result):
    r = _ir_result(result)
    assert outputs.by_name("ir_drop_pct").derive(r) == exact(2.5)
    assert outputs.by_name("ir_drop_v").derive(r) == exact(0.030)
    assert outputs.by_name("ir_drop_rise_pct").derive(r) == exact(2.5)
    assert outputs.by_name("ir_drop_fall_pct").derive(r) == pytest.approx(
        100 * 0.020 / 1.2, rel=1e-9)
    assert outputs.by_name("ir_drop_stage").derive(r) == 2
    assert outputs.by_name("ir_drop_edge").derive(r) == "rise"
    assert outputs.format_output(outputs.by_name("ir_drop_pct"), 2.5) == (
        "2.50 % of VDD")
    assert outputs.format_output(outputs.by_name("ir_drop_v"), 0.030) == "30.0 mV"


def test_supply_outputs_report_source_and_worst_cell_pin(result):
    # vdd_v is the applied source behind the series resistance (panel-only:
    # one number per route, not a sweep curve); cell_vdd_min_v is that
    # minus the worst measured self-drop, and it is plottable.
    r = _ir_result(result)  # facts.vdd = 1.2, worst drop 0.030 V (rise, stage 2)
    v = outputs.values(r)
    assert v["vdd_v"] == exact(1.2)
    assert v["cell_vdd_min_v"] == exact(1.2 - 0.030)
    assert "cell_vdd_min_v" in outputs.plottable_names()
    assert "vdd_v" not in outputs.plottable_names()
    # Four significant digits: a millivolt drop on a >= 1 V rail must not
    # round away (and must match the CLI warning's %.4g rendering).
    assert outputs.format_output(outputs.by_name("vdd_v"), 1.1448) == "1.145 V"
    assert outputs.format_output(outputs.by_name("cell_vdd_min_v"), 1.076) == "1.076 V"
    assert outputs.format_output(outputs.by_name("cell_vdd_min_v"), 1.08) == "1.080 V"
    assert outputs.by_name("vdd_v").sig_digits == 4
    assert outputs.by_name("cell_vdd_min_v").sig_digits == 4
    assert outputs.by_name("ir_drop_pct").sig_digits == outputs.SIG_DIGITS


def test_cell_vdd_min_without_supply_resistance_is_the_source(result):
    # No pin resistance: no drop to subtract, so the pin sees the source.
    # The probe still carries per-stage drops here, so use a probe with none.
    probe = replace(result.probe, stage_ir_out_rise_v=(), stage_ir_out_fall_v=())
    r = replace(result, probe=probe,
                route=replace(result.route, supply_pin_ohms=0.0))
    assert outputs.values(r)["cell_vdd_min_v"] == exact(result.facts.vdd)
    no_probe = replace(r, probe=None)
    assert outputs.values(no_probe)["cell_vdd_min_v"] is None
    assert outputs.values(replace(r, facts=None))["cell_vdd_min_v"] is None


def test_boosted_derived_values_use_the_applied_supply(result):
    # facts.vdd is the applied supply: with the same charges and switched
    # capacitance, energy_cycle_j (already VDD*q at the probe) and the
    # vdd-reckoned derivations follow it.
    boosted = replace(result, facts=replace(result.facts, vdd=1.08 * 1.06))
    v = outputs.values(boosted)
    assert v["vdd_v"] == exact(1.08 * 1.06)
    assert v["ideal_ratio"] == exact(
        v["energy_cycle_j"] / (result.facts.c_sw_f * (1.08 * 1.06) ** 2))
    assert v["leakage_w"] == exact(
        (1.08 * 1.06) * (result.probe.i_init_rise_a + result.probe.i_init_fall_a) / 2)
    # A 0.030 V drop is a smaller percentage of the raised supply.
    dropped = replace(boosted, probe=replace(
        result.probe, stage_ir_out_rise_v=(0.030,), stage_ir_out_fall_v=(0.010,)))
    dv = outputs.values(dropped)
    assert dv["ir_drop_pct"] == exact(100 * 0.030 / (1.08 * 1.06))
    assert dv["cell_vdd_min_v"] == exact(1.08 * 1.06 - 0.030)


def test_ir_outputs_absent_without_probe(result):
    r = replace(result, probe=None)
    for name in ("ir_drop_pct", "ir_drop_v", "ir_drop_rise_pct",
                 "ir_drop_fall_pct", "ir_drop_stage", "ir_drop_edge"):
        output = outputs.by_name(name)
        assert output.derive(r) is None
        assert not outputs.shown(output, r)


def test_ir_detail_tooltip_lines(result):
    r = _ir_result(result)
    detail = outputs.by_name("ir_drop_pct").detail
    assert detail is not None
    assert detail(r) == ("stage 1: rise 0.83 %, fall 1.67 %\n"
                         "stage 2: rise 2.50 %, fall \u2014")
    assert outputs.by_name("ir_drop_v").detail is None


def test_sweep_rows_carry_ir_columns(result):
    values = outputs.values(_ir_result(result))
    for name in ("ir_drop_pct", "ir_drop_rise_pct", "ir_drop_fall_pct"):
        assert values[name] is not None
        assert name in outputs.plottable_names()


# --- RC group -----------------------------------------------------------------


def _rc_result():
    from longhaul.model import RouteFacts, RouteInputs
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    route = RouteInputs(
        vth="std", family="buf", drive=4, length_um=4000.0, layer="Metal4",
        below_layer="Metal3", above_layer="TopMetal1", width_factor=1.0,
        spacing_factor=1.0, via_cuts=1, supply_pin_ohms=50.0,
        end_load=True, below_density=0.3, above_density=0.3,
        below_scale=1.1, above_scale=1.1)
    facts = RouteFacts(
        vdd=1.08, r_ohm_per_um=0.7, c_f_per_um=0.548e-15,
        c_ground_f_per_um=0.048e-15, c_couple_f_per_um=0.5e-15,
        r_total_ohm=2800.0, c_total_f=0.548e-15 * 4000.0, c_sw_f=3.0e-12,
        drive_ohms=1000.0, via_up_ohm=60.0, via_down_end_ohm=50.0,
        end_input_cap_f=5.0e-15, cell_name="sg13cmos5l_buf_4",
        cell_width_um=3.84, cell_height_um=3.5, restorer_cell=None,
        below_scale=1.1, above_scale=1.1, c_couple_raw_f_per_um=0.5e-15,
        c_ground_raw_f_per_um=0.044e-15, c_below_raw_f_per_um=0.03e-15,
        c_above_raw_f_per_um=0.01e-15, c_sub_raw_f_per_um=0.004e-15,
        via_down_ohm=60.0, n_stages=4, stage_input_cap_f=5.0e-15,
        end_kind="end_load", temperature_c=125.0)
    probe = ProbeResult(
        key="k", n_stages=4, stage_length_um=1000.0,
        delay_rise_s=1.0e-9, delay_fall_s=1.0e-9,
        tran_rise_s=(1e-10,) * 4, tran_fall_s=(1e-10,) * 4,
        run_dir=Path("/tmp"), seconds=1.0, ngspice_runs=1, cached=False,
        end_kind="end_load", end_cell="sg13cmos5l_buf_4", end_fanout=1)
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=4, probe=probe,
        best_n=4, best_worst_tran_s=1e-10, probe_keys=(), simulated=1, cached=0,
        ngspice_runs=1, seconds=1.0, cell_count=4, cell_area_um2=40.32,
        error=None, facts=facts)


def test_rc_totals_and_per_stage():
    r = _rc_result()
    v = outputs.values(r)
    raw_route = 0.544e-15 * 4000.0
    eff_route = 0.548e-15 * 4000.0
    assert v["c_raw_total_f"] == exact(raw_route)
    assert v["c_total_f"] == exact(eff_route)
    assert v["c_raw_stage_f"] == exact(raw_route / 4)
    assert v["c_stage_f"] == exact(eff_route / 4)
    assert v["load_stage_f"] == exact(eff_route / 4 + 5.0e-15)
    assert v["r_stage_ohm"] == exact(0.7 * 1000.0)
    assert v["via_r_stage_ohm"] == exact(120.0)


def test_rc_components_sum_to_the_stage_total():
    r = _rc_result()
    v = outputs.values(r)
    parts = ("c_couple_stage_f", "c_below_stage_f", "c_above_stage_f",
             "c_sub_stage_f")
    assert sum(v[name] for name in parts) == pytest.approx(
        v["c_stage_f"], rel=1e-9, abs=0.0)
    assert v["c_couple_stage_f"] == exact(0.5e-15 * 1000.0)
    assert v["c_below_stage_f"] == exact(0.03e-15 * 1.1 * 1000.0)
    assert v["c_above_stage_f"] == exact(0.01e-15 * 1.1 * 1000.0)
    assert v["c_sub_stage_f"] == exact(0.004e-15 * 1000.0)
    assert v["c_ground_stage_f"] is None
    assert not outputs.shown(outputs.by_name("c_ground_stage_f"), r)


def test_rc_labels_name_layers_and_densities():
    r = _rc_result()
    assert outputs.label(outputs.by_name("c_below_stage_f"), r) == \
        "  Below: Metal3 at 30%"
    assert outputs.label(outputs.by_name("c_above_stage_f"), r) == \
        "  Above: TopMetal1 at 30%"
    assert outputs.label(outputs.by_name("c_couple_stage_f"), r) == \
        "  Coupling, both sides"
    assert outputs.label(outputs.by_name("c_sub_stage_f"), r) == \
        "  Substrate, between the stripes below"
    assert outputs.by_name("c_below_stage_f").label == "  Under"
    assert outputs.by_name("c_above_stage_f").label == "  Over"


def test_rc_fox_below_folds_substrate_into_under():
    r = _rc_result()
    r = replace(r, route=replace(r.route, below_layer="FOX"),
                facts=replace(r.facts, below_scale=1.0))
    v = outputs.values(r)
    assert v["c_below_stage_f"] == exact((0.03e-15 + 0.004e-15) * 1000.0)
    assert outputs.label(outputs.by_name("c_below_stage_f"), r) == "  Below: FOX"
    assert v["c_sub_stage_f"] is None
    assert not outputs.shown(outputs.by_name("c_sub_stage_f"), r)
    assert sum(v[name] for name in ("c_couple_stage_f", "c_below_stage_f",
                                    "c_above_stage_f")) == pytest.approx(
        v["c_stage_f"], rel=1e-9, abs=0.0)


def test_rc_without_a_split_shows_over_plus_under():
    r = _rc_result()
    facts = replace(r.facts, c_below_raw_f_per_um=None,
                    c_above_raw_f_per_um=None, c_sub_raw_f_per_um=None,
                    below_scale=1.0, above_scale=1.0)
    r = replace(r, facts=facts)
    v = outputs.values(r)
    for name in ("c_below_stage_f", "c_above_stage_f", "c_sub_stage_f"):
        assert v[name] is None
        assert not outputs.shown(outputs.by_name(name), r)
    assert v["c_ground_stage_f"] == exact(0.044e-15 * 1000.0)
    ground = outputs.by_name("c_ground_stage_f")
    assert outputs.shown(ground, r)
    assert outputs.label(ground, r) == "  Above + below"
    assert v["c_couple_stage_f"] + v["c_ground_stage_f"] == pytest.approx(
        v["c_stage_f"], rel=1e-9, abs=0.0)


def test_rc_active_effective_coupling_is_unscaled():
    r = _rc_result()
    r = replace(r, probe=replace(r.probe))
    v = outputs.values(r)
    assert v["c_couple_stage_f"] == exact(0.5e-15 * 1000.0)
    assert v["c_below_stage_f"] == exact(0.03e-15 * 1.1 * 1000.0)
    assert v["c_total_f"] == exact((0.5e-15 + 0.048e-15) * 4000.0)
    detail_fn = outputs.by_name("c_stage_f").detail
    assert detail_fn is not None
    detail = detail_fn(r)
    assert detail is not None
    assert detail.splitlines()[-1] == (
        "below x 1.1, above x 1.1; substrate and coupling as extracted; "
        "the cycle deck simulates the neighbors")
    lumped_fn = outputs.by_name("c_total_f").detail
    assert lumped_fn is not None
    lumped = lumped_fn(_rc_result())
    assert lumped is not None
    assert lumped.splitlines()[-1] == (
        "below x 1.1, above x 1.1; substrate and coupling as extracted; "
        "the cycle deck simulates the neighbors")


def test_rc_via_detail_names_the_open_end():
    r = _rc_result()
    facts = replace(r.facts, end_kind="open", via_down_end_ohm=0.0)
    r = replace(r, facts=facts)
    detail_fn = outputs.by_name("via_r_stage_ohm").detail
    assert detail_fn is not None
    detail = detail_fn(r)
    assert detail is not None
    assert "up 60.0 ohm + down 60.0 ohm" in detail
    assert "last stage: up 60.0 ohm only (open end)" in detail


def test_total_wire_r_is_not_listed_but_stays_in_values():
    r = _rc_result()
    output = outputs.by_name("r_total_ohm")
    assert output.name in outputs.names()
    assert not outputs.shown(output, r)
    assert outputs.values(r)["r_total_ohm"] == exact(r.facts.r_total_ohm)


def test_rc_group_title_is_upper_case():
    assert outputs.group_title("rc") == "RC"
    assert outputs.group_title("timing") == "Timing"
    groups = outputs.groups()
    assert groups.index("rc") == groups.index("wire") - 1


# --- the rows agree with the rendered deck -----------------------------------


def _sum_elements(text: str, pattern: str) -> float:
    rx = re.compile(pattern)
    total = 0.0
    for line in text.splitlines():
        if rx.match(line):
            total += float(line.split()[-1])
    return total


def _deck_result(route, facts):
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    probe = ProbeResult(
        key="k", n_stages=facts.n_stages,
        stage_length_um=route.length_um / facts.n_stages,
        delay_rise_s=1.0e-9, delay_fall_s=1.0e-9,
        tran_rise_s=(1.0e-10,), tran_fall_s=(1.0e-10,),
        run_dir=Path("/tmp"), seconds=1.0, ngspice_runs=1, cached=False,
        end_kind=facts.end_kind, end_cell=None)
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=facts.n_stages,
        probe=probe, best_n=facts.n_stages, best_worst_tran_s=1.0e-10,
        probe_keys=(), simulated=1, cached=0, ngspice_runs=1, seconds=1.0,
        cell_count=facts.n_stages, cell_area_um2=1.0, error=None, facts=facts)


def _variation_pdk():
    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries
    from longhaul.magic_rules import read_magic_rules
    from longhaul.techlef import read_tech_lef

    path = (Path(__file__).parents[1] / "src/longhaul/demo/demo-variation.toml")
    cfg = load_config(path)
    libs, pvt, th = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    stack = read_tech_lef(cfg.lef_files[0])
    assert cfg.magic_tech is not None and cfg.magic_style is not None
    rules = read_magic_rules(cfg.magic_tech, cfg.magic_style)
    return SimpleNamespace(
        cfg=cfg, pvt=pvt, th=th, catalog=catalog, stack=stack, rules=rules,
        model_args=(cfg, pvt, catalog, stack, rules))


def test_cycle_deck_victim_caps_sum_to_the_rc_rows():
    from helpers import fake_cap

    from longhaul.deck import build_deck
    from longhaul.model import default_route, end_spec, route_facts, wire_model
    from longhaul.sides import SideRoutes

    pdk = _variation_pdk()
    cfg, catalog = pdk.cfg, pdk.catalog
    sides = SideRoutes(period_ns=20.0, mode="same")
    r = replace(default_route(cfg, catalog, pdk.stack), length_um=1000.0,
                sides=sides)
    end = end_spec(cfg, catalog, r)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    facts = route_facts(cfg, pdk.pvt, catalog, r, wire, end, 2, 1000.0)
    cells = [catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    deck = build_deck(
        cfg, pdk.pvt, pdk.th, catalog, r, wire, 2, "cycle", end=end,
        netlists={c.name: cfg.netlists[0] for c in cells}, max_tran_ns=0.5, drive_ohms=1000.0)
    values = outputs.values(_deck_result(r, facts))
    ground = _sum_elements(deck.text, r"^Cgvw\d+[ab] ")
    ground_row = (values["c_below_stage_f"] + values["c_above_stage_f"]
                  + values["c_sub_stage_f"]) * 2
    assert ground == pytest.approx(ground_row, rel=1e-9, abs=0.0)
    lateral = _sum_elements(deck.text, r"^Cl(?:lw|rw)\d+[ab] ")
    assert lateral == pytest.approx(values["c_couple_stage_f"] * 2,
                                    rel=1e-9, abs=0.0)


def test_rc_wire_r_detail_gives_the_corner_temperature_only_when_known():
    r = _rc_result()
    describe = outputs.by_name("r_stage_ohm").detail
    assert describe is not None
    known = describe(r)
    assert known is not None and known.endswith(", at 125 C")
    unknown = describe(replace(r, facts=replace(r.facts, temperature_c=None)))
    assert unknown is not None and " at " not in unknown


def test_rc_no_layer_above_keeps_a_reported_over_cap_in_the_total():
    r = _rc_result()
    r = replace(r, route=replace(r.route, above_layer="none"),
                facts=replace(r.facts, above_scale=1.0))
    v = outputs.values(r)
    # The backend reported 0.01 fF/um over: it stays in the totals and its row shows.
    assert v["c_raw_total_f"] == pytest.approx(0.544e-15 * 4000.0)
    assert v["c_above_stage_f"] == pytest.approx(0.01e-15 * 1000.0)
    assert outputs.label(outputs.by_name("c_above_stage_f"), r) == "  Above"
    zero = replace(r, facts=replace(
        r.facts, c_above_raw_f_per_um=0.0, c_ground_raw_f_per_um=0.034e-15))
    assert outputs.values(zero)["c_above_stage_f"] is None
    assert outputs.values(zero)["c_raw_total_f"] == pytest.approx(0.534e-15 * 4000.0)

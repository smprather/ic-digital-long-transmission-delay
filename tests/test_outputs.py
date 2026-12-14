"""The output registry: names, derivations and SI formatting."""

from dataclasses import replace

import pytest

from longhaul import outputs

SWEEP_NAMES = {
    "delay_rise_s", "delay_fall_s", "delay_base_s", "delay_per_um_s",
    "worst_tran_s", "n_stages", "stage_length_um",
    "cells", "area_um2", "area_per_mm_um2", "energy_rise_j", "energy_fall_j",
    "energy_cycle_j", "power_per_ghz_w", "energy_per_mm_j", "ideal_ratio", "leakage_w",
    "delay_early_s", "delay_late_s", "sigma_early_s", "sigma_late_s", "window_s",
    "gap_um", "ir_drop_pct", "ir_drop_rise_pct", "ir_drop_fall_pct",
}

PANEL_ONLY_NAMES = {
    "critical_edge", "delay_worst_s", "elmore_delay_s", "worst_tran_stage", "worst_tran_edge", "r_ohm_per_um",
    "c_f_per_um", "c_ground_f_per_um", "c_couple_f_per_um", "r_total_ohm",
    "c_total_f", "polarity_fix", "polarity_alt_delay_s",
    "min_gap_um", "track_pitch_um", "ir_drop_v", "ir_drop_stage", "ir_drop_edge",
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
                                "supply", "wire", "polarity")


def test_active_energy_labels(result):
    active = replace(result, probe=replace(result.probe, mode="active"))
    assert outputs.label(outputs.by_name("energy_rise_j"), active) == \
        "Victim E(0->1), incl. leakage"
    assert outputs.label(outputs.by_name("energy_fall_j"), active) == \
        "Victim E(1->0), incl. leakage"
    assert outputs.label(outputs.by_name("energy_cycle_j"), active) == \
        "Victim supply energy / cycle, incl. leakage"
    # Lumped results keep the registry labels, and other names are untouched.
    assert outputs.label(outputs.by_name("energy_rise_j"), result) == "E(0->1)"
    assert outputs.label(outputs.by_name("delay_rise_s"), active) == "Rise delay"


def test_derived_values(result):
    v = outputs.values(result)
    worst = max(result.probe.delay_rise_s, result.probe.delay_fall_s)
    assert v["delay_worst_s"] == exact(worst)
    from longhaul.variation import summarize_probe

    base = summarize_probe(result.probe, result.sigma_multiplier).base_s
    assert v["delay_per_um_s"] == exact(base / result.route.length_um)
    assert v["worst_tran_s"] == exact(1.5e-11)
    assert v["worst_tran_stage"] == 3 and v["worst_tran_edge"] == "rise"
    assert v["area_per_mm_um2"] == exact(
        result.cell_area_um2 / (result.route.length_um / 1000))
    assert v["energy_cycle_j"] == exact(v["energy_rise_j"] + v["energy_fall_j"])
    assert v["power_per_ghz_w"] == exact(v["energy_cycle_j"] * 1e9)
    assert v["energy_per_mm_j"] == exact(
        v["energy_cycle_j"] / (result.route.length_um / 1000))
    assert v["ideal_ratio"] == exact(
        v["energy_cycle_j"] / (result.facts.c_sw_f * result.facts.vdd ** 2))
    assert v["leakage_w"] == exact(
        result.facts.vdd * (result.probe.i_init_rise_a + result.probe.i_init_fall_a) / 2)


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
    assert v["c_total_f"] == result.facts.c_total_f


def test_geometry_outputs(result):
    from longhaul.model import TrackGeometry

    geometry = TrackGeometry(layer="Metal1", direction="HORIZONTAL", pitch_um=0.42,
                             offset_um=0.0, width_um=0.16, min_gap_um=0.18,
                             tracks=1, gap_um=0.26)
    v = outputs.values(replace(result, geometry=geometry))
    assert v["gap_um"] == geometry.gap_um
    assert v["min_gap_um"] == geometry.min_gap_um
    assert v["track_pitch_um"] == geometry.pitch_um
    bare = outputs.values(replace(result, geometry=None))
    assert bare["gap_um"] is None and bare["min_gap_um"] is None
    assert bare["track_pitch_um"] is None
    assert "gap_um" in outputs.plottable_names()
    assert "min_gap_um" not in outputs.plottable_names()
    assert "track_pitch_um" not in outputs.plottable_names()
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
])
def test_format_si(value, unit, text):
    assert outputs.format_si(value, unit) == text


def test_format_si_none_is_a_dash():
    assert outputs.format_si(None, "s") == outputs.EM_DASH


def test_format_output_display_and_template():
    assert outputs.format_output(outputs.by_name("delay_per_um_s"), 1.2e-12) == "1.20 ps/um"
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


@pytest.mark.parametrize("value, unit, expected", [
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

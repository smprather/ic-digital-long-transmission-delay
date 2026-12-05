"""The output registry: names, derivations and SI formatting."""

from dataclasses import replace
from pathlib import Path

import pytest

from longhaul import outputs
from longhaul.model import RouteFacts, RouteInputs
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult

SWEEP_NAMES = {
    "delay_rise_s", "delay_fall_s", "delay_worst_s", "delay_per_um_s",
    "velocity_m_per_s", "worst_tran_s", "n_stages", "repeaters", "stage_length_um",
    "cells", "area_um2", "area_per_mm_um2", "energy_rise_j", "energy_fall_j",
    "energy_cycle_j", "power_per_ghz_w", "energy_per_mm_j", "ideal_ratio", "leakage_w",
}

PANEL_ONLY_NAMES = {
    "elmore_delay_s", "worst_tran_stage", "worst_tran_edge", "r_ohm_per_um",
    "c_f_per_um", "c_ground_f_per_um", "c_couple_f_per_um", "r_total_ohm",
    "c_total_f", "polarity_fix", "polarity_alt_delay_s",
}


def exact(value):
    """pytest.approx with no absolute floor.

    The default abs=1e-12 swamps femtojoule, picofarad and picosecond values, so
    a plain pytest.approx on them passes even when the result is wrong by a
    factor of two.
    """
    return pytest.approx(value, rel=1e-9, abs=0.0)


@pytest.fixture
def result():
    probe = ProbeResult(
        key="k", n_stages=3, stage_length_um=1000.0,
        delay_rise_s=3.0e-10, delay_fall_s=3.4e-10,
        tran_rise_s=(1.0e-11, 1.2e-11, 1.5e-11), tran_fall_s=(1.1e-11, 1.3e-11, 1.4e-11),
        run_dir=Path("/tmp"), seconds=1.0, ngspice_runs=2, cached=False,
        end_kind="end_load", end_cell="sg13cmos5l_buf_4", end_fanout=1,
        energy_rise_j=2.0e-14, energy_fall_j=1.8e-14,
        i_init_rise_a=1.0e-6, i_init_fall_a=3.0e-6,
        t_settle_rise_s=4.0e-10, t_settle_fall_s=4.2e-10, tran_step_ps=10e-12)
    route = RouteInputs(
        vth="std", family="buf", drive=4, length_um=3000.0, layer="Metal4",
        ground_plane="Metal3", over_layer="TopMetal1", width_factor=1.0,
        spacing_factor=1.0, cap_multiplier=1.1, via_cuts=1, supply_pin_ohms=50.0,
        end_load=True)
    facts = RouteFacts(
        vdd=1.08, r_ohm_per_um=0.69, c_f_per_um=5.94e-16,
        c_ground_f_per_um=3.0e-16, c_couple_f_per_um=2.94e-16,
        r_total_ohm=2070.0, c_total_f=1.782e-12, c_sw_f=1.9e-12,
        drive_ohms=1093.0, via_up_ohm=60.0, via_down_end_ohm=60.0,
        end_input_cap_f=5.0e-15, cell_name="sg13cmos5l_buf_4",
        cell_width_um=3.84, cell_height_um=3.5, restorer_cell=None)
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=3, probe=probe,
        best_n=3, best_worst_tran_s=1.5e-11, probe_keys=(), simulated=1, cached=0,
        ngspice_runs=2, seconds=1.0, cell_count=3, cell_area_um2=40.32, error=None,
        facts=facts)


def test_plottable_names_match_the_sweep_design():
    assert set(outputs.plottable_names()) == SWEEP_NAMES
    assert set(outputs.names()) - SWEEP_NAMES == PANEL_ONLY_NAMES


def test_groups():
    assert outputs.groups() == ("timing", "repeaters", "energy", "wire", "polarity")


def test_derived_values(result):
    v = outputs.values(result)
    worst = max(result.probe.delay_rise_s, result.probe.delay_fall_s)
    assert v["delay_worst_s"] == exact(worst)
    assert v["delay_per_um_s"] == exact(worst / result.route.length_um)
    assert v["velocity_m_per_s"] == exact(result.route.length_um * 1e-6 / worst)
    assert v["worst_tran_s"] == exact(1.5e-11)
    assert v["worst_tran_stage"] == 3 and v["worst_tran_edge"] == "rise"
    assert v["repeaters"] == result.probe.n_stages - 1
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


def test_polarity_outputs(result):
    assert outputs.values(result)["polarity_fix"] == "none"
    assert outputs.values(result)["polarity_alt_delay_s"] is None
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
    assert outputs.format_output(outputs.by_name("velocity_m_per_s"), 1.5e8) == "150 mm/ns"
    assert outputs.format_output(outputs.by_name("ideal_ratio"), 1.337) == "1.34x ideal"
    assert outputs.format_output(outputs.by_name("polarity_fix"), "restorer") == "restorer"
    assert outputs.format_output(outputs.by_name("cells"), 12.0) == "12"
    assert outputs.format_output(outputs.by_name("delay_rise_s"), None) == outputs.EM_DASH

"""Tech-node calibration: per-layer verdicts, sweeps, CLI and reports.

The fake simulator's deviation from the reference is a known function of the
candidate step (divisor) and wire-mesh RC fraction, so every selected divisor
and fraction is predictable exactly.
"""

import json
import math
import threading
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from longhaul.calibrate import (
    DIVISOR_SWEEP,
    FRACTION_SWEEP,
    REFERENCE_DIVISOR,
    REFERENCE_FRACTION,
    calibrate,
)
from longhaul.errors import Cancelled, PlanError, RouteError, SimulationFailed
from longhaul.ngspice import CancelToken

BASE_RISE = 2.0e-9
BASE_FALL = 1.6e-9
BASE_TRAN = 0.3e-9
BASE_MIN_TRAN = 0.02e-9

# Per layer: deviation at divisor d is a * (REFERENCE_DIVISOR / d) ** 1.5;
# deviation at fraction f is b * (f / REFERENCE_FRACTION - 1).  The reference
# (200, 1e-4) is exactly 0% deviation.
LAYER_COEFFS = {
    "Metal1": (0.001, 0.0005),
    "Metal2": (0.02, 0.01),
    "Metal3": (0.05, 0.002),
}


def _error_pct(layer, divisor, fraction, coeffs=None):
    a, b = (coeffs or LAYER_COEFFS)[layer]
    return (a * ((REFERENCE_DIVISOR / divisor) ** 1.5 - 1.0)
            + b * (fraction / REFERENCE_FRACTION - 1.0))


def _fake_solve(n_by_drive=None, *, cannot_meet=None, n_by_layer_drive=None):
    def fake(tech, route, max_tran_ns, **kwargs):
        key = (route.layer, route.drive)
        if cannot_meet and (route.drive in cannot_meet or key == cannot_meet):
            return SimpleNamespace(
                status="cannot_meet", n_stages=None, n_stages_best=None,
                simulated=0, error=None, probe=None, fast_seed=None)
        if n_by_layer_drive is not None:
            n = n_by_layer_drive.get(key, 3)
        elif n_by_drive is not None:
            n = n_by_drive.get(route.drive, 3)
        else:
            n = 3
        return SimpleNamespace(
            status="met", n_stages=n, simulated=0, error=None,
            probe=None, fast_seed=None)
    return fake


def _fake_coarse(t_worst=BASE_TRAN, *, fail=None):
    def coarse(tech, route, n_stages, max_tran_ns, **kwargs):
        if fail is not None and fail(route, n_stages):
            raise RouteError("coarse simulation infeasible")
        return t_worst
    return coarse


def _fake_simulate(coeffs=None, *, calls=None, infeasible_ref=None,
                   extra_metric_pct=None, seconds=None):
    coeffs = coeffs or LAYER_COEFFS

    def simulate(tech, route, n_stages, **kwargs):
        cfg = tech.cfg
        divisor = cfg.tran_step_divisor.for_layer(route.layer)
        fraction = cfg.mesh_rc_fraction.for_layer(route.layer)
        if calls is not None:
            calls.append({
                "layer": route.layer,
                "drive": route.drive,
                "n_stages": n_stages,
                "divisor": float(divisor),
                "fraction": float(fraction),
                "coarse_tran_s": dict(kwargs.get("coarse_tran_s") or {}),
                "max_tran_ns": kwargs.get("max_tran_ns"),
                "ratio": float(divisor) / REFERENCE_DIVISOR,
                "fraction_ratio": float(fraction) / REFERENCE_FRACTION,
            })
        is_reference = (math.isclose(float(divisor), REFERENCE_DIVISOR)
                        and math.isclose(float(fraction), REFERENCE_FRACTION))
        if is_reference and infeasible_ref is not None \
                and infeasible_ref(route, n_stages):
            return SimpleNamespace(
                infeasible="reference does not settle", delay_rise_s=0.0,
                delay_fall_s=0.0, tran_rise_s=(), tran_fall_s=(),
                seconds=0.01, key="ref", cached=False)
        dev = _error_pct(route.layer, float(divisor), float(fraction), coeffs)
        # Keep min-stage transitions far less accurate: they are reported, never
        # part of the verdict.
        min_scale = 1.0 + max(dev, 0.0) * 50.0
        rise_pct = fall_pct = tran_pct = dev
        if extra_metric_pct is not None:
            extra = extra_metric_pct(route, n_stages, float(divisor), float(fraction))
            if isinstance(extra, dict):
                fall_pct += extra.get("fall", 0.0)
                rise_pct += extra.get("rise", 0.0)
                tran_pct += extra.get("tran", 0.0)
        worst = BASE_TRAN * (1.0 + tran_pct / 100.0)
        return SimpleNamespace(
            infeasible=None,
            delay_rise_s=BASE_RISE * (1.0 + rise_pct / 100.0),
            delay_fall_s=BASE_FALL * (1.0 + fall_pct / 100.0),
            worst_tran_s=worst,
            tran_rise_s=(BASE_MIN_TRAN * min_scale,),
            tran_fall_s=(BASE_MIN_TRAN * min_scale,),
            seconds=(1.0 if seconds is None else seconds(n_stages, float(divisor),
                                                          float(fraction))),
            key="sim", cached=False)

    return simulate


def _tech(pdk, tmp_path):
    from helpers import fake_tech

    return fake_tech(pdk, tmp_path / "cache")


def _run(pdk, tmp_path, *, layers=("Metal1", "Metal2", "Metal3"), **kwargs):
    kwargs.setdefault("solve_fn", _fake_solve())
    kwargs.setdefault("simulate_fn", _fake_simulate())
    kwargs.setdefault("measure_coarse_fn", _fake_coarse())
    return calibrate(_tech(pdk, tmp_path), layers=layers, **kwargs)


def test_calibration_coarse_spectre_job_carries_its_coarse_backend(pdk, tmp_path):
    from helpers import cycle_values
    from helpers import route as make_route

    from longhaul.calibrate import measure_coarse_tran
    from longhaul.spectre import SpectreTransientBackend

    configured = ("+aps=moderate", "-mt")
    coarse = ("-mt", "+aps=liberal")
    tech = _tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, simulator="spectre", osdi=(),
                       simulator_args=configured)
    backend = SpectreTransientBackend("sp-1", simulator_args=configured)
    tech.transient_backend = backend
    jobs = []

    class Capture:
        def run_probe(self, job, work_dir, **kwargs):
            jobs.append(job)
            deck = job.make_deck(job.decks[0], None)
            values = cycle_values(deck, 0.05e-9)
            return SimpleNamespace(edges={deck.edge: SimpleNamespace(
                output=SimpleNamespace(values=values))})

        def close(self):
            pass

    route = make_route(pdk, length_um=1000.0)
    transition = measure_coarse_tran(tech, route, 3, 0.5, executor=Capture())
    assert transition > 0
    assert len(jobs) == 1
    job = jobs[0]
    assert job.simulator_args == coarse
    assert job.backend_identity == SpectreTransientBackend("sp-1", coarse).identity
    assert job.backend_identity != backend.identity


def test_layer_verdicts_sweeps_and_confirmation_escalation(pdk, tmp_path):
    calls = []
    result = _run(pdk, tmp_path, tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(calls=calls))
    by_layer = {layer.layer: layer for layer in result.layers}
    assert set(by_layer) == {"Metal1", "Metal2", "Metal3"}

    # Metal1 passes both sweeps at their coarsest values and confirms there.
    assert by_layer["Metal1"].tran_step_divisor == 5
    assert by_layer["Metal1"].mesh_rc_fraction == 0.1
    assert by_layer["Metal1"].within_tolerance
    assert by_layer["Metal1"].worst_deviation_pct == pytest.approx(0.75148, rel=1e-4)
    assert [a["tran_step_divisor"] for a in by_layer["Metal1"].attempts] == [5]
    assert [a["mesh_rc_fraction"] for a in by_layer["Metal1"].attempts] == [0.1]

    # Metal2's initial combined (20, 0.01) fails; the finer-divisor-only
    # candidate (40, 0.01) also fails, while finer-fraction-only (20, 0.003)
    # passes and is kept.
    assert by_layer["Metal2"].tran_step_divisor == 20
    assert by_layer["Metal2"].mesh_rc_fraction == 0.003
    assert by_layer["Metal2"].within_tolerance
    assert [(a["tran_step_divisor"], a["mesh_rc_fraction"])
            for a in by_layer["Metal2"].attempts] == [
        (20, 0.01), (40, 0.01), (20, 0.003)]
    assert [a["within_tolerance"] for a in by_layer["Metal2"].attempts] == [
        False, False, True]

    # Metal3's initial combined (40, 0.03) fails; both single-knob steps pass.
    # The deterministic deck cost prefers the fraction-only step (finer mesh,
    # coarser step) rather than measured wall or worst deviation.
    assert by_layer["Metal3"].tran_step_divisor == 40
    assert by_layer["Metal3"].mesh_rc_fraction == 0.01
    assert by_layer["Metal3"].within_tolerance
    assert [(a["tran_step_divisor"], a["mesh_rc_fraction"])
            for a in by_layer["Metal3"].attempts] == [
        (40, 0.03), (80, 0.03), (40, 0.01)]
    assert [a["within_tolerance"] for a in by_layer["Metal3"].attempts] == [
        False, True, True]

    assert len(result.cases) == 18  # 3 layers x 3 drives x {N, 2N}
    assert {c.n_stages for c in result.cases} == {3, 6}
    assert result.solves == 9  # one discovery solve per layer/drive
    assert result.verdict.same_values is False
    assert result.verdict.within_tolerance is True
    assert result.verdict.per_layer["Metal1"]["tran_step_divisor"] == 5
    assert result.verdict.per_layer["Metal2"]["tran_step_divisor"] == 20

    # All candidate simulations pass the coarse measurement for their N and the
    # auto rule fields, and reference simulations use (200, 1e-4).
    refs = [c for c in calls if math.isclose(c["divisor"], 200.0)
            and math.isclose(c["fraction"], 1e-4)]
    assert refs and all(set(c["coarse_tran_s"]) == {c["n_stages"]} for c in refs)
    assert all(c["coarse_tran_s"].get(c["n_stages"]) == BASE_TRAN for c in calls)
    assert all(c["max_tran_ns"] == 0.5 for c in calls)
    # One knob at a time: divisor sweep uses the reference fraction, fraction
    # sweep uses the reference divisor.
    div_sweeps = [c for c in calls if c["divisor"] in DIVISOR_SWEEP
                  and math.isclose(c["fraction"], REFERENCE_FRACTION)]
    frac_sweeps = [c for c in calls if math.isclose(c["divisor"], REFERENCE_DIVISOR)
                   and c["fraction"] in FRACTION_SWEEP]
    assert {c["divisor"] for c in div_sweeps} == set(DIVISOR_SWEEP)
    assert {c["fraction"] for c in frac_sweeps} == set(FRACTION_SWEEP)


@pytest.mark.parametrize(("div_wall", "frac_wall"), [
    (5.0, 2.0),
    (2.0, 5.0),
])
def test_escalation_keeps_the_cheaper_passing_single_step(
        pdk, tmp_path, div_wall, frac_wall):
    coeffs = {"Metal1": (0.014, 0.0022)}
    # Initial (20, 0.03) fails (~1.09%); both single-knob steps pass.
    assert math.isclose(_error_pct("Metal1", 40.0, 0.03, coeffs), 0.8003, rel_tol=1e-3)
    assert math.isclose(_error_pct("Metal1", 20.0, 0.01, coeffs), 0.6465, rel_tol=1e-3)

    def seconds(n_stages, divisor, fraction):
        if math.isclose(divisor, 40.0) and math.isclose(fraction, 0.03):
            return div_wall
        if math.isclose(divisor, 20.0) and math.isclose(fraction, 0.01):
            return frac_wall
        return 1.0

    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(coeffs=coeffs, seconds=seconds))
    layer = result.layers[0]
    # The escalation tie-break uses the deterministic deck cost, not the
    # fake reported or measured wall time: the fraction-only step wins at
    # the same cost (finer mesh, coarser step) whichever wall it reports.
    assert (layer.tran_step_divisor, layer.mesh_rc_fraction) == (20.0, 0.01)
    assert layer.within_tolerance
    assert [(a["tran_step_divisor"], a["mesh_rc_fraction"])
            for a in layer.attempts] == [
        (20, 0.03), (40, 0.03), (20, 0.01)]
    assert [a["within_tolerance"] for a in layer.attempts] == [
        False, True, True]
    assert "## Confirmation attempts" in result.markdown()
    assert result.to_json()["layers"][0]["confirmation_attempts"] == \
        result.to_json()["layers"][0]["confirmation_attempts"]
    assert len(result.to_json()["cases"][0]["confirmation_attempts"]) == 3
    for case in result.to_json()["cases"]:
        assert len(case["confirmation_attempts"]) == 3


def test_escalation_verdict_ignores_different_fake_wall_times(pdk, tmp_path):
    coeffs = {"Metal1": (0.014, 0.0022)}
    verdicts = []
    for div_wall, frac_wall in ((500.0, 0.01), (0.01, 500.0)):
        def seconds(n_stages, divisor, fraction, div_wall=div_wall,
                    frac_wall=frac_wall):
            if math.isclose(divisor, 40.0) and math.isclose(fraction, 0.03):
                return div_wall
            if math.isclose(divisor, 20.0) and math.isclose(fraction, 0.01):
                return frac_wall
            return 1.0

        result = _run(pdk, tmp_path / str(div_wall), layers=("Metal1",),
                      tolerance_pct=1.0,
                      simulate_fn=_fake_simulate(coeffs=coeffs, seconds=seconds))
        layer = result.layers[0]
        assert layer.within_tolerance
        verdicts.append((layer.tran_step_divisor, layer.mesh_rc_fraction))
    assert verdicts[0] == verdicts[1] == (20.0, 0.01)


def test_both_single_steps_failing_steps_both_knobs(pdk, tmp_path):
    coeffs = {"Metal1": (0.025, 0.003)}
    # (20, 0.03) fails; (40, 0.03) and (20, 0.01) both fail; (40, 0.01) passes.
    assert _error_pct("Metal1", 20.0, 0.03, coeffs) > 1.0
    assert _error_pct("Metal1", 40.0, 0.03, coeffs) > 1.0
    assert _error_pct("Metal1", 20.0, 0.01, coeffs) > 1.0
    assert _error_pct("Metal1", 40.0, 0.01, coeffs) < 1.0
    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(coeffs=coeffs))
    layer = result.layers[0]
    assert (layer.tran_step_divisor, layer.mesh_rc_fraction) == (40.0, 0.01)
    assert layer.within_tolerance
    assert [(a["tran_step_divisor"], a["mesh_rc_fraction"])
            for a in layer.attempts] == [
        (20, 0.03), (40, 0.03), (20, 0.01), (40, 0.01)]
    assert [a["within_tolerance"] for a in layer.attempts] == [
        False, False, False, True]


def test_per_layer_snippet_defaults_are_most_conservative(pdk, tmp_path):
    result = _run(pdk, tmp_path, tolerance_pct=1.0)
    snippet = result.snippet
    assert "# worst deviation:" in snippet
    assert "[solve.tran_step_divisor]" in snippet
    assert "[path.mesh_rc_fraction]" in snippet
    parsed = tomllib.loads(snippet)
    assert parsed["solve"]["tran_step_divisor"] == {
        "default": 40, "Metal1": 5, "Metal2": 20}
    assert parsed["path"]["mesh_rc_fraction"] == {
        "default": 0.003, "Metal1": 0.1, "Metal3": 0.01}
    assert result.verdict.default_tran_step_divisor == 40
    assert result.verdict.default_mesh_rc_fraction == 0.003
    # Metal3's divisor and Metal2's fraction both equal the defaults.
    assert "Metal3 = 40" not in snippet and "Metal2 = 0.003" not in snippet


def test_same_values_every_layer_use_the_scalar_snippet(pdk, tmp_path):
    coeffs = {layer: (0.001, 0.0005)
              for layer in ("Metal1", "Metal2", "Metal3", "Metal4", "TopMetal1")}
    result = _run(pdk, tmp_path, layers=("Metal1", "Metal2"), tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(coeffs=coeffs))
    assert result.verdict.same_values is True
    assert result.verdict.tran_step_divisor == 5
    assert result.verdict.mesh_rc_fraction == 0.1
    assert result.verdict.within_tolerance
    parsed = tomllib.loads(result.snippet)
    assert parsed["solve"]["tran_step_divisor"] == 5
    assert parsed["path"]["mesh_rc_fraction"] == 0.1
    assert isinstance(parsed["solve"]["tran_step_divisor"], (int, float))
    assert "# worst deviation:" in result.snippet


def test_tolerance_boundary_is_inclusive(pdk, tmp_path):
    coeffs = {"Metal1": (0.999 / (10.0 ** 1.5 - 1.0), 0.0)}  # d=20 -> 0.999%
    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(coeffs=coeffs))
    # d=20 is within the 1% tolerance; d=10 is ~3.16x over.
    assert result.layers[0].tran_step_divisor == 20
    assert result.layers[0].within_tolerance

    tighter = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=0.99,
                   simulate_fn=_fake_simulate(coeffs=coeffs))
    assert tighter.layers[0].tran_step_divisor == 40
    assert tighter.layers[0].within_tolerance


@pytest.mark.parametrize("metric", ["rise", "fall", "tran"])
def test_each_verdict_metric_can_force_a_finer_value(pdk, tmp_path, metric):
    def extra(route, n_stages, divisor, fraction):
        if divisor <= 20.0 and math.isclose(fraction, REFERENCE_FRACTION):
            return {metric: 5.0}
        return {metric: 0.0}

    coeffs = {"Metal1": (0.0, 0.0)}
    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(coeffs=coeffs,
                                             extra_metric_pct=extra))
    assert result.layers[0].tran_step_divisor == 40
    assert result.layers[0].mesh_rc_fraction == 0.1
    assert result.layers[0].within_tolerance


def test_min_stage_transition_is_reported_but_not_in_the_verdict(pdk, tmp_path):
    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=1.0)
    assert result.layers[0].tran_step_divisor == 5
    assert result.layers[0].worst_deviation_pct <= 1.0
    case = result.cases[0]
    assert case.deviations_pct["min_stage_tran"] > 100.0
    assert case.chosen.min_stage_tran_s is not None
    assert case.reference.min_stage_tran_s is not None
    assert "Smallest stage tran" in result.markdown()


def test_unachievable_tolerance_reports_finest_values_and_failure(pdk, tmp_path):
    # No sweep value is within the tiny tolerance: report the finest tested
    # values but do not claim the layer passed.
    coeffs = {"Metal1": (10.0, 10.0)}
    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=0.01,
                  simulate_fn=_fake_simulate(coeffs=coeffs))
    layer = result.layers[0]
    assert layer.tran_step_divisor == 80
    assert layer.mesh_rc_fraction == 0.001
    assert layer.within_tolerance is False
    assert result.verdict.within_tolerance is False
    assert "over tolerance" in result.snippet


def test_skipped_cannot_meet_and_infeasible_cases_are_reported(pdk, tmp_path):
    solve = _fake_solve(cannot_meet={1})
    ref_fail = lambda route, n: route.layer == "Metal2" and route.drive == 4 and n == 6
    coarse_fail = lambda route, n: route.layer == "Metal1" and route.drive == 16 and n == 6
    result = _run(
        pdk, tmp_path, layers=("Metal1", "Metal2"), tolerance_pct=1.0,
        solve_fn=solve,
        simulate_fn=_fake_simulate(infeasible_ref=ref_fail),
        measure_coarse_fn=_fake_coarse(fail=coarse_fail),
    )
    phases = {(s["layer"], s["drive"], s["n_stages"], s["phase"])
              for s in result.skipped}
    assert ("Metal1", 1, None, "solve") in phases
    assert ("Metal2", 1, None, "solve") in phases
    assert ("Metal2", 4, 6, "reference") in phases
    assert ("Metal1", 16, 6, "coarse") in phases
    # Cases that remain are the other drives/counts and all have verdicts.
    assert all(case.layer in ("Metal1", "Metal2") for case in result.cases)
    assert not any(case.drive == 1 for case in result.cases)
    assert not any(case.layer == "Metal2" and case.drive == 4
                   and case.n_stages == 6 for case in result.cases)
    assert "## Skipped" in result.markdown()
    assert "cannot_meet" in result.markdown()


def test_reference_error_is_reported_as_failed_not_skipped(pdk, tmp_path):
    base = _fake_simulate()
    log = tmp_path / "failed" / "cycle.log"
    log.parent.mkdir()
    log.write_text("ngspice failed")

    def simulate(tech, route, n_stages, **kwargs):
        if (math.isclose(float(tech.cfg.tran_step_divisor.for_layer(route.layer)),
                         REFERENCE_DIVISOR)
                and math.isclose(float(tech.cfg.mesh_rc_fraction.for_layer(route.layer)),
                                 REFERENCE_FRACTION)
                and route.drive == 4 and n_stages == 3):
            raise SimulationFailed("timeout", [log])
        return base(tech, route, n_stages, **kwargs)

    result = _run(pdk, tmp_path, layers=("Metal1",), simulate_fn=simulate)
    assert not any(s["phase"] == "reference" for s in result.skipped)
    failed = [(f["layer"], f["drive"], f["n_stages"], f["phase"], f["reason"],
               f["logs"]) for f in result.failed]
    assert failed == [("Metal1", 4, 3, "reference", "timeout", [str(log)])]
    assert len(result.cases) == 5
    md = result.markdown()
    assert "FAILED" in md and str(log) in md
    doc = result.to_json()
    assert doc["failed"][0]["logs"] == [str(log)]
    assert doc["failed"][0]["reason"] == "timeout"


def test_calibrate_runs_every_deck_with_no_timeout(pdk, tmp_path):
    seen = []
    solve = _fake_solve()
    coarse = _fake_coarse()
    simulate = _fake_simulate()

    def record_solve(tech, route, max_tran_ns, **kwargs):
        seen.append(("solve", tech.cfg.deck_timeout_min))
        return solve(tech, route, max_tran_ns, **kwargs)

    def record_coarse(tech, route, n_stages, max_tran_ns, **kwargs):
        seen.append(("coarse", tech.cfg.deck_timeout_min))
        return coarse(tech, route, n_stages, max_tran_ns, **kwargs)

    def record_simulate(tech, route, n_stages, **kwargs):
        seen.append(("simulate", tech.cfg.deck_timeout_min))
        return simulate(tech, route, n_stages, **kwargs)

    tech = _tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, deck_timeout_min=10.0)
    result = calibrate(
        tech, layers=("Metal1",), tolerance_pct=1.0,
        solve_fn=record_solve, simulate_fn=record_simulate,
        measure_coarse_fn=record_coarse)
    assert result.cases
    phases = {phase for phase, _timeout in seen}
    assert phases == {"solve", "coarse", "simulate"}
    assert all(timeout == 0.0 for _phase, timeout in seen)


def test_all_failed_cases_for_a_layer_exit_1_and_report_stderr(
        pdk, tmp_path, monkeypatch, capsys):
    from longhaul.cli import main

    log = tmp_path / "failed" / "cycle.log"
    log.parent.mkdir()
    log.write_text("timeout log")
    base = _fake_simulate()

    def timeout_reference(tech, route, n_stages, **kwargs):
        if (math.isclose(float(tech.cfg.tran_step_divisor.for_layer(route.layer)),
                         REFERENCE_DIVISOR)
                and math.isclose(float(tech.cfg.mesh_rc_fraction.for_layer(route.layer)),
                                 REFERENCE_FRACTION)):
            raise SimulationFailed(
                "ngspice timed out after 10 min (spice.deck_timeout_min; 0 = no limit)",
                [log])
        return base(tech, route, n_stages, **kwargs)

    tech = _tech(pdk, tmp_path)
    monkeypatch.setattr("longhaul.cli._load", lambda *a, **k: tech)
    monkeypatch.setattr("longhaul.calibrate.solve", _fake_solve())
    monkeypatch.setattr("longhaul.calibrate.simulate", timeout_reference)
    monkeypatch.setattr("longhaul.calibrate.measure_coarse_tran", _fake_coarse())
    config = Path(__file__).parents[1] / "src/longhaul/demo/demo.toml"
    code = main(["calibrate", "--config", str(config), "--root", str(tmp_path / "work"),
                 "--layers", "Metal1", "--tolerance", "1.0"])
    assert code == 1
    captured = capsys.readouterr()
    assert "FAILED" in captured.err and str(log) in captured.err
    assert "spice.deck_timeout_min" in captured.err
    assert "FAILED" in captured.out and str(log) in captured.out
    run_dirs = list((tmp_path / "work" / "runs").iterdir())
    assert len(run_dirs) == 1
    md = (run_dirs[0] / "calibration.md").read_text()
    doc = json.loads((run_dirs[0] / "calibration.json").read_text())
    assert "FAILED" in md and str(log) in md
    assert doc["failed"] and all(f["logs"] == [str(log)] for f in doc["failed"])
    assert doc["cases"] == []


def test_failed_solve_propagates_instead_of_skipping(pdk, tmp_path):
    def failed_solve(tech, route, max_tran_ns, **kwargs):
        return SimpleNamespace(status="failed", n_stages=None,
                               error="simulator exploded", simulated=0)

    with pytest.raises(SimulationFailed, match="simulator exploded"):
        _run(pdk, tmp_path, layers=("Metal1",), solve_fn=failed_solve)


def test_case_cap_layers_pinning_and_overrides(pdk, tmp_path):
    calls = []
    result = _run(pdk, tmp_path, layers=("Metal1",), max_cases_per_layer=2,
                  simulate_fn=_fake_simulate(calls=calls))
    assert len(result.cases) == 2
    assert [c.drive for c in result.cases] == [1, 1]
    assert [c.n_stages for c in result.cases] == [3, 6]
    cap_skips = [s for s in result.skipped if s["phase"] == "cap"]
    assert len(cap_skips) == 4
    assert all("max-cases-per-layer=2" in s["reason"] for s in cap_skips)
    assert "max-cases-per-layer=2" in result.markdown()

    # --set drive pins one drive, --set layer selects one layer.
    calls = []
    result = _run(pdk, tmp_path, layers=None, overrides={"layer": "Metal2",
                                                         "drive": 8,
                                                         "length_um": 2500.0},
                  max_cases_per_layer=6,
                  simulate_fn=_fake_simulate(calls=calls))
    assert {c.layer for c in result.cases} == {"Metal2"}
    assert {c.drive for c in result.cases} == {8}
    assert {c.n_stages for c in result.cases} == {3, 6}
    assert all(c.stage_um == pytest.approx(2500.0 / c.n_stages)
               for c in result.cases)


def test_invalid_inputs_raise_before_any_simulations(pdk, tmp_path):
    calls: list = []
    tech = _tech(pdk, tmp_path)
    cases: list[tuple[dict[str, Any], type[BaseException]]] = [
        ({"tolerance_pct": 0}, ValueError),
        ({"tolerance_pct": float("nan")}, ValueError),
        ({"max_tran_ns": 0}, ValueError),
        ({"max_cases_per_layer": 0}, ValueError),
        ({"jobs": 0}, ValueError),
        ({"layers": ["NoSuchLayer"]}, PlanError),
        ({"layers": []}, PlanError),
        ({"overrides": {"bogus": 1}}, RouteError),
        ({"overrides": {"sides": None}}, RouteError),
        ({"overrides": {"drive": 999}}, PlanError),
        ({"layers": ["Metal1"], "overrides": {"layer": "Metal2"}}, PlanError),
    ]
    for kwargs, exc in cases:
        with pytest.raises(exc):
            calibrate(tech, solve_fn=_fake_solve(),
                      simulate_fn=_fake_simulate(calls=calls),
                      measure_coarse_fn=_fake_coarse(), **kwargs)
    assert calls == []


def test_invalid_route_plane_refused_before_any_simulation(pdk, tmp_path):
    from helpers import PlaneChoiceBackend

    tech = _tech(pdk, tmp_path)
    # A backend refusing every plane pair cannot validate the default route.
    backend = PlaneChoiceBackend(below={}, above={}, pairs={layer: set()
                                                           for layer in tech.stack.names()})
    tech.wire_rc_backend = backend
    calls = []
    with pytest.raises(RouteError):
        calibrate(tech, layers=("Metal3",), solve_fn=_fake_solve(),
                  simulate_fn=_fake_simulate(calls=calls),
                  measure_coarse_fn=_fake_coarse())
    assert calls == []


def test_cancel_stops_calibration(pdk, tmp_path):
    token = CancelToken()

    def cancelling_coarse(tech, route, n_stages, max_tran_ns, **kwargs):
        token.cancel()
        return BASE_TRAN

    with pytest.raises(Cancelled):
        _run(pdk, tmp_path, layers=("Metal1",), cancel=token,
             measure_coarse_fn=cancelling_coarse)


def test_progress_lines_use_case_fraction_and_never_say_probe(pdk, tmp_path):
    messages = []
    result = _run(pdk, tmp_path, layers=("Metal1",), progress=messages.append)
    text = "\n".join(messages).lower()
    assert "probe" not in text
    assert any(message.startswith("case 1/6 ") for message in messages)
    assert any("sweep divisor=20" in message for message in messages)
    assert any("confirmation" in message for message in messages)
    assert any("reference" in message for message in messages)
    assert result.simulations > 0 and result.solves == 3
    assert "probe" not in result.markdown().lower()


def test_solve_probe_measurement_is_used_without_a_coarse_backend(pdk, tmp_path):
    from types import SimpleNamespace

    from longhaul.probe import ProbeResult

    probe = ProbeResult(
        key="solve-key", n_stages=3, stage_length_um=1000.0,
        delay_rise_s=BASE_RISE, delay_fall_s=BASE_FALL,
        tran_rise_s=(BASE_TRAN,), tran_fall_s=(BASE_TRAN,),
        run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=1, cached=False)
    result_obj = SimpleNamespace(
        status="met", n_stages=3, simulated=0, error=None, probe=probe,
        fast_seed=None)

    calls = []
    result = calibrate(
        _tech(pdk, tmp_path), layers=("Metal1",),
        overrides={"drive": 4},
        tolerance_pct=1.0, solve_fn=lambda *a, **k: result_obj,
        simulate_fn=_fake_simulate(calls=calls))
    assert len(result.cases) == 2
    assert all(case.t_worst_source == "solve" for case in result.cases)
    assert calls and all(c["coarse_tran_s"] == {c["n_stages"]: BASE_TRAN}
                         for c in calls)
    assert result.layers[0].within_tolerance


def test_json_is_strict_and_carries_per_case_and_layer_records(pdk, tmp_path):
    result = _run(pdk, tmp_path, layers=("Metal1", "Metal2"),
                  tolerance_pct=1.0, report_dir=tmp_path / "report")
    doc = json.loads(json.dumps(result.to_json(), allow_nan=False))
    assert doc["tolerance_pct"] == 1.0
    assert doc["max_tran_ns"] == 0.5
    assert len(doc["cases"]) == 12
    assert len(doc["layers"]) == 2
    case = doc["cases"][0]
    for key in ("layer", "drive", "n_stages", "stage_um", "rc_per_um2",
                "t_worst_s", "t_worst_ns", "tran_step_divisor",
                "mesh_rc_fraction", "wall_s", "deviations_pct",
                "worst_deviation_pct", "within_tolerance",
                "reference", "chosen", "current", "divisor_sweep_pct",
                "fraction_sweep_pct"):
        assert key in case
    assert set(case["deviations_pct"]) >= {
        "worst_tran", "rise_delay", "fall_delay", "min_stage_tran"}
    assert case["chosen"]["worst_tran_s"] is not None
    assert case["reference"]["delay_rise_s"] is not None
    assert doc["verdict"]["per_layer"]["Metal1"]["tran_step_divisor"] == 5
    assert "snippet" in doc and "worst deviation" in doc["snippet"]
    assert doc["report"]["markdown"] == str(tmp_path / "report" / "calibration.md")
    assert (tmp_path / "report" / "calibration.md").read_text() == result.markdown()
    json.loads((tmp_path / "report" / "calibration.json").read_text())
    # Report table headers include the required per-case and per-layer facts.
    md = result.markdown()
    for heading in ("Layer", "Drive", "N", "Stage um", "R*C/um^2",
                    "t_worst ns", "Wall s", "Worst tran %", "Rise delay %",
                    "Fall delay %", "Smallest stage tran"):
        assert heading in md
    assert "Speedup vs reference" in md and "Speedup vs current" in md
    assert all(case["rc_per_um2"] is not None for case in doc["cases"])


def test_speedups_use_reference_and_current_walls(pdk, tmp_path):
    def seconds(n_stages, divisor, fraction):
        if math.isclose(divisor, REFERENCE_DIVISOR) \
                and math.isclose(fraction, REFERENCE_FRACTION):
            return 4.0
        if math.isclose(divisor, 20.0) and math.isclose(fraction, 0.01):
            return 2.0
        return 1.0

    result = _run(pdk, tmp_path, layers=("Metal1",), tolerance_pct=1.0,
                  simulate_fn=_fake_simulate(seconds=seconds))
    layer = result.layers[0]
    # Metal1 chooses (divisor=5, fraction=0.1): its chosen simulation takes
    # 1.0 s (seconds callback), reference 4.0 s, current (20, 0.01) 2.0 s.
    assert layer.speedup_vs_reference == pytest.approx(4.0)
    assert layer.speedup_vs_current == pytest.approx(2.0)
    doc = result.to_json()
    assert all(case["wall_s"] == pytest.approx(1.0) for case in doc["cases"])
    assert all(case["reference_wall_s"] == pytest.approx(4.0)
               for case in doc["cases"])
    assert all(case["current_wall_s"] == pytest.approx(2.0)
               for case in doc["cases"])


def _gated_simulate(expected, coeffs=None):
    base = _fake_simulate(coeffs=coeffs or {layer: (0.0, 0.0) for layer in LAYER_COEFFS})
    state = {"active": 0, "max": 0, "calls": 0}
    lock = threading.Lock()
    overlapped = threading.Event()

    def simulate(tech, route, n_stages, **kwargs):
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["max"] = max(state["max"], state["active"])
            if state["active"] >= expected:
                overlapped.set()
        assert overlapped.wait(5), "the simulations never overlapped"
        try:
            return base(tech, route, n_stages, **kwargs)
        finally:
            with lock:
                state["active"] -= 1

    return simulate, state


def test_case_points_overlap_across_cases_without_exceeding_slots(pdk, tmp_path):
    from dataclasses import replace

    tech = _tech(pdk, tmp_path)
    tech.workers = 14
    tech.cfg = replace(tech.cfg, local_max_jobs=0)
    simulate, state = _gated_simulate(14)
    result = calibrate(
        tech, layers=("Metal1",), tolerance_pct=1.0,
        solve_fn=_fake_solve(n_by_drive={4: 2}),
        simulate_fn=simulate, measure_coarse_fn=_fake_coarse(),
        jobs=None)
    assert result.verdict.within_tolerance
    # 6 cases x 12 case simulations (reference + current + 10 sweeps) = 72
    # tasks; more than one case's 12 points run concurrently, never over 14.
    assert state["calls"] >= 72
    assert 12 < state["max"] <= 14


def test_jobs_caps_simultaneous_case_simulations(pdk, tmp_path):
    tech = _tech(pdk, tmp_path)
    tech.workers = 14
    from dataclasses import replace
    tech.cfg = replace(tech.cfg, local_max_jobs=0)
    simulate, state = _gated_simulate(4)
    result = calibrate(
        tech, layers=("Metal1",), tolerance_pct=1.0,
        solve_fn=_fake_solve(n_by_drive={4: 2}),
        simulate_fn=simulate, measure_coarse_fn=_fake_coarse(),
        jobs=4)
    assert result.verdict.within_tolerance
    assert 1 <= state["max"] <= 4


def test_cli_writes_reports_and_json_only_to_stdout(pdk, tmp_path, monkeypatch,
                                                    capsys):
    from longhaul.cli import main

    tech = _tech(pdk, tmp_path)
    monkeypatch.setattr("longhaul.cli._load", lambda *a, **k: tech)
    monkeypatch.setattr("longhaul.calibrate.solve", _fake_solve())
    monkeypatch.setattr("longhaul.calibrate.simulate", _fake_simulate())
    monkeypatch.setattr("longhaul.calibrate.measure_coarse_tran", _fake_coarse())
    config = Path(__file__).parents[1] / "src/longhaul/demo/demo.toml"
    before = config.read_bytes()
    root = tmp_path / "work"
    code = main(["calibrate", "--config", str(config), "--root", str(root),
                 "--layers", "Metal1", "Metal2", "--tolerance", "1.0", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["tolerance_pct"] == 1.0
    assert "probe" not in captured.out.lower()
    assert "probe" not in captured.err.lower()
    assert "case 1/" in captured.err
    assert doc["report"]["markdown"].endswith("calibration.md")
    run_dirs = list((root / "runs").iterdir())
    assert len(run_dirs) == 1
    assert (run_dirs[0] / "calibration.md").is_file()
    assert (run_dirs[0] / "calibration.json").is_file()
    assert (run_dirs[0] / "logs" / "calibrate.log").is_file()
    assert config.read_bytes() == before

    code = main(["calibrate", "--config", str(config), "--root", str(root),
                 "--layers", "Metal1", "--tolerance", "1.0"])
    assert code == 0
    out = capsys.readouterr().out
    assert "## Per-case results" in out and "## Per-layer verdict" in out
    assert "mesh_rc_fraction" in out and "case 1/" in out
    assert "probe" not in out.lower()


def test_cli_validates_before_loading_and_bad_values_exit_2(pdk, tmp_path,
                                                            monkeypatch, capsys):
    from longhaul.cli import main

    loaded = []
    monkeypatch.setattr("longhaul.cli._load",
                        lambda *a, **k: loaded.append(1) or _tech(pdk, tmp_path))
    assert main(["calibrate", "--config", "cfg.toml", "--tolerance", "0"]) == 2
    assert "--tolerance" in capsys.readouterr().err
    with pytest.raises(SystemExit) as caught:
        main(["calibrate", "--config", "cfg.toml", "--max-cases-per-layer", "nope"])
    assert caught.value.code == 2
    assert main(["calibrate", "--config", "cfg.toml", "--tolerance", "nan"]) == 2
    assert "--tolerance" in capsys.readouterr().err
    assert main(["calibrate", "--config", "cfg.toml", "--jobs", "0"]) == 2
    assert "--jobs" in capsys.readouterr().err
    assert main(["calibrate", "--config", "cfg.toml",
                 "--max-cases-per-layer", "0"]) == 2
    assert "--max-cases-per-layer" in capsys.readouterr().err
    assert main(["calibrate", "--config", "cfg.toml", "--max-tran-ns", "inf"]) == 2
    assert "--max-tran-ns" in capsys.readouterr().err
    assert loaded == []
    assert main(["calibrate", "--config", "cfg.toml", "--set", "bogus=1"]) == 2
    assert "length_um" in capsys.readouterr().err
    assert main(["calibrate", "--config", "cfg.toml",
                 "--layers", "NoSuchLayer"]) == 2
    err = capsys.readouterr().err
    assert "NoSuchLayer" in err and "Metal1" in err


@pytest.mark.parametrize("flag,args,replacement", [
    ("--target-pct", ["--target-pct", "2"], "--tolerance"),
    ("--golden-um", ["--golden-um", "2.5"], "path.mesh_rc_fraction"),
    ("--solve", ["--solve", "solve.toml"], "--set"),
])
def test_removed_calibrate_flags_error_and_name_the_replacement(
        flag, args, replacement, capfd):
    from longhaul.cli import main

    with pytest.raises(SystemExit) as caught:
        main(["calibrate", "--config", "cfg.toml", *args])
    assert caught.value.code == 2
    captured = capfd.readouterr()
    err = captured.err
    assert flag in err
    assert replacement in err
    assert "removed" in err.lower()


def test_calibrate_help_epilog_mentions_contract_and_replacements(capsys):
    from longhaul.cli import main

    with pytest.raises(SystemExit) as caught:
        main(["calibrate", "--help"])
    assert caught.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--tolerance", "--max-cases-per-layer", "--layers", "--set",
                 "--jobs", "--json", "--max-tran-ns"):
        assert flag in out
    for removed in ("--target-pct", "--golden-um", "--solve"):
        assert removed in out
    assert "calibration.md" in out and "calibration.json" in out
    assert "exit" in out.lower() and "log:" in out


def test_calibration_help_topic(capsys):
    from longhaul.cli import main

    assert main(["help", "calibration"]) == 0
    out = capsys.readouterr().out
    assert "tolerance" in out and "per-layer" in out.lower()
    assert "snippet" in out.lower() and "mesh_rc_fraction" in out


def test_removed_old_algorithm_symbols_are_gone():
    import longhaul.calibrate as mod

    for name in ("calibrate_pi", "PiCalibration", "PiStep", "DriveCalibration",
                 "smallest_cell_width_um"):
        assert not hasattr(mod, name)

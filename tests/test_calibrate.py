"""Pi-count calibration: the search, the golden cap, cancel, the CLI.

The fake simulator's delay and transition errors fall as e1/m^2 and t1/m^2
against fixed golden values, so the fewest passing m is known exactly.
"""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from longhaul.calibrate import (
    DriveCalibration,
    PiCalibration,
    PiStep,
    calibrate_pi,
    smallest_cell_width_um,
)
from longhaul.errors import Cancelled, RouteError
from longhaul.model import default_route
from longhaul.ngspice import CancelToken
from longhaul.sides import Aggressor, SideRoutes

GOLDEN_DELAY_RISE = 2e-9
GOLDEN_DELAY_FALL = 1.6e-9
GOLDEN_TRAN = 0.3e-9


def _fake_simulate(errors_by_drive, calls=None, *, delay_rise=GOLDEN_DELAY_RISE,
                   cancel_on_call=None, token=None):
    def fake(tech, route, n_stages, cancel=None, max_tran_ns=None):
        if calls is not None:
            calls.append(SimpleNamespace(
                drive=route.drive, m=tech.cfg.mesh_pieces, n_stages=n_stages,
                length_um=route.length_um, period_ns=route.sides.period_ns))
        if cancel_on_call is not None and calls is not None and token is not None \
                and len(calls) == cancel_on_call:
            token.cancel()
        delay_err, tran_err = errors_by_drive[route.drive]
        m = tech.cfg.mesh_pieces
        return SimpleNamespace(
            infeasible=None,
            delay_rise_s=delay_rise * (1 + delay_err / 100 / m**2),
            delay_fall_s=GOLDEN_DELAY_FALL * (1 + delay_err / 100 / m**2),
            tran_rise_s=(GOLDEN_TRAN * (1 + tran_err / 100 / m**2),),
            tran_fall_s=(GOLDEN_TRAN * (1 + tran_err / 100 / m**2),))

    return fake


def _route(pdk, **changes):
    route = default_route(pdk.cfg, pdk.catalog, pdk.stack)
    return replace(route, length_um=changes.pop("length_um", 1000.0), **changes)


def _calibrate(pdk, fake, route=None, **kwargs):
    kwargs.setdefault("target_pct", 1.0)
    kwargs.setdefault("golden_um", 1.0)
    return calibrate_pi(pdk, route or _route(pdk), 0.5,
                        simulate_fn=fake, **kwargs)


def _drive(result, drive):
    return next(d for d in result.drives if d.drive == drive)


@pytest.mark.parametrize("boost", [-100.0, -150.0, 50.0])
def test_an_invalid_boost_is_refused_before_any_simulation(pdk, boost):
    calls: list = []
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls)
    with pytest.raises(RouteError, match="vdd_boost_pct"):
        _calibrate(pdk, fake, route=_route(pdk, vdd_boost_pct=boost))
    assert calls == []  # no 0 V / negative-supply deck was ever built


def test_one_pi_meeting_the_target_answers_one(pdk):
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)})
    statuses: list[str] = []
    result = _calibrate(pdk, fake, on_status=statuses.append)
    assert result.answer == 1
    assert any("Running fine golden reference" in s for s in statuses)
    assert any("Testing drive 4, π = 1" in s for s in statuses)
    for drive in result.drives:
        assert [s.m for s in drive.steps] == [1]
        assert drive.answer == 1
        assert drive.steps[0].passed


def test_gallop_then_bisect_finds_the_fewest_pi(pdk):
    fake = _fake_simulate({4: (6.0, 0.5), 16: (6.0, 0.5)})
    result = _calibrate(pdk, fake)
    drive = _drive(result, 4)
    assert [s.m for s in drive.steps] == [1, 2, 4, 3]
    assert drive.answer == 3
    assert result.answer == 3
    by_m = {s.m: s for s in drive.steps}
    assert by_m[2].delay_err_pct == pytest.approx(1.5, rel=1e-3)
    assert not by_m[2].passed
    assert by_m[3].delay_err_pct == pytest.approx(0.667, rel=1e-3)
    assert by_m[3].passed


def test_transition_error_also_counts(pdk):
    fake = _fake_simulate({4: (0.1, 17.0), 16: (0.1, 17.0)})
    result = _calibrate(pdk, fake)
    drive = _drive(result, 4)
    assert [s.m for s in drive.steps] == [1, 2, 4, 8, 6, 5]
    assert drive.answer == 5
    assert result.answer == 5


def test_the_strongest_drive_is_also_run(pdk):
    fake = _fake_simulate({4: (0.5, 0.5), 16: (6.0, 6.0)})
    route = _route(pdk)  # buf_4
    assert route.drive == 4
    result = _calibrate(pdk, fake, route)
    assert [d.drive for d in result.drives] == [4, 16]
    assert [_drive(result, 4).answer, _drive(result, 16).answer] == [1, 3]
    assert result.answer == 3
    assert result.config_line() == f"mesh = {1000.0 / 3:.12g}"


def test_golden_count_caps_the_search(pdk):
    calls = []
    fake = _fake_simulate({4: (90.0, 90.0), 16: (90.0, 90.0)}, calls)
    result = _calibrate(pdk, fake, golden_um=500.0)  # golden count 2 at 1000 um
    assert result.golden_count == 2
    assert result.answer == 2
    drive = _drive(result, 4)
    assert [s.m for s in drive.steps] == [1, 2]
    golden_step = drive.steps[-1]
    assert (golden_step.delay_err_pct, golden_step.tran_err_pct) == (0.0, 0.0)
    assert golden_step.passed
    # The golden count was simulated for the golden values, and rerun once
    # at the period its own delay raised (10 x 2.45 ns > 20 ns), never as a
    # search step.
    assert len([c for c in calls if c.drive == 4 and c.m == 2]) == 2


def test_cancel_stops_without_an_answer(pdk):
    calls = []
    token = CancelToken()
    fake = _fake_simulate({4: (6.0, 6.0), 16: (6.0, 6.0)}, calls,
                          cancel_on_call=3, token=token)
    with pytest.raises(Cancelled):
        _calibrate(pdk, fake, cancel=token)


def test_calibration_uses_one_stage_over_the_full_length(pdk):
    calls = []
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls)
    _calibrate(pdk, fake, _route(pdk, length_um=4321.0))
    assert calls
    assert all(c.n_stages == 1 and c.length_um == 4321.0 for c in calls)


def test_period_is_raised_from_the_golden_delay(pdk):
    calls = []
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls,
                          delay_rise=3e-9)
    sides = SideRoutes(period_ns=20.0, left=Aggressor("opposite"))
    _calibrate(pdk, fake, _route(pdk, sides=sides))
    # The golden runs at the route's period, then 10 x its 3 ns slower
    # delay sizes every later run.
    assert calls[0].period_ns == pytest.approx(20.0)
    assert all(c.period_ns == pytest.approx(30.0) for c in calls[1:])


def test_calibration_doubles_an_infeasible_goldens_period(pdk):
    calls = []
    base = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls,
                          delay_rise=1e-9)

    def fake(tech, route, n_stages, cancel=None, max_tran_ns=None):
        if route.sides.period_ns < 40.0:
            calls.append(SimpleNamespace(period_ns=route.sides.period_ns))
            return SimpleNamespace(infeasible="does not settle inside its window",
                                   delay_rise_s=0.0, delay_fall_s=0.0,
                                   tran_rise_s=(), tran_fall_s=())
        return base(tech, route, n_stages, cancel=cancel, max_tran_ns=max_tran_ns)

    _calibrate(pdk, fake, _route(pdk, sides=SideRoutes(period_ns=20.0)))
    periods = [c.period_ns for c in calls]
    assert periods[:2] == [pytest.approx(20.0), pytest.approx(40.0)]
    assert all(period >= 40.0 for period in periods[1:])


def test_calibration_gives_up_after_six_doublings(pdk):
    from longhaul.errors import RouteError

    periods = []

    def fake(tech, route, n_stages, cancel=None, max_tran_ns=None):
        periods.append(route.sides.period_ns)
        return SimpleNamespace(infeasible="does not settle inside its window",
                               delay_rise_s=0.0, delay_fall_s=0.0,
                               tran_rise_s=(), tran_fall_s=())

    with pytest.raises(RouteError, match=r"calibrate: the golden run is infeasible"):
        _calibrate(pdk, fake, _route(pdk, sides=SideRoutes(period_ns=20.0)))
    assert periods == [20.0 * 2**k for k in range(7)]


def test_cli_calibrate_prints_the_record(pdk, tmp_path, monkeypatch, capsys):
    from helpers import fake_tech

    from longhaul.cli import main

    tech = fake_tech(pdk, tmp_path / "cache")
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: tech)
    seen = {}

    def fake_calibrate(tech_, route, max_tran_ns, **kwargs):
        seen.update(kwargs)
        return PiCalibration(
            target_pct=kwargs["target_pct"], golden_um=kwargs["golden_um"],
            golden_count=100,
            drives=(DriveCalibration(
                drive=route.drive, golden_delay_rise_s=2e-9,
                golden_delay_fall_s=1.6e-9, golden_tran_rise_s=(0.3e-9,),
                golden_tran_fall_s=(0.3e-9,),
                steps=(PiStep(1, 6.0, 6.0, False), PiStep(3, 0.5, 0.5, True)),
                answer=3),),
            answer=3, length_um=3000.0)

    monkeypatch.setattr("longhaul.cli.calibrate_pi", fake_calibrate)
    assert main(["calibrate", "--config", "cfg.toml",
                     "--target-pct", "5", "--json"]) == 0
    import json

    record = json.loads(capsys.readouterr().out)
    assert record["answer"] == 3
    assert record["config_line"] == "mesh = 1000"
    assert seen["target_pct"] == 5.0
    assert seen["golden_um"] == pytest.approx(smallest_cell_width_um(tech.catalog))


def test_inf_step_errors_serialize_as_null():
    import json
    import math

    step = PiStep(1, math.inf, math.inf, False)
    record = step.to_json()
    assert record["delay_err_pct"] is None
    assert record["tran_err_pct"] is None
    # Strict JSON (no Infinity/NaN tokens) round-trips.
    assert json.loads(json.dumps(record, allow_nan=False))["delay_err_pct"] is None


def test_cli_calibrate_table_has_a_header_and_aligned_columns(pdk, tmp_path,
                                                            monkeypatch, capsys):
    import re

    from helpers import fake_tech

    from longhaul.cli import main

    tech = fake_tech(pdk, tmp_path / "cache")
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: tech)

    def fake_calibrate(tech_, route, max_tran_ns, **kwargs):
        return PiCalibration(
            target_pct=kwargs["target_pct"], golden_um=kwargs["golden_um"],
            golden_count=100,
            drives=(DriveCalibration(
                drive=route.drive, golden_delay_rise_s=2e-9,
                golden_delay_fall_s=1.6e-9, golden_tran_rise_s=(0.3e-9,),
                golden_tran_fall_s=(0.3e-9,),
                steps=(PiStep(1, 6.0, 17.0, False), PiStep(3, 0.5, 0.25, True)),
                answer=3),),
            answer=3, length_um=3000.0)

    monkeypatch.setattr("longhaul.cli.calibrate_pi", fake_calibrate)
    assert main(["calibrate", "--config", "cfg.toml"]) == 0
    out = capsys.readouterr().out
    smallest = min(tech.catalog.cells.values(), key=lambda c: c.width_um)
    assert "Metal4" in out and "buf" in out and "5000" in out
    assert "max tran" in out
    assert "target" in out and "golden" in out and smallest.name in out
    assert re.search(r"(?m)^\s+3\s+0\.500\s+0\.250\s+yes$", out)
    assert "answer: mesh = 1000" in out


@pytest.mark.slow
def test_real_demo_route_calibration(tech):
    # Period 4 ns: the 1-stage golden over 1000 um delays ~0.8 ns, so the
    # sizing run settles in a 2 ns half-window and the 10x rule then raises
    # the period to ~8 ns for the remaining runs, all far under 20 ns.
    route = _route(tech, length_um=1000.0, sides=SideRoutes(period_ns=4.0))  # Metal4 by config default
    result = calibrate_pi(
        tech, route, 0.5, target_pct=1.0,
        golden_um=smallest_cell_width_um(tech.catalog))
    assert 2 <= result.answer <= 8
    for drive in result.drives:
        step = next(s for s in drive.steps if s.m == drive.answer)
        assert step.delay_err_pct <= 1.0
        assert step.tran_err_pct <= 1.0
        assert step.passed


# --- Issue #71: calibrate validates like solve before simulating -------------


@pytest.mark.parametrize("limit", [0.0, -1.0, float("nan"), float("inf")])
def test_a_bad_transition_limit_is_refused_before_any_simulation(pdk, limit):
    calls: list = []
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls)
    with pytest.raises(ValueError, match="max_tran_ns"):
        calibrate_pi(pdk, _route(pdk), limit, target_pct=1.0, golden_um=1.0,
                     simulate_fn=fake)
    assert calls == []


def test_a_period_too_short_for_the_ramp_is_refused_before_any_simulation(pdk):
    calls: list = []
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls)
    short = _route(pdk, sides=SideRoutes(period_ns=0.01))
    with pytest.raises(RouteError, match="sides.period_ns"):
        _calibrate(pdk, fake, route=short)
    assert calls == []


def test_a_plane_the_backend_cannot_model_is_refused(pdk):
    from helpers import PlaneChoiceBackend

    calls: list = []
    fake = _fake_simulate({4: (0.5, 0.5), 16: (0.5, 0.5)}, calls)
    route = _route(pdk)
    backend = PlaneChoiceBackend(below={route.layer: ("FOX",)},
                                 above={route.layer: ("none",)})
    assert route.below_layer not in ("FOX", "none")
    tech: Any = SimpleNamespace(cfg=pdk.cfg, pvt=pdk.pvt, th=pdk.th, catalog=pdk.catalog,
                                stack=pdk.stack, rules=pdk.rules, wire_rc_backend=backend)
    with pytest.raises(RouteError, match="below"):
        calibrate_pi(tech, route, 0.5, target_pct=1.0, golden_um=1.0, simulate_fn=fake)
    assert calls == []

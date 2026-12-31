from pathlib import Path
from typing import Any

import pytest
from helpers import fake_tech

from longhaul.errors import PlanError
from longhaul.ngspice import CancelToken
from longhaul.optimize import LiveWeights, Schedule, search
from longhaul.optimize_spec import (
    KnobRange,
    Problem,
    WeightChange,
    dump_problem,
    load_problem,
    parse_problem,
)
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult


def _tech(pdk, tmp_path, *, workers=4):
    tech = fake_tech(pdk, tmp_path)
    tech.workers = workers
    return tech


def _problem(**kw):
    base: dict[str, Any] = {
        "name": "live-test",
        "locked": {"length_um": 5000.0, "max_tran_ns": 0.5,
                   "below_layer": "one_below",
                   "above_layer": "one_above", "family": "buf",
                   "end_load": True,
                   "supply_pin_ohms": 50.0, "below_scale": 1.0,
                   "above_scale": 1.0, "via_cuts": 1},
        "free": {"drive": [1, 2], "width_factor": (1.0,),
                 "spacing_factor": (1.0,), "shielded": (False,)},
        "weights": {"delay": 1.0, "window": 0.0, "energy": 0.0, "area": 0.0,
                    "um_per_bit": 0.0, "worst_tran": 0.0},
        "max_tran_ns": 0.5, "jobs": 2, "search": "pattern"}
    base.update(kw)
    return Problem(**base)


def _result(route, limit, *, delay=1e-9, energy=1e-12, feasible=True):
    probe = None
    status = "met"
    if feasible:
        probe = ProbeResult(
            key=f"k-{route.drive}-{route.width_factor}", n_stages=3,
            stage_length_um=route.length_um / 3, delay_rise_s=delay,
            delay_fall_s=delay, tran_rise_s=(1e-11,) * 3,
            tran_fall_s=(1e-11,) * 3, run_dir=Path("/nonexistent"),
            seconds=0.0, ngspice_runs=2, cached=False,
            energy_rise_j=energy, energy_fall_j=energy)
    else:
        status = "cannot_meet"
    return SolveResult(
        route=route, max_tran_s=limit * 1e-9, status=status,
        n_stages=3 if feasible else None, probe=probe, best_n=3,
        best_worst_tran_s=1e-11, probe_keys=(), simulated=1, cached=0,
        ngspice_runs=2, seconds=0.0, cell_count=3 if feasible else None,
        cell_area_um2=100.0, error=None)


def _full(**vals):
    out = {"delay": 0.0, "window": 0.0, "energy": 0.0, "area": 0.0,
           "um_per_bit": 0.0, "worst_tran": 0.0}
    out.update(vals)
    return out


def test_live_weights_debounce_and_replay_plan():
    ctl = LiveWeights({"delay": 1.0, "energy": 0.0})
    other = {"delay": 1.0, "energy": 1.0}
    third = {"delay": 0.5, "energy": 0.5}
    assert ctl.apply(other) is True
    assert ctl.apply(third) is True
    assert ctl.changes == ()
    assert ctl.apply(third) is False
    change = ctl.note_launch()
    assert change == WeightChange(0, _full(delay=0.5, energy=0.5))
    assert ctl.changes == (change,)
    assert ctl.note_launch() is None
    # Applying the weights already recorded back before a launch is not a record.
    initial = {"delay": 1.0, "energy": 0.0}
    ctl2 = LiveWeights(initial)
    ctl2.apply(other)
    ctl2.apply(initial)
    assert ctl2.note_launch() is None
    assert ctl2.changes == ()
    # Applying and cancelling before any launch records nothing.
    ctl3 = LiveWeights(initial)
    ctl3.apply(other)
    assert ctl3.changes == ()
    # A problem's recorded changes replay in launch order.
    plan = [WeightChange(1, _full(energy=1.0)),
            WeightChange(3, _full(delay=0.5, energy=0.5))]
    replay = LiveWeights(initial, scheduled=plan)
    assert replay.note_launch() is None
    assert replay.note_launch() == plan[0]
    assert replay.note_launch() is None
    assert replay.note_launch() == plan[1]
    assert replay.changes == tuple(plan)
    with pytest.raises(PlanError):
        ctl.apply({"delay": 0.0, "energy": 0.0})


def test_weight_changes_round_trip_problem_toml(tmp_path):
    p = _problem(weight_changes=(
        WeightChange(3, {"delay": 0.0, "window": 0.0, "energy": 1.0,
                         "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0}),
        WeightChange(7, {"delay": 0.5, "window": 0.0, "energy": 0.5,
                         "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0}),
    ))
    text = dump_problem(p)
    assert "[[optimize.weight_changes]]" in text
    assert "after_points = 3" in text and "weights = {" in text
    path = tmp_path / "optimize.toml"
    path.write_text(text)
    loaded = load_problem(path)
    assert loaded.weights == p.weights
    assert loaded.weight_changes == p.weight_changes
    assert loaded.final_weights == p.weight_changes[-1].weights
    parsed = parse_problem(__import__("tomllib").loads(text))
    assert parsed.final_weights == p.weight_changes[-1].weights


def test_pattern_moves_to_new_incumbent_after_weight_apply(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=2)
    p = _problem(
        search="pattern",
        free={"drive": [1, 2], "width_factor": (1.0, 1.5),
              "spacing_factor": (1.0,), "shielded": (False,)})

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        if route.drive == 1:
            return _result(route, limit, delay=1e-9, energy=10e-12)  # A
        return _result(route, limit, delay=10e-9, energy=1e-12)     # B

    ctl = LiveWeights(p.weights)
    token = CancelToken()
    waves = []

    def on_wave(rows):
        waves.append(rows)
        if len(waves) == 1:
            # Swap the winner after the seed wave evaluated both A and B.
            ctl.apply({"delay": 0.0, "window": 0.0, "energy": 1.0,
                       "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0})

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake, live_weights=ctl,
                       cancel=token, on_wave=on_wave)
    assert found.best is not None and found.best.route.drive == 2
    assert found.weights == {"delay": 0.0, "window": 0.0, "energy": 1.0,
                             "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0}
    assert len(found.weight_changes) == 1
    assert found.weight_changes[0].after_points >= 1
    assert found.refs.get("delay") and found.refs.get("energy")


def test_async_batch_moves_to_new_incumbent_after_weight_apply(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=2)
    p = _problem(
        search="batch",
        free={"drive": [1, 2, 4], "width_factor": KnobRange(1.0, 2.0, 0.5),
              "spacing_factor": (1.0,), "shielded": (False,)},
        jobs=2)

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        if route.drive == 1:
            return _result(route, limit, delay=1e-9, energy=10e-12)
        if route.drive == 2:
            return _result(route, limit, delay=10e-9, energy=1e-12)
        return _result(route, limit, delay=2e-9, energy=2e-12)

    ctl = LiveWeights(p.weights)
    applied = [False]

    def on_row(row):
        if not applied[0] and row.route.drive == 2:
            applied[0] = True
            ctl.apply({"delay": 0.0, "window": 0.0, "energy": 1.0,
                       "area": 0.0, "um_per_bit": 0.0})

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake, live_weights=ctl,
                       on_row=on_row)
    assert found.best is not None and found.best.route.drive == 2
    assert found.weights is not None
    assert found.weights["energy"] == 1.0 and found.weights["delay"] == 0.0
    assert len(found.weight_changes) == 1


def test_apply_does_not_cancel_in_flight_points(pdk, tmp_path):
    import threading

    from longhaul.compute import LOCAL, ComputeBudget

    tech = _tech(pdk, tmp_path, workers=2)
    budget = ComputeBudget(local=2)
    tech.client = lambda: budget.client("study", interactive=False)
    p = _problem(
        search="batch",
        free={"drive": [1, 2, 4], "width_factor": KnobRange(1.0, 2.0, 0.5),
              "spacing_factor": (1.0,), "shielded": (False,)},
        jobs=2)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        calls.append(route.drive)
        client = tech_.client()
        with client.slot(LOCAL, cancel):
            if len(calls) == 1:
                started.set()
                assert release.wait(5)
            return _result(route, limit)

    ctl = LiveWeights(p.weights)
    outcome = {}

    def run():
        with Schedule(tech, jobs=2) as schedule:
            outcome["found"] = search(schedule, p, solve_fn=fake,
                                      live_weights=ctl)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(5)
        ctl.apply({"delay": 0.0, "window": 0.0, "energy": 1.0,
                   "area": 0.0, "um_per_bit": 0.0})
        assert worker.is_alive()  # the in-flight point was not cancelled
        assert len(calls) >= 1
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    assert outcome["found"].best is not None
    assert len(outcome["found"].rows) == len({
        r.identity for r in outcome["found"].rows})


def test_search_replays_problem_weight_changes(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=2)
    new_weights = {"delay": 0.0, "window": 0.0, "energy": 1.0,
                   "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0}
    planar = WeightChange(1, new_weights)
    p = _problem(search="pattern", weight_changes=(planar,))

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        if route.drive == 1:
            return _result(route, limit, delay=1e-9, energy=10e-12)
        return _result(route, limit, delay=10e-9, energy=1e-12)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.best is not None and found.best.route.drive == 2
    assert found.weight_changes == (planar,)
    assert found.weights == new_weights


def test_cli_records_weight_changes_in_toml_best_and_report(
        pdk, tmp_path, monkeypatch, capsys):
    from conftest import CONFIG

    from longhaul import cli
    from longhaul.optimize import CandidateRow, OptimizeResult

    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr(cli, "load_tech", lambda *a, **k: tech)
    problem_text = """
[optimize]
name = "live"

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
below_layer = "one_below"
above_layer = "one_above"
family = "buf"
end_load = true
supply_pin_ohms = 50.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1

[free]
layer = "all"
drive = [1, 2]
width_factor = { min = 1.0, max = 2.0, step = 0.5 }
"""
    opt = tmp_path / "opt.toml"
    opt.write_text(problem_text)
    from helpers import route as make_route
    new_weights = {"delay": 0.0, "window": 0.0, "energy": 1.0,
                   "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0}
    change = WeightChange(3, new_weights)
    row = CandidateRow(route=make_route(pdk, drive=2), status="met",
                       max_tran_ns=0.5, n_stages=3, delay_late_s=2e-9,
                       window_s=0.0, delay_worst_s=2e-9, worst_tran_s=1e-10,
                       energy_cycle_j=1e-12, area_um2=100.0)

    def fake(schedule, problem, **kwargs):
        kwargs["on_row"](row)
        return OptimizeResult(rows=[row], best=row,
                              refs={"delay": 2e-9, "energy": 1e-12},
                              waves=1, simulated=1, cached=0,
                              stopped="exhausted", weights=new_weights,
                              weight_changes=(change,))

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert cli.main(["optimize", "--config", str(CONFIG),
                     "--opt", str(opt), "--out", str(out_dir)]) == 0
    out = capsys.readouterr().out
    assert "weights changed at point 3" in out
    assert "delay=0" in out and "energy=1" in out
    toml_text = (out_dir / "optimize.toml").read_text()
    assert "[[optimize.weight_changes]]" in toml_text
    assert "after_points = 3" in toml_text
    best = __import__("json").loads((out_dir / "best.json").read_text())
    assert best["weights"] == new_weights
    assert best["weight_changes"] == [{"after_points": 3,
                                       "weights": new_weights}]
    # Loading the recorded problem and replaying its changes yields final weights.
    loaded = load_problem(out_dir / "optimize.toml")
    assert loaded.weights == {"delay": 1.0, "window": 0.0, "energy": 0.0,
                              "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0}
    assert loaded.final_weights == new_weights


def test_metric_surrogates_need_no_refit_for_weight_or_incumbent_change(
        pdk, tmp_path):
    from dataclasses import replace

    from longhaul.batch_search import Encoding, MetricSurrogates
    from longhaul.optimize import CandidateRow

    tech = _tech(pdk, tmp_path, workers=2)
    p = _problem(free={"drive": [1, 2], "width_factor": (1.0, 2.0),
                       "spacing_factor": (1.0,), "shielded": (False,)})
    encoding = Encoding(p, tech)
    rows = []
    for index, width in enumerate((1.0, 2.0)):
        candidate = encoding.candidate({"drive": 1, "width_factor": width,
                                        "spacing_factor": 1.0,
                                        "shielded": False})
        rows.append(CandidateRow(
            route=candidate.route, status="met",
            max_tran_ns=candidate.max_tran_ns,
            delay_late_s=1e-9 * (1 + index),
            energy_cycle_j=1e-12 * (2 - index), n_stages=3))
    refs = {"delay": 1e-9, "energy": 1e-12}
    surrogate = MetricSurrogates(encoding)
    assert surrogate.fit(p, rows, refs, rows[0], pending=[]) is True
    assert surrogate.fit_count == 1
    reweighted = replace(p, weights={"delay": 0.0, "window": 0.0,
                                     "energy": 1.0, "area": 0.0,
                                     "um_per_bit": 0.0})
    # Weight change moves the incumbent, but rows and pending are unchanged:
    # the posteriors are reused without a refit.
    assert surrogate.fit(reweighted, rows, refs, rows[1], pending=[]) is False
    assert surrogate.fit_count == 1

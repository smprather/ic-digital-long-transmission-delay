import math
import tomllib
from dataclasses import replace

import numpy as np
import pytest
from helpers import fake_tech
from helpers import route as make_route

from longhaul.batch_search import Encoding, MetricSurrogates
from longhaul.cost_expr import compile_expression, expression_from_weights
from longhaul.errors import PlanError
from longhaul.gui.state import (
    optimize_result_from_json,
    optimize_result_to_json,
    weight_change_from_json,
    weight_change_to_json,
)
from longhaul.optimize import (
    CandidateRow,
    LiveWeights,
    OptimizeResult,
    active_metrics,
    objective,
    references,
    scored_view,
)
from longhaul.optimize_io import best_document
from longhaul.optimize_spec import (
    METRICS,
    Problem,
    WeightChange,
    dump_problem,
    load_problem,
    parse_problem,
)


def _zero_weights(**vals):
    out = {m: 0.0 for m in METRICS}
    out.update(vals)
    return out


def _problem(**kw):
    base = {
        "name": "expr-test",
        "locked": {
            "length_um": 5000.0,
            "max_tran_ns": 0.5,
            "below_layer": "one_below",
            "above_layer": "one_above",
            "family": "buf",
            "supply_pin_ohms": 50.0,
            "below_scale": 1.0,
            "above_scale": 1.0,
            "via_cuts": 1,
        },
        "free": {
            "drive": [1, 2],
            "width_factor": (1.0, 2.0),
            "spacing_factor": (1.0,),
            "shielded": (False,),
        },
        "weights": _zero_weights(),
        "max_tran_ns": 0.5,
        "jobs": 2,
        "search": "batch",
        "expression": "delay / delay_ref + 0.5 * max(0, ir_drop - 3.0)**2",
    }
    base.update(kw)
    return Problem(**base)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "42",
        "delay_ref",
        "delay + unknown_var",
        "delay if ir_drop > 3 else energy",
        "x = delay",
        "__import__('os')",
        "delay.real",
        "sin(delay)",
        "log(delay, 2)",
        "clamp(delay, 1)",
        "max(delay)",
        "min(delay, energy, key=abs)",
        "delay + 'a'",
        "delay + True",
        "delay // 2",
        "delay % 2",
        "1 + * 2",
    ],
)
def test_compile_expression_rejects_unsafe_and_invalid_inputs(bad):
    with pytest.raises(PlanError):
        compile_expression(bad)


def test_compile_expression_scalar_and_array_match():
    expr = compile_expression(
        "delay / delay_ref + log(energy) + log10(area) + sqrt(abs(window)) "
        "+ clamp(ir_drop, 0, 10) + min(um_per_bit, 1.0) + max(0, tracks_per_bit - 2) "
        "+ exp(0.01 * worst_tran)"
    )
    assert expr.metrics == METRICS
    assert expr.ref_metrics == ("delay",)
    scalar_env = {
        "delay": 200.0,
        "delay_ref": 100.0,
        "energy": 2.5,
        "area": 100.0,
        "window": -9.0,
        "ir_drop": 12.0,
        "um_per_bit": 0.4,
        "tracks_per_bit": 4.0,
        "worst_tran": 50.0,
    }
    scalar = expr.eval_scalar(scalar_env)
    assert scalar is not None
    expected = (
        2.0
        + math.log(2.5)
        + math.log10(100.0)
        + 3.0
        + 10.0
        + 0.4
        + 2.0
        + math.exp(0.5)
    )
    assert scalar == pytest.approx(expected)

    arr_env = {
        k: (v if k.endswith("_ref") else np.array([[v, v], [v, v]]))
        for k, v in scalar_env.items()
    }
    arr = expr.eval_array(arr_env, (2, 2))
    assert arr.shape == (2, 2)
    assert np.allclose(arr, expected)


def test_numerical_errors_return_none_scalar_and_inf_array():
    expr = compile_expression("log(ir_drop - 3.0) + 1.0 / (tracks_per_bit - 2)")
    assert expr.eval_scalar({"ir_drop": 3.0, "tracks_per_bit": 3.0}) is None
    assert expr.eval_scalar({"ir_drop": 5.0, "tracks_per_bit": 2.0}) is None
    assert expr.eval_scalar({"ir_drop": 5.0, "tracks_per_bit": 3.0}) == pytest.approx(
        math.log(2.0) + 1.0
    )

    arr = expr.eval_array(
        {
            "ir_drop": np.array([[3.0, 5.0, 5.0]]),
            "tracks_per_bit": np.array([[3.0, 2.0, 3.0]]),
        },
        (1, 3),
    )
    assert math.isinf(arr[0, 0]) and arr[0, 0] > 0
    assert math.isinf(arr[0, 1]) and arr[0, 1] > 0
    assert arr[0, 2] == pytest.approx(math.log(2.0) + 1.0)


def test_expression_from_weights_uses_ref_ratios():
    text = expression_from_weights(_zero_weights(delay=1.0, ir_drop=0.5))
    assert text == "delay / delay_ref + 0.5 * (ir_drop / ir_drop_ref)"
    assert expression_from_weights(_zero_weights()) == "delay / delay_ref"


def test_expression_only_requires_referenced_ref_and_drives_pareto(pdk):
    r = make_route(pdk, drive=1, width_factor=1.0, spacing_factor=1.0, shielded=False)
    p = _problem()
    ref_row = CandidateRow(
        route=r,
        status="met",
        max_tran_ns=0.5,
        delay_late_s=1e-9,
        energy_cycle_j=2e-12,
        area_um2=50.0,
        ir_drop_pct=0.0,  # zero reference -> no ir_drop_ref stored
    )
    refs = references(p, ref_row)
    assert refs == {"delay": 1e-9}  # ir_drop_ref is absent, but equation does not use it

    fast_hot = replace(ref_row, delay_late_s=0.8e-9, ir_drop_pct=5.0)
    slow_cool = replace(ref_row, delay_late_s=1.2e-9, ir_drop_pct=2.5)
    missing_ir = replace(ref_row, delay_late_s=0.5e-9, ir_drop_pct=None)

    assert objective(p, fast_hot, refs) == pytest.approx(0.8 + 0.5 * (2.0 ** 2))
    assert objective(p, slow_cool, refs) == pytest.approx(1.2)
    assert objective(p, missing_ir, refs) is None
    assert active_metrics(p.weights, p.expression) == ("delay", "ir_drop")

    views = scored_view(p, [fast_hot, slow_cool, missing_ir], refs)
    assert [v.pareto for v in views] == [True, True, False]

    # When delay_ref IS required and missing, scoring returns None.
    assert objective(p, fast_hot, {}) is None


def test_expression_toml_round_trip_and_mixed_history(tmp_path):
    p = _problem(
        weight_changes=(
            WeightChange(2, _zero_weights(delay=0.5, energy=0.5)),
            WeightChange(5, _zero_weights(), expression="delay / delay_ref + 2 * area"),
        )
    )
    text = dump_problem(p)
    assert 'expression = "delay / delay_ref + 0.5 * max(0, ir_drop - 3.0)**2"' in text
    assert "[[optimize.weight_changes]]" in text

    path = tmp_path / "expr.optimize.toml"
    path.write_text(text)
    loaded = load_problem(path)
    assert loaded.expression == p.expression
    assert loaded.weight_changes == p.weight_changes
    assert loaded.final_expression == "delay / delay_ref + 2 * area"

    # Mutually exclusive validation in [objective] and [[optimize.weight_changes]].
    bad_obj = text.replace(
        'expression = "delay / delay_ref + 0.5 * max(0, ir_drop - 3.0)**2"',
        'expression = "delay"\ndelay = 1.0',
    )
    with pytest.raises(PlanError, match="either weights or expression"):
        parse_problem(tomllib.loads(bad_obj))

    bad_change = text.replace(
        'expression = "delay / delay_ref + 2 * area"',
        'expression = "delay"\nweights = { delay = 1.0 }',
    )
    with pytest.raises(PlanError, match="exactly one of weights or expression"):
        parse_problem(tomllib.loads(bad_change))


def test_live_weights_switches_between_weights_and_expression():
    ctl = LiveWeights(_zero_weights(delay=1.0))
    assert ctl.expression() is None
    assert ctl.apply_expression("delay / delay_ref + 0.5 * ir_drop") is True
    assert ctl.apply_expression("delay / delay_ref + 0.5 * ir_drop") is False
    c1 = ctl.note_launch()
    assert c1 == WeightChange(
        0, _zero_weights(), expression="delay / delay_ref + 0.5 * ir_drop"
    )
    assert ctl.recorded_expression == "delay / delay_ref + 0.5 * ir_drop"

    assert ctl.apply(_zero_weights(energy=1.0)) is True
    c2 = ctl.note_launch()
    assert c2 == WeightChange(1, _zero_weights(energy=1.0))
    assert ctl.recorded_expression is None


def test_surrogate_scores_expression_without_refit(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = _problem()
    enc = Encoding(p, tech)
    c1 = enc.candidate(
        {"drive": 1, "width_factor": 1.0, "spacing_factor": 1.0, "shielded": False}
    )
    c2 = enc.candidate(
        {"drive": 2, "width_factor": 2.0, "spacing_factor": 1.0, "shielded": False}
    )
    rows = [
        CandidateRow(
            route=c1.route,
            status="met",
            max_tran_ns=0.5,
            delay_late_s=1e-9,
            energy_cycle_j=2e-12,
            area_um2=50.0,
            ir_drop_pct=2.0,
        ),
        CandidateRow(
            route=c2.route,
            status="met",
            max_tran_ns=0.5,
            delay_late_s=0.8e-9,
            energy_cycle_j=3e-12,
            area_um2=80.0,
            ir_drop_pct=6.0,
        ),
    ]
    refs = {"delay": 1e-9}  # no ir_drop_ref needed!
    surrogate = MetricSurrogates(enc)
    surrogate.fit(p, rows, refs, c1, [])
    before_fits = surrogate.fit_count

    picked = surrogate.thompson_candidates(
        p, [c1, c2], refs, 1, np.random.default_rng(7)
    )
    assert len(picked) == 1
    assert surrogate.fit_count == before_fits

    samples = {
        "delay": np.array([[1e-9, 0.8e-9]]),
        "ir_drop": np.array([[2.0, 5.0]]),
    }
    scores = surrogate.score_samples(p, samples, refs)
    assert scores[0, 0] == pytest.approx(1.0)
    assert scores[0, 1] == pytest.approx(0.8 + 0.5 * 4.0)


def test_state_and_best_json_round_trip_expression(pdk):
    r = make_route(pdk)
    row = CandidateRow(route=r, status="met", max_tran_ns=0.5, delay_late_s=1e-9)
    change = WeightChange(3, _zero_weights(), expression="delay + 2 * ir_drop")
    assert weight_change_from_json(weight_change_to_json(change)) == change

    res = OptimizeResult(
        rows=[row],
        best=row,
        refs={"delay": 1e-9},
        waves=1,
        simulated=1,
        cached=0,
        stopped="exhausted",
        weights=_zero_weights(),
        weight_changes=(change,),
        expression="delay + 2 * ir_drop",
    )
    restored = optimize_result_from_json(optimize_result_to_json(res, [row]), [row])
    assert restored.expression == "delay + 2 * ir_drop"
    assert restored.weight_changes == (change,)

    p = _problem(weight_changes=(change,))
    doc = best_document(row, p)
    assert doc["expression"] == "delay + 2 * ir_drop"
    assert doc["weight_changes"] == [
        {"after_points": 3, "expression": "delay + 2 * ir_drop"}
    ]

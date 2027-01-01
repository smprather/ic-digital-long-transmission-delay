from dataclasses import replace
from typing import Any

import pytest
from helpers import synthetic_route

from longhaul.optimize import (
    CandidateIdentity,
    CandidateRow,
    best_of,
    best_row,
    display,
    display_text,
    eligible,
    in_domain,
    limits_vary,
    objective,
    pareto,
    references,
    score_text,
    scored_view,
)
from longhaul.optimize_spec import Problem


def problem(**kw):
    base: dict[str, Any] = {"name": "t", "locked": {}, "free": {},
                            "weights": {"delay": 1.0, "energy": 0.0, "area": 0.0},
                            "max_tran_ns": 0.5}
    base.update(kw)
    return Problem(**base)


def row(route, delay=1e-9, energy=1e-12, area=50.0, status="met"):
    return CandidateRow(route=route, status=status, delay_worst_s=delay, delay_late_s=delay,
                        window_s=0.0,
                        energy_cycle_j=energy, area_um2=area)


def refs_of(p, r):
    return references(p, r)


def test_the_objective_blends_exact_metrics_against_the_reference():
    r = synthetic_route()
    p = problem(weights={"delay": 0.5, "energy": 0.25, "area": 0.25})
    reference = row(r, delay=1e-9, energy=2e-12, area=50.0)
    candidate = row(r, delay=2e-9, energy=4e-12, area=100.0)
    assert objective(p, candidate, refs_of(p, reference)) == pytest.approx(2.0)


def test_the_objective_normalizes_a_metric_before_applying_its_weight():
    p = problem(weights={"area": 1e308})
    reference = row(synthetic_route(), area=100.0)
    assert objective(p, reference, references(p, reference)) == 1e308
    candidate = replace(reference, area_um2=200.0)
    assert objective(p, candidate, references(p, reference)) is None


def test_a_zero_reference_metric_is_dropped_from_the_blend():
    r = synthetic_route()
    p = problem(weights={"delay": 1.0, "energy": 1.0})
    reference = row(r, delay=1e-9, energy=0.0)
    refs = refs_of(p, reference)
    assert refs == {"delay": 1e-9}
    assert objective(p, row(r, delay=2e-9, energy=9.0), refs) == pytest.approx(2.0)


def test_pareto_on_a_hand_built_table():
    r = synthetic_route()
    rows = [row(r, delay=1e-9, energy=3e-12), row(r, delay=2e-9, energy=2e-12),
            row(r, delay=2e-9, energy=3e-12), row(r, delay=3e-9, energy=1e-12)]
    assert pareto(rows, ("delay", "window", "energy", "area")) == [True, True, False, True]


def test_pareto_ignores_infeasible_rows():
    r = synthetic_route()
    rows = [row(r, delay=1e-9, energy=3e-12),
            row(r, delay=0.0, energy=0.0, status="cannot_meet")]
    assert pareto(rows, ("delay", "window", "energy", "area")) == [True, False]


def test_ties_break_on_the_route_tuple():
    a = row(replace(synthetic_route(), length_um=2000.0))
    b = row(replace(synthetic_route(), length_um=1000.0))
    assert best_row(problem(), [a, b], {"delay": 1e-9}).route.length_um == 1000.0


# --- Task 6: candidate identity and eligibility ------------------------------


def test_a_candidate_identity_is_its_route_and_its_exact_limit():
    r = synthetic_route()
    loose = CandidateRow(route=r, status="met", max_tran_ns=0.5)
    tight = CandidateRow(route=r, status="met", max_tran_ns=0.3)
    assert loose.identity == CandidateIdentity(r, 0.5)
    assert loose.identity != tight.identity
    # The identity is a stable, orderable key: the route first, then the limit.
    assert tight.identity.key() < loose.identity.key()


def test_best_row_ranks_only_candidates_eligible_to_win():
    r = synthetic_route()
    p = problem(free={"drive": (1, 2)})
    excluded = row(replace(r, drive=4), delay=1e-10)  # faster, but outside the domain
    allowed = row(replace(r, drive=1), delay=1e-9)
    assert not in_domain(p, excluded.route, excluded.max_tran_ns)
    assert not eligible(p, excluded)
    assert eligible(p, allowed)
    assert best_row(p, [excluded, allowed], {"delay": 1e-9}).route.drive == 1


def test_ties_break_on_the_full_identity():
    r = synthetic_route()
    loose = CandidateRow(route=r, status="met", max_tran_ns=0.5, delay_worst_s=1e-9,
                         delay_late_s=1e-9, window_s=0.0,
                         energy_cycle_j=1e-12, area_um2=50.0)
    tight = CandidateRow(route=r, status="met", max_tran_ns=0.3, delay_worst_s=1e-9,
                          delay_late_s=1e-9, window_s=0.0,
                          energy_cycle_j=1e-12, area_um2=50.0)
    # Same route, same score: the limit is the only thing left to decide on.
    assert best_row(problem(), [loose, tight], {"delay": 1e-9}).max_tran_ns == 0.3


# --- Task 7: one scored view behind every presentation -----------------------


def weighted_problem(**kw):
    """Delay weighted 1.0 and energy 0.5, with an energy cap of 3 pJ."""
    return problem(weights={"delay": 1.0, "energy": 0.5},
                   **kw)


def test_an_out_of_domain_reference_cannot_dominate_the_pareto_front():
    r = synthetic_route()
    p = problem(free={"drive": (1,)})
    reference = row(replace(r, drive=4), delay=1e-10)
    allowed = row(replace(r, drive=1), delay=1e-9)
    views = scored_view(p, [reference, allowed], references(p, reference))
    assert views[0].score == 1.0 and views[0].feasible
    assert [v.pareto for v in views] == [False, True]


def test_a_candidate_at_the_reference_scores_the_sum_of_the_weights():
    p = weighted_problem()
    reference = row(synthetic_route(), delay=1e-9, energy=2e-12)
    view = scored_view(p, [reference], references(p, reference))[0]
    assert view.score == pytest.approx(1.5)


def test_an_unavailable_score_is_never_a_zero():
    r = synthetic_route()
    p = problem(weights={"delay": 1.0})
    unscored = scored_view(p, [row(r)], {})[0]
    assert unscored.score is None and score_text(unscored.score) == "n/a"
    zero = scored_view(p, [row(r, delay=0.0)], {"delay": 1e-9})[0]
    assert zero.score == 0.0 and score_text(zero.score) == "0"


def test_one_display_conversion_serves_every_view():
    assert display("energy", 1e-12) == (1.0, "pJ")
    assert display("delay", 1e-9)[1] == "ps"
    assert display("delay", 1e-9)[0] == pytest.approx(1000.0)
    assert display("area", 50.0) == (50.0, "um2")
    assert display("energy", None) == (None, "pJ")
    assert display_text("energy", 1e-12) == "1"
    assert display_text("energy", None) == ""


def test_the_winner_comes_from_the_scored_view():
    r = synthetic_route()
    p = weighted_problem()
    reference = row(r, delay=1e-9, energy=2e-12)
    worse = row(replace(r, length_um=1000.0), delay=2e-9, energy=4e-12)
    refs = references(p, reference)
    views = scored_view(p, [reference, worse], refs)
    winner = best_of(views)
    assert winner is not None and winner.row is reference
    assert best_row(p, [reference, worse], refs) is reference


def test_a_varying_limit_is_reported_as_such():
    r = synthetic_route()
    one = CandidateRow(route=r, status="met", max_tran_ns=0.5)
    other = CandidateRow(route=r, status="met", max_tran_ns=0.3)
    assert limits_vary([one, other])
    assert not limits_vary([one])


def test_the_window_is_a_weighted_metric():
    r = synthetic_route()
    p = problem(weights={"delay": 1.0, "window": 1.0})
    reference = replace(row(r, delay=1e-9), window_s=1e-12)
    candidate = replace(reference, window_s=2e-12)
    refs = refs_of(p, reference)
    assert refs["window"] == 1e-12
    assert objective(p, candidate, refs) == pytest.approx(1.0 + 2.0)


def test_pareto_uses_the_window():
    r = synthetic_route()
    tight = replace(row(r, delay=1e-9, energy=1e-12, area=50.0), window_s=1e-12)
    loose = replace(tight, window_s=2e-12)
    assert pareto([tight, loose], ("delay", "window", "energy", "area")) == [True, False]


def test_a_pre_variation_row_scores_on_its_base_delay():
    r = synthetic_route()
    old = CandidateRow(route=r, status="met", delay_worst_s=1e-9, energy_cycle_j=1e-12,
                       area_um2=50.0)
    assert old.metric("delay") == 1e-9
    assert old.metric("window") == 0.0
    assert best_row(problem(), [old], {"delay": 1e-9}) is old
    assert scored_view(problem(), [old], {"delay": 1e-9})[0].plottable()


def test_a_failed_row_has_no_window_metric():
    failed = CandidateRow(route=synthetic_route(), status="failed")
    assert failed.metric("delay") is None
    assert failed.metric("window") is None


def test_a_pure_window_objective_still_scores_when_every_window_is_zero():
    r = synthetic_route()
    p = problem(weights={"delay": 0.0, "window": 1.0, "energy": 0.0, "area": 0.0})
    zero_window = row(r, delay=1e-9)
    assert refs_of(p, zero_window) == {}
    assert objective(p, zero_window, {}) == 0.0
    assert best_row(p, [zero_window], {}) is zero_window
    # A positive window without a normaliser still stays unscored.
    nonzero = replace(zero_window, window_s=5e-12)
    assert objective(p, nonzero, {}) is None


def test_scored_view_pareto_follows_active_criteria_and_omits_missing():
    r = synthetic_route()
    fast_hot = replace(row(r, delay=1e-9, energy=5e-12), ir_drop_pct=8.0, tracks_per_bit=4)
    slow_cool = replace(row(r, delay=2e-9, energy=1e-12), ir_drop_pct=2.0, tracks_per_bit=2)
    missing_ir = replace(row(r, delay=0.5e-9, energy=10e-12), ir_drop_pct=None, tracks_per_bit=1)

    # With only delay active, only the fastest row is on the front (missing IR ignored).
    delay_only = problem(weights={"delay": 1.0})
    views = scored_view(delay_only, [fast_hot, slow_cool, missing_ir],
                        references(delay_only, fast_hot))
    assert [v.pareto for v in views] == [False, False, True]

    # With delay + ir_drop active, fast_hot and slow_cool form the front;
    # missing_ir is omitted from both score and Pareto front.
    delay_ir = problem(weights={"delay": 1.0, "ir_drop": 1.0})
    refs = references(delay_ir, fast_hot)
    views = scored_view(delay_ir, [fast_hot, slow_cool, missing_ir], refs)
    assert [v.pareto for v in views] == [True, True, False]
    assert views[2].score is None

    # tracks_per_bit is also a first-class objective metric.
    delay_tracks = problem(weights={"delay": 1.0, "tracks_per_bit": 1.0})
    t_refs = references(delay_tracks, fast_hot)
    assert t_refs["tracks_per_bit"] == 4
    assert objective(delay_tracks, slow_cool, t_refs) == pytest.approx(2.0 + 0.5)
    t_views = scored_view(delay_tracks, [fast_hot, slow_cool], t_refs)
    assert [v.pareto for v in t_views] == [True, True]


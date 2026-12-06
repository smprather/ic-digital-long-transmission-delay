from dataclasses import replace

import pytest
from helpers import route as make_route

from longhaul.optimize import (
    CandidateIdentity,
    CandidateRow,
    best_row,
    eligible,
    feasible,
    in_domain,
    objective,
    pareto,
    references,
)
from longhaul.optimize_spec import Problem


def problem(**kw):
    base = {"name": "t", "locked": {}, "free": {},
            "weights": {"delay": 1.0, "energy": 0.0, "area": 0.0},
            "caps": {}, "max_tran_ns": 0.5}
    base.update(kw)
    return Problem(**base)


def row(route, delay=1e-9, energy=1e-12, area=50.0, status="met"):
    return CandidateRow(route=route, status=status, delay_worst_s=delay,
                        energy_cycle_j=energy, area_um2=area)


def refs_of(p, r):
    return references(p, r)


def test_the_objective_blends_exact_metrics_against_the_reference(pdk):
    r = make_route(pdk)
    p = problem(weights={"delay": 0.5, "energy": 0.25, "area": 0.25})
    reference = row(r, delay=1e-9, energy=2e-12, area=50.0)
    candidate = row(r, delay=2e-9, energy=4e-12, area=100.0)
    assert objective(p, candidate, refs_of(p, reference)) == pytest.approx(2.0)


def test_a_cap_makes_a_candidate_infeasible_but_keeps_its_row(pdk):
    r = make_route(pdk)
    p = problem(caps={"max_energy_j": 3e-12})
    candidate = row(r, energy=4e-12)
    assert not feasible(candidate, p.caps)
    assert objective(p, candidate, refs_of(p, row(r, energy=2e-12))) is None


def test_a_zero_reference_metric_is_dropped_from_the_blend(pdk):
    r = make_route(pdk)
    p = problem(weights={"delay": 1.0, "energy": 1.0})
    reference = row(r, delay=1e-9, energy=0.0)
    refs = refs_of(p, reference)
    assert refs == {"delay": 1e-9}
    assert objective(p, row(r, delay=2e-9, energy=9.0), refs) == pytest.approx(2.0)


def test_pareto_on_a_hand_built_table(pdk):
    r = make_route(pdk)
    rows = [row(r, delay=1e-9, energy=3e-12), row(r, delay=2e-9, energy=2e-12),
            row(r, delay=2e-9, energy=3e-12), row(r, delay=3e-9, energy=1e-12)]
    assert pareto(rows) == [True, True, False, True]


def test_pareto_ignores_infeasible_rows(pdk):
    r = make_route(pdk)
    rows = [row(r, delay=1e-9, energy=3e-12),
            row(r, delay=0.0, energy=0.0, status="cannot_meet")]
    assert pareto(rows) == [True, False]


def test_ties_break_on_the_route_tuple(pdk):
    a = row(replace(make_route(pdk), length_um=2000.0))
    b = row(replace(make_route(pdk), length_um=1000.0))
    assert best_row(problem(), [a, b], {"delay": 1e-9}).route.length_um == 1000.0


# --- Task 6: candidate identity and eligibility ------------------------------


def test_a_candidate_identity_is_its_route_and_its_exact_limit(pdk):
    r = make_route(pdk)
    loose = CandidateRow(route=r, status="met", max_tran_ns=0.5)
    tight = CandidateRow(route=r, status="met", max_tran_ns=0.3)
    assert loose.identity == CandidateIdentity(r, 0.5)
    assert loose.identity != tight.identity
    # The identity is a stable, orderable key: the route first, then the limit.
    assert tight.identity.key() < loose.identity.key()


def test_best_row_ranks_only_candidates_eligible_to_win(pdk):
    r = make_route(pdk)
    p = problem(free={"drive": (1, 2)})
    excluded = row(replace(r, drive=4), delay=1e-10)  # faster, but outside the domain
    allowed = row(replace(r, drive=1), delay=1e-9)
    assert not in_domain(p, excluded.route, excluded.max_tran_ns)
    assert not eligible(p, excluded)
    assert eligible(p, allowed)
    assert best_row(p, [excluded, allowed], {"delay": 1e-9}).route.drive == 1


def test_ties_break_on_the_full_identity(pdk):
    r = make_route(pdk)
    loose = CandidateRow(route=r, status="met", max_tran_ns=0.5, delay_worst_s=1e-9,
                         energy_cycle_j=1e-12, area_um2=50.0)
    tight = CandidateRow(route=r, status="met", max_tran_ns=0.3, delay_worst_s=1e-9,
                         energy_cycle_j=1e-12, area_um2=50.0)
    # Same route, same score: the limit is the only thing left to decide on.
    assert best_row(problem(), [loose, tight], {"delay": 1e-9}).max_tran_ns == 0.3

import csv
import json
from dataclasses import fields
from typing import Any

import pytest
from helpers import fake_tech
from helpers import route as make_route

from longhaul.model import RouteInputs
from longhaul.optimize import CandidateRow, references, scored_view
from longhaul.optimize_io import (
    CandidatesCsv,
    best_document,
    new_optimization_dir,
    pareto_figure,
    publish_candidates,
    write_best,
    write_html,
    write_pareto,
    write_problem,
)
from longhaul.optimize_spec import Problem


def a_problem(**kw):
    base: dict[str, Any] = {
        "name": "t", "locked": {"length_um": 5000.0, "max_tran_ns": 0.5},
        "free": {}, "weights": {"delay": 1.0, "energy": 0.0, "area": 0.0},
        "max_tran_ns": 0.5}
    base.update(kw)
    return Problem(**base)


def a_weighted_problem(**kw):
    """Delay weighted 1.0 and energy 0.5."""
    return a_problem(weights={"delay": 1.0, "energy": 0.5}, **kw)


def a_row(route, delay=2e-9, energy=2e-12, area=100.0, max_tran_ns=0.5, n_stages=3):
    return CandidateRow(route=route, status="met", n_stages=n_stages, delay_worst_s=delay,
                        delay_late_s=delay, window_s=0.0,
                        energy_cycle_j=energy, area_um2=area, max_tran_ns=max_tran_ns)


def test_candidate_columns_carry_the_geometry():
    from longhaul.optimize_io import CSV_COLUMNS, PARETO_COLUMNS, RAW_COLUMNS

    for columns in (RAW_COLUMNS, CSV_COLUMNS, PARETO_COLUMNS):
        at = columns.index("n_stages")
        assert columns[at + 1:at + 5] == (
            "space_um", "track_pitch_um", "um_per_bit", "tracks_per_bit"
        )


def test_the_published_csv_scores_from_frozen_references(pdk, tmp_path):
    route = make_route(pdk)
    problem = a_weighted_problem()
    reference = a_row(route, delay=1e-9, energy=2e-12)
    views = scored_view(problem, [reference], references(problem, reference))
    path = tmp_path / "candidates.csv"
    publish_candidates(path, views)
    from longhaul.model import ROUTE_SCALAR_FIELDS

    rows = list(csv.DictReader(path.open()))
    assert list(rows[0])[:len(ROUTE_SCALAR_FIELDS)] == list(ROUTE_SCALAR_FIELDS)
    assert rows[0]["layer"] == route.layer
    # Delay 1.0 and energy 0.5 at the reference's own values: the sum of the weights.
    assert float(rows[0]["objective"]) == 1.5
    assert rows[0]["feasible"] == "true" and rows[0]["transition_met"] == "true"
    # The data export keeps the exact SI values.
    assert float(rows[0]["energy_cycle_j"]) == 2e-12
    assert float(rows[0]["delay_worst_s"]) == 1e-9


def test_the_journal_keeps_every_evaluated_row_raw(pdk, tmp_path):
    path = tmp_path / "candidates.csv"
    rows = [a_row(make_route(pdk, length_um=1000.0)),
            a_row(make_route(pdk, length_um=2000.0))]
    with CandidatesCsv(path, a_problem()) as journal:
        for row in rows:
            journal.write(row)
        assert journal.rows == rows
        raw = list(csv.DictReader(path.open()))
    assert [r["length_um"] for r in raw] == ["1000.0", "2000.0"]
    assert "objective" not in raw[0]


def test_the_publish_replaces_the_journal_atomically(pdk, tmp_path):
    path = tmp_path / "candidates.csv"
    problem = a_weighted_problem()
    row = a_row(make_route(pdk))
    with CandidatesCsv(path, problem) as journal:
        journal.write(row)
    publish_candidates(path, scored_view(problem, [row], {"delay": 2e-9, "energy": 2e-12}))
    assert float(next(csv.DictReader(path.open()))["objective"]) == 1.5
    assert not list(tmp_path.glob("*.tmp")), "a staging file survived the publish"


def test_the_run_directory_holds_the_problem_the_best_and_the_front(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    directory = new_optimization_dir(tmp_path / "runs", "demo")
    problem = a_problem()
    write_problem(directory, problem, tech, candidates=2)
    route = make_route(pdk)
    best = a_row(route)
    write_best(directory, best, problem)
    doc = json.loads((directory / "best.json").read_text())
    assert doc["route"]["layer"] == route.layer and doc["n_stages"] == 3
    assert (directory / "optimize.toml").read_text().count("[provenance]") == 1
    assert "budget_sims" not in (directory / "optimize.toml").read_text()
    assert best_document(best, problem)["delay_worst_s"] == best.delay_worst_s


def test_the_best_document_can_name_the_stop_reason(pdk):
    best = a_row(make_route(pdk))
    assert best_document(best, a_problem(), stopped="converged")["stopped"] == "converged"


def test_pareto_writes_only_the_front(pdk, tmp_path):
    rows = [a_row(make_route(pdk, length_um=1000.0), delay=1e-9, energy=3e-12),
            a_row(make_route(pdk, length_um=2000.0), delay=2e-9, energy=2e-12),
            a_row(make_route(pdk, length_um=3000.0), delay=3e-9, energy=4e-12)]
    views = scored_view(a_weighted_problem(), rows, {"delay": 1e-9, "energy": 3e-12})
    front = write_pareto(tmp_path, views)
    assert front == 2
    csv_rows = list(csv.DictReader((tmp_path / "pareto.csv").open()))
    assert len(csv_rows) == 2
    assert (tmp_path / "pareto.png").stat().st_size > 0


def test_the_pareto_csv_carries_the_tested_limit(pdk, tmp_path):
    rows = [a_row(make_route(pdk, length_um=1000.0), delay=1e-9, energy=3e-12,
                  max_tran_ns=0.3),
            a_row(make_route(pdk, length_um=2000.0), delay=2e-9, energy=2e-12,
                  max_tran_ns=0.5)]
    write_pareto(tmp_path, scored_view(a_weighted_problem(), rows,
                                       {"delay": 1e-9, "energy": 3e-12}))
    csv_rows = list(csv.DictReader((tmp_path / "pareto.csv").open()))
    assert [r["max_tran_ns"] for r in csv_rows] == ["0.3", "0.5"]


def test_the_plot_uses_pj_for_the_energy_axis(pdk):
    rows = [a_row(make_route(pdk, length_um=1000.0), delay=1e-9, energy=1e-12)]
    ax = pareto_figure(scored_view(a_problem(), rows, {"delay": 1e-9})).axes[0]
    assert "pJ" in ax.get_ylabel()
    assert "ps" in ax.get_xlabel()
    ys = [y for collection in ax.collections for _x, y in collection.get_offsets()]
    assert ys == [pytest.approx(1.0)]


def test_an_unavailable_score_does_not_break_the_html(pdk, tmp_path):
    rows = [a_row(make_route(pdk, length_um=1000.0), delay=1e-9, energy=1e-12)]
    views = scored_view(a_problem(), rows, {})  # no normaliser: nothing is scored
    assert all(v.score is None for v in views)
    write_html(tmp_path / "o.html", views)
    text = (tmp_path / "o.html").read_text()
    # The hover text carries the score slot, and an unavailable score is not a zero.
    assert "obj=" in text and "obj=0" not in text


def test_empty_datasets_write_without_formatting_errors(pdk, tmp_path):
    write_html(tmp_path / "empty.html", [])
    assert write_pareto(tmp_path, []) == 0
    publish_candidates(tmp_path / "candidates.csv", [])
    assert list(csv.DictReader((tmp_path / "candidates.csv").open())) == []


def test_exports_record_sigma_and_label_late_delay_axis(pdk, tmp_path):
    from longhaul.optimize_spec import load_problem

    tech = fake_tech(pdk, tmp_path)
    problem = a_problem()
    prob_path = write_problem(tmp_path, problem, tech, candidates=1, sigma=2.5)
    loaded = load_problem(prob_path)
    assert loaded.provenance.settings["variation_sigma"] == "2.5"

    r = CandidateRow(route=make_route(pdk), status="met", n_stages=3,
                     sigma_multiplier=2.5, delay_worst_s=1e-9, delay_base_s=1e-9,
                     delay_late_s=1.1e-9, window_s=0.2e-9,
                     energy_cycle_j=1e-12, area_um2=50.0, max_tran_ns=0.5)
    views = scored_view(problem, [r], {"delay": 1.1e-9})
    assert best_document(views[0], problem)["sigma_multiplier"] == 2.5
    publish_candidates(tmp_path / "candidates.csv", views)
    assert next(csv.DictReader((tmp_path / "candidates.csv").open()))["sigma_multiplier"] == "2.5"
    write_pareto(tmp_path, views)
    assert next(csv.DictReader((tmp_path / "pareto.csv").open()))["sigma_multiplier"] == "2.5"
    ax = pareto_figure(views).axes[0]
    assert "late variation delay" in ax.get_xlabel()

    # Pre-variation rows (only delay_worst_s) still plot cleanly.
    old = CandidateRow(route=make_route(pdk), status="met", n_stages=3,
                       delay_worst_s=1e-9, energy_cycle_j=1e-12, area_um2=50.0,
                       max_tran_ns=0.5)
    old_ax = pareto_figure(scored_view(problem, [old], {"delay": 1e-9})).axes[0]
    assert any(len(c.get_offsets()) == 1 for c in old_ax.collections)


def test_ir_drop_pct_recorded_in_csv_pareto_and_best_json(pdk, tmp_path):
    from longhaul.optimize_io import CSV_COLUMNS, PARETO_COLUMNS, RAW_COLUMNS

    for columns in (RAW_COLUMNS, CSV_COLUMNS, PARETO_COLUMNS):
        assert "ir_drop_pct" in columns

    problem = a_problem()
    row = CandidateRow(
        route=make_route(pdk), status="met", n_stages=3,
        delay_worst_s=1e-9, delay_base_s=1e-9, delay_late_s=1.1e-9,
        ir_drop_pct=3.75, window_s=0.2e-9, energy_cycle_j=1e-12,
        area_um2=50.0, max_tran_ns=0.5,
    )
    views = scored_view(problem, [row], {"delay": 1.1e-9})
    assert views[0].ir_drop_pct == pytest.approx(3.75)
    assert best_document(views[0], problem)["ir_drop_pct"] == pytest.approx(3.75)

    publish_candidates(tmp_path / "candidates.csv", views)
    cand_csv = next(csv.DictReader((tmp_path / "candidates.csv").open()))
    assert float(cand_csv["ir_drop_pct"]) == pytest.approx(3.75)

    write_pareto(tmp_path, views)
    pareto_csv = next(csv.DictReader((tmp_path / "pareto.csv").open()))
    assert float(pareto_csv["ir_drop_pct"]) == pytest.approx(3.75)


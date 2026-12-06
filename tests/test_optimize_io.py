import csv
import json
from dataclasses import fields

from helpers import fake_tech
from helpers import route as make_route

from longhaul.model import RouteInputs
from longhaul.optimize import CandidateRow
from longhaul.optimize_io import (
    CandidatesCsv,
    best_document,
    new_optimization_dir,
    write_best,
    write_pareto,
    write_problem,
)
from longhaul.optimize_spec import Problem


def a_problem():
    return Problem(name="t", locked={"length_um": 5000.0, "max_tran_ns": 0.5},
                   free={}, weights={"delay": 1.0, "energy": 0.0, "area": 0.0},
                   caps={}, max_tran_ns=0.5)


def a_row(route, delay=2e-9, energy=2e-12, area=100.0):
    return CandidateRow(route=route, status="met", n_stages=3,
                        delay_worst_s=delay, energy_cycle_j=energy, area_um2=area)


def test_candidates_csv_has_the_route_fields_first(pdk, tmp_path):
    route = make_route(pdk)
    refs = {"delay": 1e-9}
    path = tmp_path / "candidates.csv"
    with CandidatesCsv(path, a_problem(), refs) as out:
        out.write(a_row(route))
    rows = list(csv.DictReader(path.open()))
    assert list(rows[0])[:13] == [f.name for f in fields(RouteInputs)]
    assert rows[0]["layer"] == route.layer
    assert float(rows[0]["objective"]) == 2.0
    assert rows[0]["feasible"] == "true"


def test_the_reference_row_scores_one(pdk, tmp_path):
    route = make_route(pdk)
    path = tmp_path / "candidates.csv"
    with CandidatesCsv(path, a_problem(), {}, base=route) as out:
        out.write(a_row(route))
    row = next(csv.DictReader(path.open()))
    assert float(row["objective"]) == 1.0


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
    assert best_document(best, problem)["delay_worst_s"] == best.delay_worst_s


def test_pareto_writes_only_the_front(pdk, tmp_path):
    rows = [a_row(make_route(pdk, length_um=1000.0), delay=1e-9, energy=3e-12),
            a_row(make_route(pdk, length_um=2000.0), delay=2e-9, energy=2e-12),
            a_row(make_route(pdk, length_um=3000.0), delay=3e-9, energy=4e-12)]
    front = write_pareto(tmp_path, rows, a_problem(), {"delay": 1e-9})
    assert front == 2
    csv_rows = list(csv.DictReader((tmp_path / "pareto.csv").open()))
    assert len(csv_rows) == 2
    assert (tmp_path / "pareto.png").stat().st_size > 0

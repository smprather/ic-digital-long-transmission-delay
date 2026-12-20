"""The genetic search arm: mixed-grid operators, duplicates and front recovery."""

import threading
from pathlib import Path
from typing import Any

import numpy as np
from helpers import fake_tech

from longhaul.batch_search import Encoding, batch_size
from longhaul.genetic_search import (
    candidate_values,
    crossover,
    mutate,
)
from longhaul.model import TrackGeometry
from longhaul.optimize import (
    Schedule,
    _domain_candidates,
    _row,
    search,
    start_candidate,
)
from longhaul.optimize_spec import KnobRange, Problem, dump_problem, load_problem
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult

BASE_LOCKED: dict[str, Any] = dict(  # noqa: C408 - keyword helper
    length_um=5000.0, max_tran_ns=0.5, spacing_factor=1.0,
    below_layer="one_below", above_layer="one_above", family="buf",
    end_load=True, supply_pin_ohms=50.0, below_scale=1.0, above_scale=1.0,
    via_cuts=1)


def _problem(**kw):
    base: dict[str, Any] = dict(  # noqa: C408 - keyword helper
        name="ga",
        locked=dict(BASE_LOCKED),
        free={"drive": [1, 2, 4],
              "layer": ["Metal1", "Metal2", "Metal3"],
              "width_factor": KnobRange(1.0, 2.0, 0.25)},
        weights={"delay": 1.0, "window": 0.0, "energy": 1.0,
                 "area": 0.0, "um_per_bit": 0.0},
        max_tran_ns=0.5, jobs=4, search="genetic")
    base.update(kw)
    return Problem(**base)


def _geometry() -> TrackGeometry:
    return TrackGeometry(
        layer="Metal4", direction="VERTICAL", pitch_um=1.0, offset_um=0.0,
        width_um=0.2, min_space_um=0.2, tracks=1, space_um=0.2,
        neighbor_width_um=0.2, um_per_bit=0.5, shielded=False)


def _result(route, limit, delay=1e-9, energy=1e-12, *, simulated=1,
            feasible=True):
    probe = None
    status = "met"
    if feasible:
        probe = ProbeResult(
            key=f"k-{route.layer}-{route.width_factor}-{route.drive}",
            n_stages=3, stage_length_um=route.length_um / 3,
            delay_rise_s=delay, delay_fall_s=delay,
            tran_rise_s=(1e-11,) * 3, tran_fall_s=(1e-11,) * 3,
            run_dir=Path("/nonexistent"), seconds=0.0, ngspice_runs=2,
            cached=False, energy_rise_j=energy / 2, energy_fall_j=energy / 2)
    else:
        status = "cannot_meet"
    return SolveResult(
        route=route, max_tran_s=limit * 1e-9, status=status,
        n_stages=3 if feasible else None, probe=probe, best_n=3,
        best_worst_tran_s=1e-11, probe_keys=(), simulated=simulated, cached=0,
        ngspice_runs=2, seconds=0.0, cell_count=3 if feasible else None,
        cell_area_um2=100.0, error=None, geometry=_geometry())


def _tech(pdk, tmp_path, workers=12):
    tech = fake_tech(pdk, tmp_path)
    tech.workers = workers
    return tech


def _operator_problem():
    locked = {k: v for k, v in BASE_LOCKED.items()
              if k not in ("max_tran_ns", "spacing_factor")}
    return _problem(
        locked=locked,
        free={"drive": [1, 2, 4], "layer": ["Metal1", "Metal2", "Metal3"],
              "width_factor": KnobRange(1.0, 2.0, 0.25),
              "spacing_factor": [1.0, 2.0], "shielded": [False, True]},
        max_tran_ns=0.5)


def test_genetic_search_mode_round_trips_in_problem_files(tmp_path):
    problem = _problem()
    dumped = dump_problem(problem)
    assert 'search = "genetic"' in dumped
    path = tmp_path / "genetic.toml"
    path.write_text(dumped)
    again = load_problem(path)
    assert again.search == "genetic"


def test_crossover_is_uniform_per_knob_and_stays_on_grid(pdk, tmp_path):
    problem = _operator_problem()
    encoding = Encoding(problem, _tech(pdk, tmp_path))
    rng = np.random.default_rng(7)
    left = candidate_values(encoding, encoding.candidate({
        knob: encoding.grids[knob].values[0] for knob in encoding.knobs}))
    right = candidate_values(encoding, encoding.candidate({
        knob: encoding.grids[knob].values[-1] for knob in encoding.knobs}))
    takes_left = {knob: set() for knob in encoding.knobs}
    for _ in range(80):
        child = crossover(encoding, left, right, rng)
        for knob in encoding.knobs:
            assert child[knob] in encoding.grids[knob].values
            assert child[knob] in (left[knob], right[knob])
            takes_left[knob].add(child[knob] == left[knob])
    assert all(choices == {True, False} for choices in takes_left.values())


def test_mutation_stays_on_the_grid_and_uses_step_or_redraw(pdk, tmp_path):
    problem = _operator_problem()
    encoding = Encoding(problem, _tech(pdk, tmp_path))
    rng = np.random.default_rng(11)
    start = {knob: encoding.grids[knob].values[len(encoding.grids[knob].values) // 2]
             for knob in encoding.knobs}
    adjacent = set()
    redraw = set()
    for _ in range(600):
        start_index = {knob: encoding.grids[knob].values.index(start[knob])
                       for knob in encoding.knobs}
        child = mutate(encoding, start, rng)
        for knob in encoding.knobs:
            values = encoding.grids[knob].values
            assert child[knob] in values
            index = values.index(child[knob])
            if encoding.kind[knob] == "categorical" or index == start_index[knob]:
                continue
            if abs(index - start_index[knob]) == 1:
                adjacent.add(knob)
            else:
                redraw.add(knob)
    assert adjacent
    assert redraw


def test_operators_only_produce_unique_grid_identities(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=8)
    problem = _problem(
        free={"drive": [1, 2, 4], "layer": ["Metal1", "Metal2"],
              "width_factor": KnobRange(1.0, 1.5, 0.5)})
    calls = []
    lock = threading.Lock()

    def fake(tech_, route, limit, cancel=None, **kwargs):
        score = (route.drive + 2 * route.width_factor
                 + (0.0 if route.layer == "Metal1" else 1.0))
        with lock:
            calls.append((route, limit))
        return _result(route, limit, delay=score * 1e-9,
                       energy=(10.0 - score) * 1e-12)

    with Schedule(tech, jobs=4) as schedule:
        found = search(schedule, problem, solve_fn=fake)
    identities = [row.identity for row in found.rows]
    assert len(identities) == len(set(identities))
    assert found.stopped == "exhausted"
    assert len(identities) == 1 + 12  # reference + the 12-point grid
    assert len(calls) == len(identities)


def test_initial_population_is_reference_seed_and_lhs_fill(pdk, tmp_path):
    problem = _problem(
        free={"width_factor": KnobRange(1.0, 2.0, 0.25)},
        jobs=2)
    tech = _tech(pdk, tmp_path, workers=6)
    q = batch_size(6, [])
    assert q == 2
    lock = threading.Lock()
    started = []
    gate = threading.Event()

    def fake(tech_, route, limit, cancel=None, **kwargs):
        identity = (route.layer, route.drive, route.width_factor, round(limit, 9))
        with lock:
            assert identity not in started
            started.append(identity)
            if len(started) >= q:
                gate.set()
        assert gate.wait(10)
        return _result(route, limit, delay=route.width_factor * 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem, solve_fn=fake)
    assert found.stopped == "exhausted"
    initial = started[:q]
    assert len(initial) == 2
    assert len(set(initial)) == 2
    # Every initial route is on the width grid and the reference is included;
    # with one seed candidate the remaining slot came from the LHS fill.
    widths = {1.0, 1.25, 1.5, 1.75, 2.0}
    assert all(width in widths for _layer, _drive, width, _limit in initial)
    assert len({(layer, drive, limit) for layer, drive, _w, limit in initial}) == 1
    assert initial[0][3] == 0.5


def test_genetic_live_weight_change_changes_the_winner(pdk, tmp_path):
    from longhaul.optimize import LiveWeights

    tech = _tech(pdk, tmp_path, workers=4)
    problem = _problem(
        free={"drive": [1, 2, 4],
              "width_factor": KnobRange(1.0, 2.0, 0.5)},
        weights={"delay": 1.0, "window": 0.0, "energy": 0.0,
                 "area": 0.0, "um_per_bit": 0.0},
        jobs=2)

    def fake(tech_, route, limit, cancel=None, **kwargs):
        if route.drive == 1:
            return _result(route, limit, delay=1e-9, energy=10e-12)
        if route.drive == 2:
            return _result(route, limit, delay=10e-9, energy=1e-12)
        return _result(route, limit, delay=2e-9, energy=2e-12)

    ctl = LiveWeights(problem.weights)
    applied = [False]

    def on_row(row):
        if not applied[0] and row.route.drive == 2:
            applied[0] = True
            ctl.apply({"delay": 0.0, "window": 0.0, "energy": 1.0,
                       "area": 0.0, "um_per_bit": 0.0})

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem, solve_fn=fake,
                       live_weights=ctl, on_row=on_row)
    assert found.stopped == "exhausted"
    assert found.best is not None and found.best.route.drive == 2
    assert found.weights is not None
    assert found.weights["energy"] == 1.0 and found.weights["delay"] == 0.0
    assert len(found.weight_changes) == 1
    assert found.refs.get("delay") and found.refs.get("energy")


def test_seeded_determinism_given_completion_order(pdk, tmp_path):
    problem = _problem(
        free={"drive": [1, 2, 4], "layer": ["Metal1", "Metal2"],
              "width_factor": KnobRange(1.0, 1.5, 0.5)},
        jobs=2)

    def controlled(root):
        tech = _tech(pdk, tmp_path / root, workers=8)
        condition = threading.Condition()
        launched: dict[Any, threading.Event] = {}
        pending_target = [0]
        fill_generation = [0]
        completed = []
        finished = [False]
        result = {}

        def key(route, limit):
            return (route.drive, route.layer, route.width_factor, round(limit, 9))

        def fake(tech_, route, limit, cancel=None, **kwargs):
            k = key(route, limit)
            event = threading.Event()
            with condition:
                assert k not in launched, f"duplicate in-flight identity {k}"
                launched[k] = event
                condition.notify_all()
            assert event.wait(10)
            score = route.drive + 2 * route.width_factor
            return _result(route, limit, delay=score * 1e-9,
                           energy=(10.0 - score) * 1e-12)

        def on_row(row):
            with condition:
                completed.append(key(row.route, row.max_tran_ns))
                condition.notify_all()

        def on_fill(count):
            with condition:
                fill_generation[0] += 1
                pending_target[0] = count
                condition.notify_all()

        def work():
            with Schedule(tech, jobs=2) as schedule:
                result["found"] = search(schedule, problem, solve_fn=fake,
                                         on_row=on_row, _on_fill=on_fill)
            with condition:
                finished[0] = True
                condition.notify_all()

        worker = threading.Thread(target=work)
        worker.start()
        order = []
        generation = 0
        try:
            while True:
                with condition:
                    while not finished[0]:
                        if (fill_generation[0] > generation
                                and pending_target[0] == 0 and not launched):
                            condition.wait(0.05)
                            continue
                        if (fill_generation[0] > generation
                                and len(launched) >= pending_target[0]):
                            break
                        condition.wait(0.05)
                    if not launched:
                        break
                    chosen = min(launched)
                    event = launched.pop(chosen)
                    generation = fill_generation[0]
                order.append(chosen)
                event.set()
                with condition:
                    while chosen not in completed and not finished[0]:
                        condition.wait(0.05)
        finally:
            for event in launched.values():
                event.set()
            worker.join(10)
        assert not worker.is_alive()
        return result["found"], order

    first, first_order = controlled("one")
    second, second_order = controlled("two")
    assert first_order == second_order
    assert [row.identity for row in first.rows] == [
        row.identity for row in second.rows]
    assert [row.finish_order for row in first.rows] == [
        row.finish_order for row in second.rows]
    assert first.waves == second.waves
    assert first.stopped == second.stopped == "exhausted"


def _two_objective_front(rows):
    points = []
    for row in rows:
        if not row.feasible:
            continue
        delay = row.metric("delay")
        energy = row.metric("energy")
        if delay is None or energy is None:
            continue
        points.append((delay, energy, row.identity))
    front = set()
    for d, e, identity in points:
        if not any(od <= d and oe <= e and (od < d or oe < e)
                   for od, oe, _ in points):
            front.add(identity)
    return front


def test_front_recovery_on_a_fake_two_objective_grid(pdk, tmp_path):
    locked = {k: v for k, v in BASE_LOCKED.items()
              if k not in ("max_tran_ns", "layer")}
    problem = _problem(
        locked=locked,
        free={"drive": [1, 2, 4, 8, 16],
              "width_factor": KnobRange(1.0, 5.0, 0.5)},
        jobs=2)
    tech = _tech(pdk, tmp_path, workers=12)
    drives = [1, 2, 4, 8, 16]

    def metrics_for(route):
        d = drives.index(route.drive)
        w = round((route.width_factor - 1.0) / 0.5)
        delay = (1.0 + 0.5 * d + 0.4 * (8 - w)) * 1e-9
        energy = (1.0 + 0.5 * (4 - d) + 0.4 * w) * 1e-12
        return delay, energy

    def fake(tech_, route, limit, cancel=None, **kwargs):
        delay, energy = metrics_for(route)
        return _result(route, limit, delay=delay, energy=energy)

    grids = {k: problem.grid(tech, k) for k in problem.free_knobs}
    rules = problem.rules(tech.cfg)
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    start = start_candidate(problem, grids, tech.stack, base,
                            problem.max_tran_ns, rules=rules)
    true_rows = []
    for candidate in _domain_candidates(problem, grids, tech, start, rules):
        delay, energy = metrics_for(candidate.route)
        result = _result(candidate.route, candidate.max_tran_ns,
                         delay=delay, energy=energy)
        true_rows.append(_row(candidate.route, result, 0,
                              candidate.max_tran_ns, stack=tech.stack))
    true_front = _two_objective_front(true_rows)
    assert len(true_front) >= 3

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem, solve_fn=fake)
    assert found.stopped == "exhausted"
    assert _two_objective_front(found.rows) == true_front
    assert {row.identity for row in found.rows} == {
        row.identity for row in true_rows}
    assert len({row.identity for row in found.rows}) == len(found.rows)

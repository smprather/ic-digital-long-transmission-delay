import threading
import time
from typing import Any

import numpy as np
from helpers import canned_result, fake_tech

from longhaul.batch_search import Encoding, MetricSurrogates
from longhaul.compute import LOCAL, ComputeBudget
from longhaul.ngspice import CancelToken
from longhaul.optimize import CandidateRow, Schedule, search
from longhaul.optimize_spec import KnobRange, Problem


def _tech(pdk, tmp_path, *, workers=4):
    tech = fake_tech(pdk, tmp_path)
    tech.workers = workers
    return tech


def _problem(**kw):
    base: dict[str, Any] = dict(  # noqa: C408 - keyword helper
        name="async-test",
        locked={"length_um": 5000.0, "max_tran_ns": 0.5,
                "spacing_factor": 1.0, "below_layer": "one_below",
                "above_layer": "one_above", "family": "buf", "end_load": True,
                "supply_pin_ohms": 50.0, "below_scale": 1.0, "above_scale": 1.0,
                "via_cuts": 1},
        free={"drive": [1, 2, 4], "width_factor": (1.0, 1.5),
              "spacing_factor": (1.0,), "shielded": (False,)},
        weights={"delay": 1.0, "window": 0.0, "energy": 0.0, "area": 0.0,
                 "um_per_bit": 0.0},
        max_tran_ns=0.5, jobs=4, search="batch")
    base.update(kw)
    return Problem(**base)


def test_async_replaces_finished_points_without_waiting_for_slowest(
        pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=4)
    budget = ComputeBudget(local=4)
    client = budget.client("study", interactive=False)
    tech.client = lambda: client
    p = _problem()
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    slow_started = threading.Event()
    release_slow = threading.Event()
    lock = threading.Lock()
    calls: list = []
    active_max = [0]

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        with lock:
            calls.append((route, limit))
        if route == base and limit == p.max_tran_ns and not slow_started.is_set():
            slow_started.set()
            with tech_.client().slot(LOCAL, cancel):
                with lock:
                    active_max[0] = max(active_max[0], client.active_simulations())
                assert release_slow.wait(5)
            return canned_result(route, limit, simulated=1)
        with tech_.client().slot(LOCAL, cancel):
            with lock:
                active_max[0] = max(active_max[0], client.active_simulations())
            return canned_result(route, limit, simulated=1)

    token = CancelToken()
    found = {}

    def run():
        with Schedule(tech, jobs=4) as schedule:
            found["result"] = search(schedule, p, solve_fn=fake, cancel=token)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert slow_started.wait(5)
        deadline = time.monotonic() + 5
        while len(calls) < 5 and time.monotonic() < deadline and worker.is_alive():
            time.sleep(0.005)
        assert len(calls) >= 5, "finished points did not free and refill slots"
        assert worker.is_alive(), "search waited for the slow point before continuing"
        assert active_max[0] <= 4
        # Point identities are never submitted twice, even while one is pending.
        keys = [(routes_key(route), limit) for route, limit in calls]
        assert len(keys) == len(set(keys))
        # The domain is small enough to finish once the slow point releases.
    finally:
        release_slow.set()
        worker.join(10)
    assert not worker.is_alive()
    assert "result" in found
    assert found["result"].best is not None


def test_async_pending_identity_is_excluded_from_replacement_proposals(
        pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=2)
    p = _problem(
        free={"width_factor": KnobRange(1.0, 3.0, 0.25),
              "spacing_factor": (1.0,), "shielded": (False,)},
        jobs=2)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    lock = threading.Lock()
    calls: list = []
    slow_event = threading.Event()
    slow_started = threading.Event()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        with lock:
            calls.append((routes_key(route), round(float(limit), 9)))
        if route == base:
            return canned_result(route, limit, simulated=1)
        if not slow_started.is_set():
            slow_started.set()
            assert slow_event.wait(10)
        return canned_result(route, limit, simulated=1)

    found = {}

    def run():
        with Schedule(tech, jobs=2) as schedule:
            found["result"] = search(schedule, p, solve_fn=fake)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert slow_started.wait(5)
        deadline = time.monotonic() + 5
        while len(calls) < 9 and time.monotonic() < deadline:
            time.sleep(0.005)
        # With one point pending, the other slot still consumes the rest of the
        # domain without ever proposing the pending identity again.
        assert len(calls) >= 9
        assert worker.is_alive()
        assert len(calls) == len(set(calls))
    finally:
        slow_event.set()
        worker.join(10)
    assert not worker.is_alive()
    assert found["result"].best is not None
    assert len(calls) == len(set(calls)) == 9


def test_metric_surrogates_weighted_sum_and_no_refit_on_weight_change(
        pdk, tmp_path):
    p = _problem(weights={"delay": 1.0, "window": 0.0, "energy": 1.0,
                          "area": 0.0, "um_per_bit": 0.0})
    # skip selecting a driver: this helper only needs an Encoding with geometry.
    tech = _tech(pdk, tmp_path, workers=4)
    p = _problem(free={"drive": [1], "width_factor": (1.0, 1.5, 2.0)},
                 weights={"delay": 1.0, "window": 0.0, "energy": 1.0,
                          "area": 0.0, "um_per_bit": 0.0})
    encoding = Encoding(p, tech)
    candidates = [
        encoding.candidate({"drive": 1, "width_factor": w})
        for w in (1.0, 1.5, 2.0)
    ]
    rows = []
    for index, candidate in enumerate(candidates):
        x = index / 2.0
        rows.append(CandidateRow(
            route=candidate.route, status="met", max_tran_ns=candidate.max_tran_ns,
            delay_late_s=1e-9 * float(np.exp(0.5 * x)),
            energy_cycle_j=1e-12 * float(np.exp(-0.25 * x)),
            n_stages=3))
    refs = {"delay": 1e-9, "energy": 1e-12}
    surrogate = MetricSurrogates(encoding)
    assert surrogate.fit(p, rows, refs, rows[0], pending=[]) is True
    assert surrogate.fit_count == 1
    held_out = candidates
    rng_a = np.random.default_rng(17)
    values = surrogate.sample_metric_values(p, held_out, refs, rng_a, slots=3)
    assert set(values) >= {"delay", "energy"}
    for sampled in values.values():
        assert sampled.shape == (3, len(held_out))
        assert np.all(sampled > 0)
    weights = {"delay": 1.0, "energy": 1.0}
    scores = surrogate.score_samples(p, values, refs, weights=weights)
    expected = (1.0 * values["delay"] / refs["delay"]
                + 1.0 * values["energy"] / refs["energy"])
    assert np.allclose(scores, expected)

    # Means on the fake log-linear model match the weighted sum of metrics.
    means = surrogate.posterior_metric_means(held_out)
    score_means = (means["delay"] / refs["delay"]
                   + means["energy"] / refs["energy"])
    actual = []
    for candidate in held_out:
        index = candidates.index(candidate)
        x = index / 2.0
        actual.append(float(np.exp(0.5 * x) + np.exp(-0.25 * x)))
    assert np.allclose(score_means, actual, rtol=0.15, atol=0.1)

    # Re-weighting does not refit the metric surrogates.
    new_scores = surrogate.score_samples(
        p, values, refs, weights={"delay": 0.2, "energy": 3.0})
    assert surrogate.fit_count == 1
    assert np.allclose(
        new_scores, 0.2 * values["delay"] / refs["delay"]
        + 3.0 * values["energy"] / refs["energy"])
    assert not np.allclose(new_scores, scores)
    from dataclasses import replace

    reweighted = replace(p, weights={"delay": 0.2, "window": 0.0,
                                     "energy": 3.0, "area": 0.0,
                                     "um_per_bit": 0.0})
    assert surrogate.fit(reweighted, rows, refs, rows[0], pending=[]) is False
    assert surrogate.fit_count == 1


def routes_key(route):
    from dataclasses import fields

    return tuple(getattr(route, field.name) for field in fields(route))


def _controlled_async_run(p, tech, tmp_path, name, release_plan=None):
    from longhaul.optimize_io import CandidatesCsv

    condition = threading.Condition()
    blocked: dict[tuple, threading.Event] = {}
    flight = [0]
    finished = [False]
    order = []
    waves = []
    result = {}
    journal = CandidatesCsv(tmp_path / f"{name}.csv", p)
    plan = iter(release_plan) if release_plan is not None else None

    def key(route, limit):
        return (route.drive, route.width_factor, route.spacing_factor,
                route.shielded, round(float(limit), 9))

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        k = key(route, limit)
        event = threading.Event()
        with condition:
            assert k not in blocked, f"duplicate in-flight identity {k}"
            blocked[k] = event
            condition.notify_all()
        assert event.wait(10)
        return canned_result(route, limit, simulated=1)

    def on_row(row):
        with condition:
            order.append(row.identity)
            condition.notify_all()
        journal.write(row)

    def on_flight(count):
        with condition:
            flight[0] = count
            condition.notify_all()

    def on_wave(rows):
        with condition:
            waves.append([row.identity for row in rows])
            condition.notify_all()

    def worker_run():
        with Schedule(tech, jobs=2) as schedule:
            result["found"] = search(
                schedule, p, solve_fn=fake, on_row=on_row, on_flight=on_flight,
                on_wave=on_wave)
        with condition:
            finished[0] = True
            condition.notify_all()

    worker = threading.Thread(target=worker_run)
    worker.start()
    try:
        while True:
            with condition:
                deadline = time.monotonic() + 10
                while True:
                    if finished[0]:
                        break
                    if flight[0] > 0 and len(blocked) == flight[0]:
                        break
                    assert time.monotonic() < deadline, "controlled async run timed out"
                    condition.wait(0.01)
                if finished[0]:
                    break
                if plan is None:
                    chosen = min(blocked)
                else:
                    chosen = next(plan)
                    while chosen not in blocked and not finished[0]:
                        assert time.monotonic() < deadline, (
                            f"replay point {chosen!r} was never launched")
                        condition.wait(0.01)
                    if finished[0]:
                        break
                event = blocked.pop(chosen)
                before = len(order)
                event.set()
                while len(order) == before and not finished[0]:
                    assert time.monotonic() < deadline, "completion timed out"
                    condition.wait(0.01)
            time.sleep(0.02)
    finally:
        worker.join(10)
        journal.close()
    assert not worker.is_alive()
    return result["found"], order, waves, journal.rows


def test_async_journal_records_finish_order_and_replays_same_run(pdk, tmp_path):
    tech = _tech(pdk, tmp_path, workers=2)
    p = _problem(jobs=2)
    first, order1, waves1, rows1 = _controlled_async_run(
        p, tech, tmp_path, "first")
    ordered = sorted(rows1, key=lambda row: row.finish_order)
    replay_plan = [
        (row.route.drive, row.route.width_factor, row.route.spacing_factor,
         row.route.shielded, round(float(row.max_tran_ns), 9))
        for row in ordered
    ]
    second, order2, waves2, rows2 = _controlled_async_run(
        p, tech, tmp_path, "second", replay_plan)
    assert len(order1) == len(set(order1)) == 6
    assert order1 == order2
    assert waves1 == waves2
    assert [row.identity for row in first.rows] == order1
    assert [row.identity for row in second.rows] == order2
    assert [row.finish_order for row in rows1] == list(range(1, len(rows1) + 1))
    assert [row.finish_order for row in rows2] == list(range(1, len(rows2) + 1))
    assert [row.identity for row in rows1] == order1
    assert first.waves == len(waves1)
    assert first.refs == second.refs
    from longhaul.gui.state import candidate_row_from_json, candidate_row_to_json

    restored = candidate_row_from_json(candidate_row_to_json(rows1[-1]))
    assert restored.finish_order == len(rows1)
    import csv

    with (tmp_path / "first.csv").open() as handle:
        raw = list(csv.DictReader(handle))
    assert "finish_order" in raw[0]
    assert [int(row["finish_order"]) for row in raw] == list(
        range(1, len(rows1) + 1))


def _flat_problem(**kw):
    return _problem(
        free={"drive": [1, 2, 4],
              "width_factor": KnobRange(1.0, 3.0, 0.25),
              "spacing_factor": (1.0,), "shielded": (False,)},
        **kw)


def test_explore_fraction_share_is_honoured_over_a_run(pdk, tmp_path,
                                                      monkeypatch):
    import longhaul.batch_search as bs

    choices = []
    original_choose = bs._ExploreMix.choose

    def counting_choose(self):
        result = original_choose(self)
        choices.append(result)
        return result

    monkeypatch.setattr(bs._ExploreMix, "choose", counting_choose)
    p = _flat_problem(explore_fraction=0.25)
    tech = _tech(pdk, tmp_path, workers=2)

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None, **kw):
        return canned_result(route, limit, simulated=1)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.stopped == "exhausted"
    assert len(choices) > 10
    globals_count = sum(1 for choice in choices if choice is not None)
    assert globals_count == round(0.25 * len(choices))
    # Zero disables global picks entirely.
    choices.clear()
    p0 = _flat_problem(explore_fraction=0.0)
    with Schedule(tech, jobs=2) as schedule:
        search(schedule, p0, solve_fn=fake)
    assert choices and all(choice is None for choice in choices)


def test_explore_fraction_global_pick_can_lie_outside_the_trust_region(
        pdk, tmp_path):
    import longhaul.batch_search as bs
    from longhaul.optimize import CandidateRow

    p = _problem(
        free={"drive": [1], "width_factor": (1.0, 1.5, 2.0, 2.5, 3.0),
              "spacing_factor": (1.0,), "shielded": (False,)},
        explore_fraction=1.0)
    tech = _tech(pdk, tmp_path, workers=2)
    encoding = Encoding(p, tech)
    full = bs._grid_domain(encoding, p)

    def cand(width):
        return encoding.candidate({"drive": 1, "width_factor": width,
                                   "spacing_factor": 1.0, "shielded": False})

    incumbent = cand(1.0)
    rows = [CandidateRow(route=incumbent.route, status="met",
                         max_tran_ns=incumbent.max_tran_ns,
                         delay_late_s=1e-9)]
    refs = {"delay": 1e-9}
    surrogate = bs.MetricSurrogates(encoding)
    surrogate.fit(p, rows, refs, incumbent, [])
    blocked = set(full) - {cand(3.0)}
    # Maximin from the incumbent (encoded distance 1) must pick the far grid
    # end, which lies outside the trust region's half-side 0.25 box.
    chosen = bs._global_explore_candidate(
        encoding, p, type("Run", (), {"rows": rows, "refs": refs})(),
        surrogate, np.random.default_rng(3), blocked, full, "maximin")
    assert chosen == cand(3.0)
    distance = np.linalg.norm(encoding.encode(chosen)
                              - encoding.encode(incumbent))
    assert distance > 0.5 * 0.5
    # Whole-domain Thompson draws from outside the trust region too: with the
    # far point the only eligible candidate, it is selected.
    thompson = bs._global_explore_candidate(
        encoding, p, type("Run", (), {"rows": rows, "refs": refs})(),
        surrogate, np.random.default_rng(4), blocked, full, "thompson")
    assert thompson == cand(3.0)
    assert cand(3.0) not in bs._trust_region_candidates(
        encoding, encoding.candidate({"drive": 1, "width_factor": 1.0,
                                      "spacing_factor": 1.0,
                                      "shielded": False}), 0.5,
        np.random.default_rng(5), count=200)


def test_maximin_picks_the_farthest_unevaluated_point(pdk, tmp_path):
    import longhaul.batch_search as bs

    p = _problem(
        free={"drive": [1], "width_factor": (1.0, 1.5, 2.0, 2.5, 3.0),
              "spacing_factor": (1.0,), "shielded": (False,)})
    tech = _tech(pdk, tmp_path, workers=2)
    encoding = Encoding(p, tech)
    full = bs._grid_domain(encoding, p)

    def cand(width):
        return encoding.candidate({"drive": 1, "width_factor": width,
                                   "spacing_factor": 1.0, "shielded": False})

    evaluated = cand(1.0)
    blocked = {evaluated}
    picked = bs._maximin_candidate(
        encoding, p, np.random.default_rng(3), blocked, [evaluated], full)
    assert picked == cand(3.0)
    # A pending point at the far end moves the maximin pick to the middle.
    pending = cand(3.0)
    picked = bs._maximin_candidate(
        encoding, p, np.random.default_rng(3), blocked, [evaluated, pending],
        full)
    assert picked == cand(2.0)
    # Exact ties are resolved by the seeded RNG deterministically.
    tie_problem = _problem(
        free={"drive": [1], "width_factor": (1.0, 2.0, 3.0),
              "spacing_factor": (1.0,), "shielded": (False,)})
    tie_encoding = Encoding(tie_problem, tech)
    tie_domain = bs._grid_domain(tie_encoding, tie_problem)

    def tie_cand(width):
        return tie_encoding.candidate({"drive": 1, "width_factor": width,
                                       "spacing_factor": 1.0,
                                       "shielded": False})

    center = tie_cand(2.0)
    left_right = {tie_cand(1.0), tie_cand(3.0)}
    first_pick = bs._maximin_candidate(
        tie_encoding, tie_problem, np.random.default_rng(9), {center},
        [center], tie_domain)
    same_pick = bs._maximin_candidate(
        tie_encoding, tie_problem, np.random.default_rng(9), {center},
        [center], tie_domain)
    assert first_pick in left_right and first_pick == same_pick


def test_maximin_and_surrogate_ignore_out_of_domain_categorical_refs(
        pdk, tmp_path):
    import pytest

    import longhaul.batch_search as bs

    # Build an out-of-domain candidate with a categorical value (shielded=True)
    # that is absent from the narrowed problem's grid (shielded=(False,)).
    wide_problem = _problem(
        free={"drive": [1], "width_factor": (1.0, 2.0, 3.0),
              "spacing_factor": (1.0,), "shielded": (False, True)})
    narrow_problem = _problem(
        free={"drive": [1], "width_factor": (1.0, 2.0, 3.0),
              "spacing_factor": (1.0,), "shielded": (False,)})
    tech = _tech(pdk, tmp_path, workers=2)
    wide_enc = Encoding(wide_problem, tech)
    narrow_enc = Encoding(narrow_problem, tech)
    full = bs._grid_domain(narrow_enc, narrow_problem)

    out_of_domain = wide_enc.candidate(
        {"drive": 1, "width_factor": 2.0, "spacing_factor": 1.0,
         "shielded": True})
    in_domain_low = narrow_enc.candidate(
        {"drive": 1, "width_factor": 1.0, "spacing_factor": 1.0,
         "shielded": False})
    in_domain_high = narrow_enc.candidate(
        {"drive": 1, "width_factor": 3.0, "spacing_factor": 1.0,
         "shielded": False})

    with pytest.raises(ValueError, match="shielded value True is not in its grid"):
        narrow_enc.encode(out_of_domain)

    # With both an out-of-domain ref and an in-domain ref, maximin skips the
    # out-of-domain ref and picks the point farthest from the in-domain ref.
    picked = bs._maximin_candidate(
        narrow_enc, narrow_problem, np.random.default_rng(3),
        {in_domain_low, out_of_domain}, [out_of_domain, in_domain_low], full)
    assert picked == in_domain_high

    # With only out-of-domain refs, maximin falls back to a valid in-domain pick.
    picked_only_ood = bs._maximin_candidate(
        narrow_enc, narrow_problem, np.random.default_rng(3),
        {out_of_domain}, [out_of_domain], full)
    assert picked_only_ood in full

    # Global maximin exploration and surrogate fitting both ignore out-of-domain
    # rows, blocked identities, and pending identities.
    rows = [
        CandidateRow(route=in_domain_low.route, status="met",
                     max_tran_ns=in_domain_low.max_tran_ns, delay_late_s=1e-9),
        CandidateRow(route=out_of_domain.route, status="met",
                     max_tran_ns=out_of_domain.max_tran_ns, delay_late_s=0.8e-9),
    ]
    refs = {"delay": 1e-9}
    surrogate = bs.MetricSurrogates(narrow_enc)
    surrogate.fit(narrow_problem, rows, refs, in_domain_low, [out_of_domain])
    chosen = bs._global_explore_candidate(
        narrow_enc, narrow_problem, type("Run", (), {"rows": rows, "refs": refs})(),
        surrogate, np.random.default_rng(3), {in_domain_low, out_of_domain},
        full, "maximin")
    assert chosen == in_domain_high

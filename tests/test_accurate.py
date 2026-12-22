"""Accurate solve: the unreduced, fine-mesh variant and its comparison."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from helpers import canned_result, fake_tech

from longhaul import accurate
from longhaul.errors import Cancelled
from longhaul.model import default_route, end_spec, route_facts
from longhaul.ngspice import CancelToken
from longhaul.probe import ProbeResult


def _tech(pdk, **cfg_changes):
    cfg = replace(pdk.cfg, **cfg_changes)
    return SimpleNamespace(cfg=cfg, catalog=pdk.catalog, stack=pdk.stack)


def _route(pdk):
    return default_route(pdk.cfg, pdk.catalog, pdk.stack)


def _probe(n, delay_s, tran_s=1e-10):
    return ProbeResult(
        key=f"k{n}", n_stages=n, stage_length_um=100.0,
        delay_rise_s=delay_s, delay_fall_s=delay_s * 0.9,
        tran_rise_s=(tran_s,) * n, tran_fall_s=(tran_s,) * n,
        run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False)


def _met(route, n, delay_s, **changes):
    result = canned_result(route, 1.0, n_stages=n)
    return replace(result, probe=_probe(n, delay_s), **changes)


class _Solves:
    """A stub solve: returns `results` in order and records each tech's settings."""

    def __init__(self, *results):
        self.results = list(results)
        self.seen = []

    def __call__(self, tech, route, max_tran_ns, cancel=None, progress=None, sigma=None):
        self.seen.append((tech.cfg.reduce_algorithm, tech.cfg.mesh,
                          tech.cfg.accurate_mesh))
        return self.results.pop(0)


def _delta(row, i=0):
    delta = row.deltas[i]
    assert delta is not None
    return delta


def _no_simulate(*args, **kwargs):
    raise AssertionError("the same-N column must not be simulated")


def test_accurate_cfg_marks_fine_mesh_and_unreduces(pdk):
    cfg = replace(pdk.cfg, mesh=8.0, reduce_algorithm="ideal-cell", reduce_tau=2e-14)
    out = accurate.accurate_cfg(cfg)
    assert (out.reduce_algorithm, out.accurate_mesh, out.reduce_tau) == (
        "none", True, 2e-14)
    assert out.mesh == cfg.mesh
    assert out.max_stages == cfg.max_stages
    assert cfg.accurate_mesh is False


def test_is_already_accurate(pdk):
    assert not accurate.is_already_accurate(replace(pdk.cfg, reduce_algorithm="lump",
                                                    accurate_mesh=True))
    assert not accurate.is_already_accurate(replace(pdk.cfg, reduce_algorithm="none",
                                                    accurate_mesh=False))
    assert accurate.is_already_accurate(replace(pdk.cfg, reduce_algorithm="none",
                                                accurate_mesh=True))


def test_accurate_tech_second_solve_uses_unreduced_cfg(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    solves = _Solves(_met(route, 5, 1e-9), _met(route, 5, 1.1e-9))
    accurate.accurate_solve(tech, route, 1.0, solve_fn=solves, simulate_fn=_no_simulate)
    assert [(alg, accurate_mesh) for alg, _mesh, accurate_mesh in solves.seen] == [
        ("ideal-cell", False), ("none", True)]
    assert tech.cfg.reduce_algorithm == "ideal-cell"  # the original is untouched


def test_accurate_tech_snapshot_leaves_out_the_reducer(pdk, tmp_path):
    binary = tmp_path / "reducer"
    tech = _tech(pdk, reduce_algorithm="ideal-cell", reduce_binary=binary)
    tech.file_hashes = {str(binary.resolve()): "sha256:aa", "/pdk/cells.lib": "blake3:bb"}
    tech.cache_from = (tmp_path / "other-run" / "cache",)
    variant = accurate.accurate_tech(tech)
    assert variant.cache_from == tech.cache_from
    assert variant.file_hashes == {"/pdk/cells.lib": "blake3:bb"}
    assert len(tech.file_hashes) == 2  # the original keeps its snapshot


def test_same_n_has_two_columns_and_no_extra_simulation(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    cmp = accurate.accurate_solve(
        tech, route, 1.0, solve_fn=_Solves(_met(route, 5, 1e-9), _met(route, 5, 1.1e-9)),
        simulate_fn=_no_simulate)
    assert cmp.accurate_at_current_n is None
    assert [title for title, _ in cmp.columns()] == ["Current", "Accurate"]
    assert accurate.settings_line(cmp) == (
        "Current: ideal-cell, mesh auto · Accurate: none, mesh auto "
        "(>= 10 pieces/stage)")


def test_different_n_adds_current_n_column_with_restorer_end(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    current = _met(route, 5, 1e-9, polarity_fix="restorer")
    seen = {}

    def simulate(tech, route, n, cancel=None, end=None, max_tran_ns=None):
        seen.update(n=n, end=end, algorithm=tech.cfg.reduce_algorithm)
        return _probe(n, 1.2e-9)

    cmp = accurate.accurate_solve(tech, route, 1.0,
                                  solve_fn=_Solves(current, _met(route, 6, 1.1e-9)),
                                  simulate_fn=simulate)
    assert seen["n"] == 5 and seen["algorithm"] == "none"
    assert seen["end"].kind == "restorer"
    same_n = cmp.accurate_at_current_n
    assert same_n is not None and same_n.n_stages == 5 and same_n.status == "met"
    assert same_n.polarity_fix == "restorer"
    assert [title for title, _ in cmp.columns()] == ["Current", "Accurate", "Accurate @ N=5"]
    stages = next(row for row in cmp.rows() if row.name == "n_stages")
    assert stages.cells == ("5", "6", "5")
    assert [_delta(stages, i).abs_text for i in range(2)] == ["+1", "0"]


def test_same_n_rebuilds_facts_and_clears_search_only_fields(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    current = _met(route, 5, 1e-9, polarity_fix="restorer")
    end = end_spec(tech.cfg, tech.catalog, route, "restorer")
    stale_wire = tech.wire(route)
    old_facts = route_facts(tech.cfg, tech.pvt, tech.catalog, route, stale_wire,
                            end, 5, 9999.0)
    current = replace(
        current, facts=old_facts, best_n=7, best_worst_tran_s=3e-10,
        start_n=4, polarity_delay_even_s=5e-9, polarity_delay_restorer_s=6e-9)
    accurate_facts = route_facts(tech.cfg, tech.pvt, tech.catalog, route, stale_wire,
                                 end_spec(tech.cfg, tech.catalog, route), 6, 1100.0)

    def simulate(tech, route, n, cancel=None, end=None, max_tran_ns=None):
        return _probe(n, 1.2e-9, tran_s=2e-9)

    cmp = accurate.accurate_solve(
        tech, route, 1.0,
        solve_fn=_Solves(current, _met(route, 6, 1.1e-9, facts=accurate_facts)),
        simulate_fn=simulate)
    same_n = cmp.accurate_at_current_n
    assert same_n is not None and same_n.status == "cannot_meet"
    assert same_n.facts is not None and same_n.facts is not old_facts
    assert same_n.facts.drive_ohms == 1100.0
    assert same_n.facts.n_stages == 5 and same_n.facts.end_kind == "restorer"
    assert same_n.best_n == 5
    assert same_n.best_worst_tran_s == pytest.approx(2e-9)
    assert same_n.start_n == 1 and same_n.fast_seed is None
    assert same_n.polarity_delay_even_s is None
    assert same_n.polarity_delay_restorer_s is None
    assert same_n.warnings == () and same_n.failed == ()
    assert same_n.to_json()["facts"]["drive_ohms"] == 1100.0


def test_all_three_phases_share_and_close_the_selected_executor(pdk, monkeypatch):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)

    executor = Mock()
    monkeypatch.setattr(accurate, "run_executor", lambda tech: executor)
    calls = []
    results = [_met(route, 5, 1e-9), _met(route, 6, 1.1e-9)]

    def solve(tech, route, max_tran_ns, cancel=None, progress=None, sigma=None,
              executor=None):
        calls.append(("solve", executor))
        return results.pop(0)

    def simulate(tech, route, n, cancel=None, end=None, max_tran_ns=None,
                 executor=None):
        calls.append(("simulate", executor))
        return _probe(n, 1.2e-9)

    cmp = accurate.accurate_solve(tech, route, 1.0, solve_fn=solve,
                                  simulate_fn=simulate)
    assert cmp.accurate_at_current_n is not None
    assert calls == [("solve", executor), ("solve", executor), ("simulate", executor)]
    executor.close.assert_called_once_with()


def test_an_explicit_executor_is_used_and_left_open(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)

    executor = Mock()
    calls = []
    results = [_met(route, 5, 1e-9), _met(route, 5, 1.1e-9)]

    def solve(tech, route, max_tran_ns, cancel=None, progress=None, sigma=None,
              executor=None):
        calls.append(executor)
        return results.pop(0)

    cmp = accurate.accurate_solve(
        tech, route, 1.0, solve_fn=solve, simulate_fn=_no_simulate,
        executor=executor)
    assert cmp.accurate_at_current_n is None
    assert calls == [executor, executor]
    executor.close.assert_not_called()


def test_failed_side_still_compares(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    failed = canned_result(route, 1.0, status="failed")
    cmp = accurate.accurate_solve(tech, route, 1.0,
                                  solve_fn=_Solves(_met(route, 5, 1e-9), failed),
                                  simulate_fn=_no_simulate)
    assert cmp.accurate_at_current_n is None
    rows = {row.name: row for row in cmp.rows()}
    assert rows["status"].cells == ("met", "failed")
    assert rows["delay_rise_s"].cells[1] == "\u2014"
    assert rows["delay_rise_s"].deltas == (None,)


def test_cancel_raises(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    token = CancelToken()

    def solve(tech, route, max_tran_ns, cancel=None, progress=None, sigma=None):
        token.cancel()
        return _met(route, 5, 1e-9)

    with pytest.raises(Cancelled):
        accurate.accurate_solve(tech, route, 1.0, cancel=token, solve_fn=solve,
                                simulate_fn=_no_simulate)
    cancelled = replace(canned_result(route, 1.0, status="cancelled"), n_stages=None)
    with pytest.raises(Cancelled):
        accurate.accurate_solve(tech, route, 1.0,
                                solve_fn=_Solves(_met(route, 5, 1e-9), cancelled),
                                simulate_fn=_no_simulate)


def test_deltas_abs_rel_and_blanks(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    current = _met(route, 5, 100e-12)
    better = _met(route, 5, 110e-12)
    better = replace(better, probe=replace(better.probe, delay_fall_s=current.probe.delay_fall_s
                                           * 1.005))
    cmp = accurate.accurate_solve(tech, route, 1.0, solve_fn=_Solves(current, better),
                                  simulate_fn=_no_simulate)
    rows = {row.name: row for row in cmp.rows()}
    rise = _delta(rows["delay_rise_s"])
    assert (rise.abs_text, rise.rel_text) == ("+10.0 ps", "+10.0%")
    assert rise.abs_value == pytest.approx(10e-12) and rise.rel_pct == pytest.approx(10.0)
    assert rows["delay_rise_s"].bold
    fall = _delta(rows["delay_fall_s"])
    assert fall.rel_text == "+0.5%" and not rows["delay_fall_s"].bold
    assert rows["worst_tran_edge"].deltas == (None,)  # a text row
    assert rows["worst_tran_stage"].deltas == (None,)  # a stage index
    assert _delta(rows["worst_tran_s"]).abs_text == "0"
    assert rows["status"].deltas == (None,)
    # A zero current value has no relative change.
    output = rows["delay_rise_s"].output
    assert output is not None
    zero = accurate.delta_for(output, 0.0, 1e-12)
    assert zero is not None and zero.rel_text == "\u2014"
    tiny = accurate.delta_for(output, 1.0e-9, 0.9999e-9)
    assert tiny is not None and tiny.rel_text == "0.0%"  # never "-0.0%"
    # Headers are rows of their own, carrying the group's title.
    assert any(row.name == "" and row.label == "Timing" for row in cmp.rows())


def test_to_json_and_text_shapes(pdk):
    tech = _tech(pdk, reduce_algorithm="ideal-cell")
    route = _route(pdk)
    cmp = accurate.accurate_solve(
        tech, route, 1.0, solve_fn=_Solves(_met(route, 5, 100e-12), _met(route, 5, 110e-12)),
        simulate_fn=_no_simulate)
    doc = json.loads(json.dumps(cmp.to_json()))
    assert set(doc) >= {"current", "accurate", "accurate_at_current_n", "settings", "rows"}
    assert doc["settings"]["accurate"] == {
        "algorithm": "none", "mesh": "auto", "min_mesh_pieces": 10}
    rise = next(row for row in doc["rows"] if row["name"] == "delay_rise_s")
    assert rise["values"] == [pytest.approx(100e-12), pytest.approx(110e-12)]
    (delta,) = rise["deltas"]
    assert delta["vs"] == "accurate"
    assert delta["delta_abs"] == pytest.approx(10e-12)
    assert delta["delta_rel_pct"] == pytest.approx(10.0)
    text = cmp.text()
    assert text.splitlines()[0] == accurate.settings_line(cmp)
    assert "Δ abs" in text and "Δ rel" in text and "+10.0%" in text


@pytest.mark.slow
def test_accurate_solve_demo_runs_unreduced_fine_mesh(tech):
    route = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=1000.0)
    cmp = accurate.accurate_solve(tech, route, 0.5)
    assert cmp.current.status == "met" and cmp.accurate.status == "met"
    accurate_settings, current_settings = cmp.accurate.settings, cmp.current.settings
    assert accurate_settings is not None and current_settings is not None
    assert accurate_settings["reduce"]["algorithm"] == "none"
    assert current_settings["reduce"]["algorithm"] == tech.cfg.reduce_algorithm != "none"
    assert accurate_settings["accurate_mesh"] is True
    assert current_settings["accurate_mesh"] is False
    assert accurate_settings["mesh"] == tech.cfg.mesh
    # The accurate probes are new ones, and the deck includes the unreduced extraction.
    current_keys = {p["key"] for p in cmp.current.probe_keys}
    assert not current_keys & {p["key"] for p in cmp.accurate.probe_keys}
    assert cmp.accurate.probe is not None
    deck = (cmp.accurate.probe.run_dir / "cycle.sp").read_text()
    assert "lpe_reduced" not in deck and "/lpe/sg13cmos5l_" in deck
    assert "10 mesh pieces per stage" in " ".join(deck.split())
    assert "at least 10 pieces per stage (accurate)" in " ".join(deck.split())
    rise = next(row for row in cmp.rows() if row.name == "delay_rise_s")
    assert _delta(rise).rel_pct is not None

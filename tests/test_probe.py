import dataclasses
import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import fake_tech, orient_cycle_values, patch_runner, route

from longhaul import probe
from longhaul.cache import probe_key, run_settings
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import FarmStats, LocalExecutor, ProbeOutcome
from longhaul.model import default_route, end_spec
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.probe import ProbeResult, simulate
from longhaul.solve import solve


def test_wave_rows_keep_every_column(tmp_path):
    from longhaul.probe import _decimate_waveforms, _wave_rows

    full = tmp_path / "cycle_wave_full.dat"
    rows = ["time v(in) v(b) v(s) v(e)"]
    rows += [f"{i * 1e-12:.6e} {i}.0 {i + 1}.0 {i + 2}.0 {i + 3}.0" for i in range(10)]
    full.write_text("\n".join(rows) + "\n")
    parsed = _wave_rows(full)
    assert parsed is not None
    assert all(len(row) == 5 for row in parsed)
    _decimate_waveforms(tmp_path)
    assert not full.exists()
    published = (tmp_path / "cycle_wave.dat").read_text().splitlines()
    body = [line for line in published if line[0].isdigit()]
    assert all(len(line.split()) == 5 for line in body)
    assert float(body[0].split()[0]) == pytest.approx(0.0)
    assert float(body[-1].split()[0]) == pytest.approx(9e-12)


def good_runner(calls=None, waves=True):
    def run(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        if calls is not None:
            calls.append(deck.edge)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        if waves:
            rows = ["time v(in) v(x)"]
            rows += [f"{i * 1e-12:.6e} 0.0 {i * 1e-3:.6e}" for i in range(5000)]
            (workdir / f"{deck.edge}_wave_full.dat").write_text("\n".join(rows) + "\n")
        return deck, RunOutput(_cycle_values(deck), "ok", 0.1, runs=1)
    return run


def failing_runner(make_deck, workdir, cancel, retries=3):
    deck = make_deck(None)
    (workdir / f"{deck.edge}.log").write_text("boom")
    raise SimulationFailed("measurement missing", [workdir / f"{deck.edge}.log"])


def _prebuilt_tech(pdk, tmp_path):
    """A tool-free Tech whose cell netlists come from a writable demo copy."""
    import shutil

    from conftest import CONFIG
    from helpers import FakeWireRCBackend, FixedTransientBackend

    from longhaul.cache import input_file_hashes
    from longhaul.tech import Tech

    prebuilt = tmp_path / "prebuilt"
    shutil.copytree(CONFIG.parent / "ihp-sg13cmos5l/lpe", prebuilt)
    cfg = replace(pdk.cfg, lpe_prebuilt=(prebuilt,))
    tech = Tech(cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules,
                input_file_hashes(cfg), "ngspice-test", "magic-test",
                tmp_path / "cache", 2, FakeWireRCBackend(), FixedTransientBackend())
    tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
    return tech, prebuilt / "sg13cmos5l_buf_4.spice"


def test_a_changed_prebuilt_source_is_not_served_or_published(pdk, tmp_path, monkeypatch):
    tech, source = _prebuilt_tech(pdk, tmp_path)
    r = route(pdk, length_um=2000.0)
    runner = good_runner()
    patch_runner(monkeypatch, tech, runner)
    first = simulate(tech, r, 2)
    assert not first.cached
    probes = tech.cache_dir / "probes"
    published = {p.name for p in probes.iterdir() if not p.name.startswith(".")}

    original = source.read_text()
    source.write_text(original.replace("C3 VDD X 0.76927f", "C3 VDD X 500f"))
    with pytest.raises(ConfigError, match=source.name):
        simulate(tech, r, 2)  # an open run does not serve the earlier identity

    # A change while the decks run leaves no new probe published.
    tech.begin_run()

    def changing(make_deck, workdir, cancel, retries=3):
        deck, out = runner(make_deck, workdir, cancel, retries)
        source.write_text(original + "\n* changed mid run\n")
        return deck, out

    patch_runner(monkeypatch, tech, changing)
    with pytest.raises(ConfigError, match=source.name):
        simulate(tech, r, 2)
    assert {p.name for p in probes.iterdir() if not p.name.startswith(".")} == published


def test_probe_result_json_roundtrip():
    p = ProbeResult("k", 2, 100.0, 1e-9, 2e-9, (1e-10, 3e-10), (2e-10, 5e-10),
                    Path("/x"), 0.5, 2, False)
    d = p.to_json()
    assert "run_dir" not in d and "cached" not in d
    assert d["tran_rise_s"] == [1e-10, 3e-10]
    q = ProbeResult.from_json({**d, "extra": 1}, Path("/y"))
    assert q == dataclasses.replace(p, run_dir=Path("/y"), cached=True)
    assert p.worst_tran_s() == 5e-10


def test_a_0_2_0_probe_on_disk_is_a_miss_not_a_crash(tmp_path):
    # A published directory from before addendum 1 lacks the energy and end
    # fields. `_read_cached` must treat it as a miss (None), never raise.
    old = {
        "key": "k", "n_stages": 2, "stage_length_um": 100.0,
        "delay_rise_s": 1e-9, "delay_fall_s": 2e-9,
        "tran_rise_s": [1e-10], "tran_fall_s": [2e-10],
        "seconds": 0.5, "ngspice_runs": 2,
    }
    (tmp_path / "result.json").write_text(json.dumps(old))
    assert probe._read_cached(tmp_path) is None


@pytest.mark.parametrize("name", [
    "end_kind", "end_cell", "end_fanout", "energy_rise_j", "energy_fall_j",
    "i_init_rise_a", "i_init_fall_a", "tran_step_ps", "infeasible",
    "stage_delay_rise_s", "stage_delay_fall_s",
    "stage_sigma_rise_early_s", "stage_sigma_rise_late_s",
    "stage_sigma_fall_early_s", "stage_sigma_fall_late_s",
    "stage_ir_out_rise_v", "stage_ir_out_fall_v",
])
def test_from_json_requires_every_new_field(name):
    # A record written by an older version must be a miss, never a crash-free
    # result with silently missing energy.
    p = ProbeResult("k", 2, 100.0, 1e-9, 2e-9, (1e-10, 3e-10), (2e-10, 5e-10),
                    Path("/x"), 0.5, 2, False)
    d = p.to_json()
    d.pop(name)
    with pytest.raises(KeyError):
        ProbeResult.from_json(d, Path("/y"))


def _cycle_values(deck, *, infeasible=False, q_rise=2e-13, q_fall=1.8e-13, i_init=1e-6):
    """Canned cycle-deck measurements: crossings inside each edge's window."""
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None and deck.end.kind == "restorer"
                                 else 0)
    values = {"q_rise": q_rise, "q_fall": q_fall, "i_init": i_init}
    has_input_band = any(m.name.startswith("inlo_") for m in deck.measures)
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        if has_input_band:
            values[f"inlo_{edge}"] = base + 35e-12
            values[f"inhi_{edge}"] = base + 65e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.08 - (0.010 if edge == "rise" else 0.020) * k
            values[f"irg_{k}_{edge}"] = (0.005 if edge == "rise" else 0.004) * k
    orient_cycle_values(deck, values)
    if infeasible:
        del values[f"at{measured}_fall"]
    return values


def cycle_runner(calls=None, decks=None, **values_changes):
    def run(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        if calls is not None:
            calls.append(deck.edge)
        if decks is not None:
            decks.append(deck)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        rows = ["time v(in) v(x) v(s) v(e) v(s2) v(e2)"]
        rows += [f"{i * 1e-12:.6e} 0.0 0.0 0.0 0.0 0.0 0.0" for i in range(100)]
        (workdir / f"{deck.edge}_wave_full.dat").write_text("\n".join(rows) + "\n")
        return deck, RunOutput(_cycle_values(deck, **values_changes), "ok", 0.1, runs=1)

    return run


def _active_route(pdk):
    from longhaul.sides import SideRoutes

    return route(pdk, length_um=2000.0, sides=SideRoutes(period_ns=5.0))


def test_active_probe_runs_one_cycle_deck_and_measures_both_edges(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    calls: list[str] = []
    decks = []
    patch_runner(monkeypatch, tech, cycle_runner(calls, decks))

    result = simulate(tech, _active_route(pdk), 2)

    assert calls == ["cycle"]
    assert result.infeasible is None
    assert result.delay_rise_s == pytest.approx(160e-12, rel=1e-9, abs=0.0)
    assert result.delay_fall_s == pytest.approx(160e-12, rel=1e-9, abs=0.0)
    assert result.tran_rise_s == pytest.approx(
        (16e-12 / decks[0].derate,) * 2, rel=1e-9, abs=0.0)
    assert result.stage_delay_rise_s == pytest.approx((80e-12, 80e-12), rel=1e-9, abs=0.0)
    assert result.stage_delay_fall_s == pytest.approx((80e-12, 80e-12), rel=1e-9, abs=0.0)
    assert result.i_init_rise_a == result.i_init_fall_a == 1e-6
    assert result.tran_step_ps == decks[0].tran_step_ps
    assert result.ngspice_runs == 1


def test_active_energy_is_the_victim_rail_with_leakage(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, cycle_runner())

    result = simulate(tech, _active_route(pdk), 2)

    # No leakage subtraction: the whole window's victim charge, times VDD.
    assert result.energy_rise_j == pytest.approx(
        tech.pvt.voltage * 2e-13, rel=1e-9, abs=0.0)
    assert result.energy_fall_j == pytest.approx(
        tech.pvt.voltage * 1.8e-13, rel=1e-9, abs=0.0)


def test_a_boosted_probe_uses_the_applied_supply_and_warns(
        pdk, tmp_path, monkeypatch, caplog):
    import logging

    from longhaul.model import applied_vdd

    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, cycle_runner())
    boosted = replace(_active_route(pdk), vdd_boost_pct=6.0)
    applied = applied_vdd(tech.pvt.voltage, 6.0)

    with caplog.at_level(logging.WARNING, logger="longhaul.probe"):
        result = simulate(tech, boosted, 2)

    # Energy and IR drops are reckoned at the applied supply, not the
    # Liberty voltage the canned measurements were written around.
    assert result.energy_rise_j == pytest.approx(applied * 2e-13, rel=1e-9, abs=0.0)
    assert result.energy_fall_j == pytest.approx(applied * 1.8e-13, rel=1e-9, abs=0.0)
    # Stage 1 rise: vp - vg = (1.08 - 0.010) - 0.005 = 1.065 V in the canned values.
    assert result.stage_ir_out_rise_v[0] == pytest.approx(applied - 1.065,
                                                          rel=1e-9, abs=0.0)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert warnings == []


def test_an_unboosted_probe_logs_no_warning(
        pdk, tmp_path, monkeypatch, caplog):
    import logging

    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, cycle_runner())
    with caplog.at_level(logging.WARNING, logger="longhaul.probe"):
        simulate(tech, _active_route(pdk), 2)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_probe_job_pins_the_explicit_run_during_deck_build(
        pdk, tmp_path, monkeypatch):
    from longhaul.probe import probe_job
    from longhaul.run_dir import RunPaths, current_run_paths, reset_run_paths

    tech = fake_tech(pdk, tmp_path)
    explicit = RunPaths(root=tmp_path / "explicit", run_id="pinned-run")
    tech.run = explicit
    seen = []
    original = tech.transient_backend.build_deck

    def spy(*args, **kwargs):
        seen.append(current_run_paths())
        return original(*args, **kwargs)

    monkeypatch.setattr(tech.transient_backend, "build_deck", spy)
    reset_run_paths()
    try:
        job = probe_job(tech, _active_route(pdk), 2)
        job.make_deck("cycle", None)
        ambient_after = current_run_paths()
    finally:
        reset_run_paths()
    assert seen and all(s is explicit for s in seen)
    assert ambient_after is not explicit


def test_active_window_charge_may_be_negative(pdk, tmp_path, monkeypatch):
    # Coupled charge returned to the victim rail is physical, not a failure.
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, cycle_runner(q_fall=-1.2e-12))

    result = simulate(tech, _active_route(pdk), 2)

    assert result.energy_fall_j == pytest.approx(
        tech.pvt.voltage * -1.2e-12, rel=1e-9, abs=0.0)
    assert simulate(tech, _active_route(pdk), 2).cached  # the record validates


def test_an_infeasible_probe_is_cached_and_round_trips(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    calls: list[str] = []
    patch_runner(monkeypatch, tech, cycle_runner(calls, infeasible=True))

    first = simulate(tech, _active_route(pdk), 2)
    second = simulate(tech, _active_route(pdk), 2)

    assert calls == ["cycle"]  # the second simulate is a cache hit
    assert second.cached
    assert first.infeasible is not None
    assert "fall" in first.infeasible
    assert first.delay_rise_s == 0.0 and first.delay_fall_s == 0.0
    assert first.tran_rise_s == () and first.tran_fall_s == ()
    assert first.stage_delay_rise_s == () and first.stage_sigma_rise_early_s == ()
    assert first.energy_rise_j is None and first.energy_fall_j is None
    assert first.i_init_rise_a == first.i_init_fall_a == 1e-6
    assert first.worst_tran_s() == math.inf
    assert second.infeasible == first.infeasible


def test_infeasible_shape_is_validated():
    from longhaul.probe import ProbeResult as PR

    good = PR("k", 2, 100.0, 0.0, 0.0, (), (), Path("/x"), 0.5, 1, False,
              infeasible="rise-input window: stage 1 end does not reach the "
                         "delay target by 2.6 ns",
              i_init_rise_a=1e-6, i_init_fall_a=1e-6)
    PR.from_json(good.to_json(), Path("/y"))  # the exact shape round-trips
    bad = dataclasses.replace(good, delay_rise_s=1e-9)
    with pytest.raises(ValueError, match="infeasible"):
        PR.from_json(bad.to_json(), Path("/y"))


@pytest.mark.parametrize("corruption", [
    "key", "stages", "end_kind", "empty_transitions", "negative_slew",
    "nonfinite_delay", "overflowing_transition", "short_stage_delays", "wrong_fanout",
])
def test_inconsistent_result_json_is_a_cache_miss(pdk, tmp_path, monkeypatch,
                                                  corruption):
    tech = fake_tech(pdk, tmp_path)
    calls = []
    patch_runner(monkeypatch, tech, good_runner(calls))
    r = route(pdk, length_um=2000.0)
    first = simulate(tech, r, 2)
    path = first.run_dir / "result.json"
    record = json.loads(path.read_text())
    if corruption == "key":
        record["key"] = "someone-else"
    elif corruption == "stages":
        record["n_stages"] = 999
    elif corruption == "end_kind":
        record["end_kind"] = "open"
    elif corruption == "empty_transitions":
        record["tran_rise_s"] = []
    elif corruption == "negative_slew":
        record["tran_rise_s"][0] = -1e-10
    elif corruption == "nonfinite_delay":
        record["delay_rise_s"] = float("nan")
    elif corruption == "overflowing_transition":
        record["tran_rise_s"][0] = 10 ** 500
    elif corruption == "short_stage_delays":
        record["stage_delay_rise_s"] = []
    else:
        record["end_fanout"] = 3
    path.write_text(json.dumps(record))

    calls.clear()
    again = simulate(tech, r, 2)
    assert not again.cached
    assert calls == ["cycle"]
    assert again.key == first.key and again.run_dir == first.run_dir
    # The recomputed record replaced the corrupt one in place.
    assert json.loads(path.read_text())["delay_rise_s"] == first.delay_rise_s
    assert not list((tech.cache_dir / "probes").glob(".staging-*"))


def test_concurrent_repairs_keep_the_first_valid_publication(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner(waves=False))
    r = route(pdk)
    first = simulate(tech, r, 1)
    final = first.run_dir / "result.json"
    final.write_text("{}")

    both_staged = threading.Barrier(2)
    choose_first = threading.Lock()
    first_quarantine = threading.Event()
    second_quarantine = threading.Event()
    first_published = threading.Event()
    real_write, real_move = probe._write_synced, probe._move_to_failed

    def write(path, text):
        real_write(path, text)
        both_staged.wait(timeout=5)

    def move(src, probes, name):
        with choose_first:
            first_attempt = not first_quarantine.is_set()
            first_quarantine.set()
        if first_attempt:
            second_quarantine.wait(0.5)
        else:
            second_quarantine.set()
            assert first_published.wait(5)
        return real_move(src, probes, name)

    def repair():
        simulate(tech, r, 1)
        first_published.set()

    # Start publication with both repairs ready. If both classify the corrupt
    # record at once, pause the second until the first publishes its replacement.
    monkeypatch.setattr(probe, "_write_synced", write)
    monkeypatch.setattr(probe, "_move_to_failed", move)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(repair) for _ in range(2)]
        for outcome in outcomes:
            outcome.result(timeout=10)

    quarantined = list((first.run_dir.parent / "failed").glob("*/result.json"))
    assert [json.loads(path.read_text()) for path in quarantined] == [{}]
    assert len((tmp_path / "probes.jsonl").read_text().splitlines()) == 2
    assert simulate(tech, r, 1).cached


@pytest.mark.parametrize("kind", ["open", "end_load", "restorer"])
def test_a_well_formed_record_still_loads(pdk, tmp_path, monkeypatch, kind):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, family="inv" if kind == "restorer" else "buf")
    if kind == "open":
        r = replace(r, end_load=False)
    end = end_spec(pdk.cfg, pdk.catalog, r, "restorer") if kind == "restorer" else None
    first = simulate(tech, r, 2, end=end)
    assert first.end_kind == kind
    patch_runner(monkeypatch, tech, lambda *a, **k: pytest.fail("ran"))
    again = simulate(tech, r, 2, end=end)
    assert again.cached and again.end_kind == kind


def test_simulate_computes_publishes_and_caches(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    calls = []
    patch_runner(monkeypatch, tech, good_runner(calls))
    r = route(pdk, length_um=2000.0)
    p = simulate(tech, r, 2)
    key = probe_key(tech, r, 2)
    assert calls == ["cycle"]
    assert not p.cached and p.key == key and p.run_dir == tmp_path / "probes" / key
    assert p.ngspice_runs == 1 and p.stage_length_um == 1000.0
    assert p.delay_rise_s == pytest.approx(160e-12) and p.delay_fall_s == pytest.approx(160e-12)
    assert p.tran_rise_s == pytest.approx((16e-12 / tech.th.slew_derate,) * 2)
    assert len(p.tran_fall_s) == 2
    assert (p.run_dir / "cycle.sp").exists() and (p.run_dir / "cycle.log").exists()
    rec = json.loads((p.run_dir / "result.json").read_text())
    assert rec["route"] == dataclasses.asdict(r) and "timestamp" in rec
    assert rec["settings"] == run_settings(tech)
    lines = (tmp_path / "probes.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["key"] == key
    assert json.loads(lines[0])["settings"] == run_settings(tech)
    assert not list((tmp_path / "probes").glob(".staging-*"))

    patch_runner(monkeypatch, tech, lambda *a, **k: pytest.fail("ran"))
    again = simulate(tech, r, 2)
    assert again.cached and again.delay_rise_s == p.delay_rise_s
    assert again.tran_fall_s == p.tran_fall_s
    assert len((tmp_path / "probes.jsonl").read_text().splitlines()) == 1


def test_simulate_runs_decks_inside_the_run_client_slot(pdk, tmp_path, monkeypatch):
    from longhaul.compute import LOCAL, ComputeBudget

    tech, _source = _prebuilt_tech(pdk, tmp_path)
    budget = ComputeBudget(local=4)
    client = budget.client("study", interactive=False)
    tech.compute = budget
    tech.compute_client = client
    entered: list[str] = []
    held_seen: list[int] = []
    base = good_runner()

    def runner(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        entered.append(deck.edge)
        held_seen.append(client.held(LOCAL))
        return base(make_deck, workdir, cancel, retries)

    patch_runner(monkeypatch, tech, runner)
    result = simulate(tech, route(pdk, length_um=2000.0), 2)

    assert not result.cached
    assert entered == ["cycle"] and held_seen == [1]
    assert client.held(LOCAL) == 0


def test_the_first_stage_starts_from_max_tran(pdk, tmp_path, monkeypatch):
    from longhaul.deck import QUIET_S, max_tran_ramp_seconds

    tech = fake_tech(pdk, tmp_path)
    texts = []
    base = good_runner()

    def runner(make_deck, workdir, cancel, retries=3):
        texts.append(make_deck(None).text)
        return base(make_deck, workdir, cancel, retries)

    patch_runner(monkeypatch, tech, runner)
    r = route(pdk, length_um=2000.0)
    first = simulate(tech, r, 2, max_tran_ns=0.25)
    ramp = max_tran_ramp_seconds(pdk.th, "rise", 0.25)
    assert any(f"{QUIET_S + ramp:.12g}" in text for text in texts)
    # The limit is part of the probe: another limit is another probe.
    other = simulate(tech, r, 2, max_tran_ns=0.5)
    assert other.key != first.key


def test_without_a_limit_the_stimulus_is_the_config_predriver_ramp(
        pdk, tmp_path, monkeypatch):
    from longhaul.deck import QUIET_S

    tech = fake_tech(pdk, tmp_path)
    texts = []
    base = good_runner()

    def runner(make_deck, workdir, cancel, retries=3):
        texts.append(make_deck(None).text)
        return base(make_deck, workdir, cancel, retries)

    patch_runner(monkeypatch, tech, runner)
    r = route(pdk, length_um=2000.0)
    first = simulate(tech, r, 2)
    ramp = pdk.cfg.stimulus_ramp_ns * 1e-9
    assert any(f"{QUIET_S + ramp:.12g}" in text for text in texts)
    assert any("VIN pre 0 PWL(" in text and "XP in pre vdd 0 " in text for text in texts)
    other = simulate(tech, r, 2, max_tran_ns=0.25)
    assert other.key != first.key


def test_the_probe_carries_its_stage_delays(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    p = simulate(tech, route(pdk, length_um=2000.0), 3)
    assert p.stage_delay_rise_s == pytest.approx((80e-12,) * 3)
    assert p.stage_delay_fall_s == pytest.approx((80e-12,) * 3)
    rec = json.loads((p.run_dir / "result.json").read_text())
    assert rec["stage_delay_rise_s"] == pytest.approx([80e-12] * 3)
    line = json.loads((tmp_path / "probes.jsonl").read_text().splitlines()[0])
    assert line["stage_delay_fall_s"] == pytest.approx([80e-12] * 3)
    patch_runner(monkeypatch, tech, lambda *a, **k: pytest.fail("ran"))
    again = simulate(tech, route(pdk, length_um=2000.0), 3)
    assert again.cached and again.stage_delay_rise_s == pytest.approx((80e-12,) * 3)
    assert again.stage_delay_fall_s == pytest.approx((80e-12,) * 3)


def test_a_missing_crossing_publishes_infeasible(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    base = good_runner()

    def runner(make_deck, workdir, cancel, retries=3):
        deck, out = base(make_deck, workdir, cancel, retries)
        values = {k: v for k, v in out.values.items() if k != "at2_rise"}
        return deck, replace(out, values=values)

    patch_runner(monkeypatch, tech, runner)
    result = simulate(tech, route(pdk), 3)
    assert result.infeasible is not None and "rise" in result.infeasible
    assert (tmp_path / "probes.jsonl").exists()  # published like any other probe


def test_failed_probe_not_published(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, failing_runner)
    with pytest.raises(SimulationFailed, match="cycle-input deck: measurement missing") as exc:
        simulate(tech, route(pdk), 1)
    probes = tmp_path / "probes"
    assert [d.name for d in probes.iterdir()] == ["failed"]
    failed = list((probes / "failed").iterdir())
    assert len(failed) == 1
    assert [p.name for p in exc.value.log_paths] == ["cycle.log"]
    assert all(p.parent == failed[0] for p in exc.value.log_paths)
    assert not (tmp_path / "probes.jsonl").exists()


@pytest.mark.parametrize("content", ["{not json", "{}", None])
def test_unreadable_result_is_a_cache_miss(pdk, tmp_path, monkeypatch, content):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk)
    first = simulate(tech, r, 1)
    result = first.run_dir / "result.json"
    if content is None:
        result.unlink()
    else:
        result.write_text(content)
    again = simulate(tech, r, 1)
    assert not again.cached and again.run_dir == first.run_dir
    assert json.loads(result.read_text())["key"] == first.key
    assert len((tmp_path / "probes.jsonl").read_text().splitlines()) == 2
    assert len(list((tmp_path / "probes" / "failed").iterdir())) == 1
    assert simulate(tech, r, 1).cached


def test_result_json_is_fsynced_before_publish(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    events = []
    real_fsync, real_publish = os.fsync, probe.publish_atomic

    def fsync(fd):
        events.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
        real_fsync(fd)

    def publish(staging, final):
        events.append(("publish", str(staging)))
        return real_publish(staging, final)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(probe, "publish_atomic", publish)
    simulate(tech, route(pdk), 1)
    synced = [i for i, e in enumerate(events) if e[0] == "fsync" and e[1].endswith("result.json")]
    published = [i for i, e in enumerate(events) if e[0] == "publish"]
    assert synced and published and synced[0] < published[0]


def test_cancel_removes_staging(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    token = CancelToken()

    def blocking(make_deck, workdir, cancel, retries=3):
        while not cancel.cancelled:
            threading.Event().wait(0.01)
        raise Cancelled("cancelled")

    patch_runner(monkeypatch, tech, blocking)
    threading.Timer(0.1, token.cancel).start()
    with pytest.raises(Cancelled):
        simulate(tech, route(pdk), 1, token)
    assert not list((tmp_path / "probes").glob(".staging-*"))
    assert not (tmp_path / "probes" / "failed").exists() or \
        not list((tmp_path / "probes" / "failed").iterdir())


def test_probe_preparation_receives_the_cancellation_token(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    token = CancelToken()

    def extract(cells, cancel=None):
        assert cancel is token
        token.cancel()
        return {}

    def wire(*args, **kwargs):
        pytest.fail("wire extraction started after cancellation")

    tech.cell_netlists = extract
    tech.wire = wire
    with pytest.raises(Cancelled):
        simulate(tech, route(pdk), 1, token)


def test_losing_publish_race_appends_nothing(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    monkeypatch.setattr(probe, "publish_atomic", lambda staging, final: (
        __import__("shutil").rmtree(staging), False)[1])
    p = simulate(tech, route(pdk), 1)
    assert not p.cached and p.run_dir == tmp_path / "probes" / p.key
    assert not (tmp_path / "probes.jsonl").exists()
    assert not list((tmp_path / "probes").glob(".staging-*"))


@pytest.mark.slow
def test_probe_runs_the_cycle_deck_and_caches(tech, tmp_path):
    # mesh=1e6: asserts are bounds/cache behavior, not wire accuracy. Its own
    # cache: other tests on the session tech solve this same 2 mm route and
    # could have cached N=2 already.
    tech = replace(tech, cfg=replace(tech.cfg, mesh=1e6), cache_dir=tmp_path / "cache")
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=2000.0)
    p = simulate(tech, r, 2)
    assert not p.cached and p.ngspice_runs >= 1 and len(p.tran_rise_s) == len(p.tran_fall_s) == 2
    assert 0 < p.delay_rise_s < 5e-9 and 0 < p.delay_fall_s < 5e-9
    assert (p.run_dir / "cycle.sp").exists() and (p.run_dir / "cycle.log").exists()
    again = simulate(tech, r, 2)
    assert again.cached and again.delay_rise_s == p.delay_rise_s


# --- Task 10: energy assembly, decimation and the end structure ----------------


def exact(value):
    """pytest.approx with no absolute floor: the default abs=1e-12 would swamp
    femtojoule and picosecond values."""
    return pytest.approx(value, rel=1e-9, abs=0.0)


def test_energy_is_the_window_charge_times_vdd(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    p = simulate(tech, route(pdk), 1)
    vdd = pdk.pvt.voltage
    # No leakage subtraction: each window's charge times VDD, leakage included.
    assert p.energy_rise_j == exact(vdd * 2e-13)
    assert p.energy_fall_j == exact(vdd * 1.8e-13)
    assert p.i_init_rise_a == 1e-6 and p.i_init_fall_a == 1e-6
    assert p.end_kind == "end_load" and p.end_cell == "sg13cmos5l_buf_4"
    assert p.tran_step_ps is not None


def test_a_nonfinite_charge_fails_the_probe(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)

    def bad(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.log").write_text("ok")
        values = _cycle_values(deck, q_rise=math.inf)
        return deck, RunOutput(values, "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, bad)
    with pytest.raises(SimulationFailed, match="q_rise"):
        simulate(tech, route(pdk), 1)
    assert list((tmp_path / "probes" / "failed").iterdir())


def test_a_charge_near_zero_is_accepted(pdk, tmp_path, monkeypatch):
    # An inverter at N=1 has a body-diode current that cancels the supply charge,
    # so q_route is about zero. That is physical, not a failure.
    tech = fake_tech(pdk, tmp_path)

    def near_zero(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.log").write_text("ok")
        values = _cycle_values(deck, q_rise=-2.21e-15)
        return deck, RunOutput(values, "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, near_zero)
    p = simulate(tech, route(pdk), 1)
    assert p.energy_rise_j is not None


def test_a_nonfinite_leakage_fails_the_probe(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)

    def bad(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.log").write_text("ok")
        values = _cycle_values(deck, i_init=math.inf)
        return deck, RunOutput(values, "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, bad)
    with pytest.raises(SimulationFailed, match="i_init"):
        simulate(tech, route(pdk), 1)


def test_waveforms_are_decimated_and_the_full_file_removed(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    p = simulate(tech, route(pdk), 1)
    lines = (p.run_dir / "cycle_wave.dat").read_text().splitlines()
    assert lines[0] == "time v(in) v(x)"
    rows = lines[1:]
    assert len(rows) == probe.MAX_WAVE_POINTS
    assert not (p.run_dir / "cycle_wave_full.dat").exists()
    # The first and last samples survive the decimation.
    first = [float(x) for x in rows[0].split()]
    assert first[0] == 0.0


def test_short_waveforms_are_kept_whole(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)

    def short(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.log").write_text("ok")
        rows = ["time v(in) v(x)"] + [f"{i:.6e} 0.0 0.0" for i in range(3)]
        (workdir / f"{deck.edge}_wave_full.dat").write_text("\n".join(rows) + "\n")
        return deck, RunOutput(_cycle_values(deck), "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, short)
    p = simulate(tech, route(pdk), 1)
    lines = (p.run_dir / "cycle_wave.dat").read_text().splitlines()
    assert lines == ["time v(in) v(x)"] + [f"{i:.6e} 0.0 0.0" for i in range(3)]


def test_a_missing_waveform_is_not_a_failure(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner(waves=False))
    p = simulate(tech, route(pdk), 1)
    assert not p.cached
    assert not (p.run_dir / "cycle_wave.dat").exists()
    assert not (p.run_dir / "cycle_wave_full.dat").exists()


def test_restorer_probe_keeps_its_end_structure(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, family="inv")
    end = end_spec(pdk.cfg, pdk.catalog, r, "restorer")
    p = simulate(tech, r, 3, end=end)
    assert (p.end_kind, p.end_cell, p.end_fanout) == ("restorer", "sg13cmos5l_inv_2", 3)
    assert p.worst_tran_s() > 0


@pytest.mark.slow
def test_probe_publishes_energy_and_decimated_waveforms(tech):
    # mesh=1e6: asserts are sign/shape/cache behavior, not wire accuracy.
    tech = replace(tech, cfg=replace(tech.cfg, mesh=1e6))
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=2000.0)
    p = simulate(tech, r, 2)
    assert p.energy_rise_j > 0 and p.energy_fall_j > 0
    assert p.tran_step_ps is not None
    assert (p.run_dir / "cycle_wave.dat").exists()
    assert not (p.run_dir / "cycle_wave_full.dat").exists()
    rows = [line for line in (p.run_dir / "cycle_wave.dat").read_text().splitlines()
            if len(line.split()) == 9 and not line.lstrip().startswith("time")]
    assert 2 <= len(rows) <= probe.MAX_WAVE_POINTS
    again = simulate(tech, r, 2)
    assert again.cached and again.energy_rise_j == p.energy_rise_j


def test_the_restorer_output_transition_reaches_the_probe(pdk, tmp_path, monkeypatch):
    # A restorer deck measures one transition more than the route has stages:
    # tr_{N+1} at the restorer's output. The polarity check reads it through
    # worst_tran_s(), so the probe must keep it.
    tech = fake_tech(pdk, tmp_path)
    base = good_runner()

    def slow_restorer(make_deck, workdir, cancel, retries=3):
        deck, out = base(make_deck, workdir, cancel, retries)
        assert "hi4_rise" in deck.names
        values = dict(out.values)
        values["lo4_rise"] = values["at4_rise"] - 49.9e-9 * deck.derate
        values["hi4_rise"] = values["at4_rise"] + 0.1e-9 * deck.derate
        return deck, replace(out, values=values)

    patch_runner(monkeypatch, tech, slow_restorer)
    r = route(pdk, family="inv")
    p = simulate(tech, r, 3, end=end_spec(pdk.cfg, pdk.catalog, r, "restorer"))
    assert len(p.tran_rise_s) == len(p.tran_fall_s) == 4
    assert p.worst_tran_s() == pytest.approx(50e-9, rel=1e-9, abs=0.0)


@pytest.mark.slow
@pytest.mark.parametrize("family, n, restorer", [("buf", 3, False), ("inv", 3, False),
                                                   ("inv", 3, True)])
def test_stage_delays_sum_to_the_route_delay(tech, family, n, restorer):
    # mesh=1e6: stage delays sum to the total by construction at any pi.
    tech = replace(tech, cfg=replace(tech.cfg, mesh=1e6))
    route = replace(default_route(tech.cfg, tech.catalog, tech.stack), family=family,
                    length_um=3000.0)
    end = end_spec(tech.cfg, tech.catalog, route, "restorer") if restorer else None
    p = simulate(tech, route, n, end=end)
    for delays, total in ((p.stage_delay_rise_s, p.delay_rise_s),
                          (p.stage_delay_fall_s, p.delay_fall_s)):
        assert len(delays) == n + (1 if restorer else 0)
        assert all(d > 0 for d in delays)
        # ngspice prints each measurement to 6 significant digits, so the sum of M
        # rounded values differs from the rounded total by a few 1e-6 relative.
        assert sum(delays) == pytest.approx(total, rel=1e-5, abs=0.0)


# --- Task 8: a probe is admitted before its decks start, and shared in-process ---


def wait_until(predicate, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("timed out waiting for the probe")


def held_runner(calls, lock, started, release, fail=False):
    """A runner whose decks are held until `release` is set."""
    def run(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        with lock:
            calls.append(deck.edge)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("boom" if fail else "ok")
        started.set()
        assert release.wait(20), "the held probe was never released"
        if fail:
            raise SimulationFailed("measurement missing", [workdir / f"{deck.edge}.log"])
        return deck, RunOutput(_cycle_values(deck), "ok", 0.1, runs=1)
    return run


def cancellable(tech):
    """The stand-in's wire and cell extraction with the `cancel` keyword they predate."""
    wire, netlists = tech.wire, tech.cell_netlists
    tech.wire = lambda route, end_cell=None, cancel=None: wire(route, end_cell)
    tech.cell_netlists = lambda cells, cancel=None: netlists(cells)
    return tech


def test_a_cached_probe_is_served_from_the_cache(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    calls = []
    patch_runner(monkeypatch, tech, good_runner(calls))
    ledger = probe.ProbeLedger()
    r = route(pdk)
    published = simulate(tech, r, 2, ledger=ledger)
    assert calls == ["cycle"] and (ledger.launched, ledger.hits) == (1, 0)
    patch_runner(monkeypatch, tech, lambda *a, **k: pytest.fail("ran"))
    again = simulate(tech, r, 2, ledger=ledger)
    assert again.cached and again.key == published.key
    assert (ledger.launched, ledger.hits) == (1, 1)
    assert not list((tmp_path / "probes").glob(".staging-*"))


def test_coarse_probes_record_their_launches_and_runs():
    ledger = probe.ProbeLedger()
    scope = ledger.scope()
    scope.admit_search_probe()
    scope.finish_search_probe(1)
    assert (ledger.launched, ledger.runs, ledger.failed) == (1, 1, 0)
    scope.admit_search_probe()
    scope.finish_search_probe(None)
    assert (ledger.launched, ledger.runs, ledger.failed) == (2, 1, 1)


def test_a_failing_probe_is_counted_at_admission(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, failing_runner)
    ledger = probe.ProbeLedger()
    with pytest.raises(SimulationFailed):
        simulate(tech, route(pdk), 1, ledger=ledger)
    assert ledger.launched == 1 and ledger.failed == 1
    assert ledger.hits == 0


@pytest.mark.parametrize("outcome", ["met", "failed"])
def test_concurrent_requests_at_one_limit_share_a_cold_probe(pdk, tmp_path, monkeypatch,
                                                             outcome):
    tech = fake_tech(pdk, tmp_path)
    calls, lock = [], threading.Lock()
    started, release = threading.Event(), threading.Event()
    patch_runner(monkeypatch, tech,
                        held_runner(calls, lock, started, release, fail=outcome == "failed"))
    ledger = probe.ProbeLedger()
    r = route(pdk)
    barrier = threading.Barrier(2, timeout=20)
    out = {}

    def consumer(index):
        barrier.wait()
        out[index] = solve(tech, r, 2.5, ledger=ledger, batch=1)

    threads = [threading.Thread(target=consumer, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    assert started.wait(20)
    wait_until(lambda: ledger.shared == 1)
    release.set()
    for thread in threads:
        thread.join(20)
        assert not thread.is_alive()
    # One cycle deck for two requests at the same route, N and limit.
    assert calls == ["cycle"]
    assert ledger.launched == 1 and ledger.shared == 1
    first, second = out[0], out[1]
    assert first.status == second.status == outcome
    assert first.error == second.error
    assert [k["key"] for k in first.probe_keys] == [k["key"] for k in second.probe_keys]


def test_two_limits_do_not_share_a_probe(pdk, tmp_path, monkeypatch):
    # The first stage starts from the limit, so the probe answers one limit only.
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    ledger = probe.ProbeLedger()
    r = route(pdk)
    solve(tech, r, 3.0, ledger=ledger, batch=1)
    solve(tech, r, 2.5, ledger=ledger, batch=1)
    assert ledger.launched == 2 and ledger.shared == 0


class _FarmLocal(LocalExecutor):
    """The local executor, tagged as if a farm had run it."""

    def run_probe(self, job, work_dir, *, progress=None, cancel=None):
        out = super().run_probe(job, work_dir, progress=progress, cancel=cancel)
        return ProbeOutcome(out.edges,
                            FarmStats("42", "longhaul-test-42", 1.5, 2.5, 0.25))


def test_farm_provenance_is_recorded_beside_the_probe_not_in_it(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, length_um=2000.0)
    result = simulate(tech, r, 2, executor=_FarmLocal(tech.transient_backend))
    assert not result.cached
    records = [json.loads(line) for line in
               (tech.cache_dir / "probes.jsonl").read_text().splitlines()]
    assert records[-1]["execution"] == {
        "job_id": "42", "submit_name": "longhaul-test-42",
        "queue_wait_s": 1.5, "runtime_s": 2.5, "transfer_s": 0.25, "host": ""}
    # The published numerical record carries none of it.
    published = json.loads((result.run_dir / "result.json").read_text())
    assert "execution" not in published
    # And the key is the same one a local run would use: it answers from the cache.
    patch_runner(monkeypatch, tech, lambda *a, **k: pytest.fail("ran"))
    again = simulate(tech, r, 2)
    assert again.cached and again.key == result.key


class _PackratingFarm(LocalExecutor):
    """Local run that leaves farm provenance files in the probe work dir."""

    def __init__(self, backend, *, error=None):
        super().__init__(backend)
        self.error = error

    def run_probe(self, job, work_dir, *, progress=None, cancel=None):
        (work_dir / "scheduler.log").write_text("scheduler\n")
        (work_dir / "farm_request.json").write_text("{}")
        (work_dir / "farm_response.json").write_text("{}")
        (work_dir / "cycle.attempt0.log").write_text("attempt zero\n")
        if self.error is not None:
            (work_dir / "cycle.log").write_text("boom\n")
            raise SimulationFailed("the farm job died",
                                   [work_dir / "scheduler.log",
                                    work_dir / "cycle.log"])
        return super().run_probe(job, work_dir, progress=progress, cancel=cancel)


def test_farm_artifacts_are_published_with_the_probe(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    result = simulate(tech, route(pdk, length_um=2000.0), 2,
                      executor=_PackratingFarm(tech.transient_backend))

    assert (result.run_dir / "scheduler.log").read_text() == "scheduler\n"
    assert (result.run_dir / "farm_request.json").is_file()
    assert (result.run_dir / "farm_response.json").is_file()
    assert (result.run_dir / "cycle.attempt0.log").read_text() == "attempt zero\n"


def test_farm_artifacts_are_quarantined_and_scheduler_log_comes_first(
        pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    with pytest.raises(SimulationFailed) as caught:
        simulate(tech, route(pdk, length_um=2000.0), 2,
                 executor=_PackratingFarm(tech.transient_backend, error=True))

    assert caught.value.log_paths[0].name == "scheduler.log"
    (quarantine,) = (tech.cache_dir / "probes" / "failed").iterdir()
    assert all(p.parent == quarantine for p in caught.value.log_paths)
    assert (quarantine / "scheduler.log").is_file()
    assert (quarantine / "farm_request.json").is_file()
    assert (quarantine / "farm_response.json").is_file()
    assert (quarantine / "cycle.attempt0.log").read_text() == "attempt zero\n"


def test_a_cancelled_waiter_leaves_the_shared_probe_alone(pdk, tmp_path, monkeypatch):
    tech = cancellable(fake_tech(pdk, tmp_path))
    calls, lock = [], threading.Lock()
    started, release = threading.Event(), threading.Event()
    patch_runner(monkeypatch, tech, held_runner(calls, lock, started, release))
    ledger = probe.ProbeLedger()
    r = route(pdk)
    token = CancelToken()
    out = {}

    def leader():
        out["leader"] = solve(tech, r, 2.0, ledger=ledger, batch=1)

    def waiter():
        out["waiter"] = solve(tech, r, 2.0, cancel=token, ledger=ledger, batch=1)

    first = threading.Thread(target=leader)
    first.start()
    assert started.wait(20)
    second = threading.Thread(target=waiter)
    second.start()
    wait_until(lambda: ledger.shared == 1)
    token.cancel()
    second.join(20)
    assert not second.is_alive()
    assert out["waiter"].status == "cancelled"
    release.set()
    first.join(20)
    assert not first.is_alive()
    assert out["leader"].status == "met" and out["leader"].n_stages == 1
    assert calls == ["cycle"] and ledger.launched == 1


def test_uncancelled_waiter_retries_cancelled_owner_within_same_ledger(
        pdk, tmp_path, monkeypatch):
    tech = cancellable(fake_tech(pdk, tmp_path))
    first_started = threading.Event()
    token = CancelToken()
    ledger = probe.ProbeLedger()
    selected = route(pdk)
    outcome = {}
    successful = good_runner()

    def runner(make_deck, workdir, cancel, deck_timeout_min=None, **kwargs):
        if cancel is token:
            first_started.set()
            assert cancel.wait(5)
            raise Cancelled("cancelled speculative probe")
        return successful(make_deck, workdir, cancel, **kwargs)

    def run_owner():
        with pytest.raises(Cancelled):
            simulate(tech, selected, 1, cancel=token, ledger=ledger)

    patch_runner(monkeypatch, tech, runner)
    owner = threading.Thread(target=run_owner)
    owner.start()
    assert first_started.wait(5)
    waiter = threading.Thread(target=lambda: outcome.update(
        probe=simulate(tech, selected, 1, ledger=ledger)))
    waiter.start()
    try:
        wait_until(lambda: ledger.shared == 1)
    finally:
        token.cancel()
        owner.join(timeout=5)
        waiter.join(timeout=5)
    assert not owner.is_alive() and not waiter.is_alive()
    assert outcome["probe"].infeasible is None
    assert not ledger._flights
    assert simulate(tech, selected, 1, ledger=ledger).cached


# --- per-stage variation ------------------------------------------------------


class RecordingVariation:
    """A CellVariation stand-in that records each lookup and answers fixed sigmas."""

    def __init__(self, early=1e-12, late=2e-12):
        self.calls = []
        self.early, self.late = early, late

    def sigma(self, output_edge, slew_s, load_f):
        self.calls.append((output_edge, slew_s, load_f))
        return self.early, self.late


def _with_variation(tech, variation, keys=None):
    from longhaul.catalog import Catalog

    cells = dict(tech.catalog.cells)
    for key in keys or list(cells):
        cells[key] = replace(cells[key], variation=variation)
    tech.catalog = Catalog(cells)
    return tech


def test_each_stage_is_looked_up_at_its_own_slew_and_unscaled_load(pdk, tmp_path,
                                                                  monkeypatch):
    tech = _with_variation(fake_tech(pdk, tmp_path), RecordingVariation())
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, length_um=2000.0, below_scale=2.0, end_load=True)
    p = simulate(tech, r, 2, max_tran_ns=0.25)

    calls = tech.catalog.get(r.vth, r.family, r.drive).variation.calls
    assert len(calls) == 4  # two decks, two stages each
    end_cap = pdk.catalog.get(r.vth, pdk.cfg.end_load_family,
                              pdk.cfg.end_load_drive).input_cap_f
    # The load never carries the plane scales: the cell sees the extracted cap.
    seg_f = probe.extracted_cap_per_um(tech.wire(r)) * (r.length_um / 2)
    first = [c for c in calls if c[1] == 0.25e-9]
    assert len(first) == 2
    assert first[0][2] == pytest.approx(
        seg_f + pdk.catalog.get(r.vth, r.family, r.drive).input_cap_f,
        rel=1e-9, abs=0.0)
    last = [c for c in calls if c[1] != 0.25e-9]
    assert last and all(c[2] == pytest.approx(seg_f + end_cap, rel=1e-9, abs=0.0)
                        for c in last)
    # The second stage's input slew is the first stage's measured transition,
    # per window: 16 ps / derate in each.
    derate = pdk.th.slew_derate
    assert calls[1][1] == pytest.approx(16e-12 / derate, rel=1e-12, abs=0.0)
    assert calls[3][1] == pytest.approx(16e-12 / derate, rel=1e-12, abs=0.0)
    assert p.stage_sigma_rise_early_s == (1e-12, 1e-12)
    assert p.stage_sigma_rise_late_s == (2e-12, 2e-12)


def test_an_inverting_route_looks_up_the_edge_each_stage_produces(pdk, tmp_path,
                                                                  monkeypatch):
    tech = _with_variation(fake_tech(pdk, tmp_path), RecordingVariation())
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, family="inv", length_um=2000.0)
    simulate(tech, r, 3, max_tran_ns=0.25)
    calls = tech.catalog.get(r.vth, r.family, r.drive).variation.calls
    # An inverter's stages alternate: rise input gives fall, rise, fall.
    assert [c[0] for c in calls[:3]] == ["fall", "rise", "fall"]
    assert [c[0] for c in calls[3:]] == ["rise", "fall", "rise"]


def test_the_restorer_stage_is_in_the_chain(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    route_variation, restorer_variation = RecordingVariation(), RecordingVariation()
    restorer = pdk.catalog.get(pdk.catalog.vths()[0], pdk.cfg.restore_family,
                               pdk.cfg.restore_drive)
    cells = dict(tech.catalog.cells)
    for key, cell in cells.items():
        cells[key] = replace(cell, variation=(restorer_variation
                                             if cell.name == restorer.name
                                             else route_variation))
    from longhaul.catalog import Catalog
    tech.catalog = Catalog(cells)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, family="inv", length_um=2000.0)
    end = end_spec(pdk.cfg, tech.catalog, r, "restorer")
    p = simulate(tech, r, 2, end=end, max_tran_ns=0.25)

    assert len(route_variation.calls) == 4  # two decks, two route stages
    assert len(restorer_variation.calls) == 2  # one restorer stage per deck
    assert all(c[2] == pytest.approx(restorer.input_cap_f * pdk.cfg.restore_fanout,
                                     rel=1e-9, abs=0.0)
               for c in restorer_variation.calls)
    # Rise deck: fall, rise, then the inverting restorer flips the last to fall;
    # fall deck: rise, fall, then rise.
    assert [c[0] for c in restorer_variation.calls] == ["fall", "rise"]
    assert len(p.stage_sigma_rise_late_s) == 3


def test_a_library_without_variation_records_zero_sigma(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    p = simulate(tech, route(pdk, length_um=2000.0), 2)
    assert p.stage_sigma_rise_early_s == (0.0, 0.0)
    assert p.stage_sigma_fall_late_s == (0.0, 0.0)


def test_the_first_stage_slew_is_the_limit_in_table_units(pdk, tmp_path, monkeypatch):
    from longhaul.deck import max_tran_ramp_seconds
    from longhaul.probe import input_slew_s

    tech = fake_tech(pdk, tmp_path)
    variation = RecordingVariation()
    tech = _with_variation(tech, variation)
    tech.th = replace(pdk.th, slew_derate=2.0)
    patch_runner(monkeypatch, tech, good_runner())
    p = simulate(tech, route(pdk, length_um=2000.0), 1, max_tran_ns=0.25)
    # The library declares a 2x derate; the limit itself is the table slew.
    assert variation.calls[0][1] == pytest.approx(0.25e-9, rel=1e-12, abs=0.0)
    assert input_slew_s(tech.catalog.get(pdk.catalog.vths()[0], "buf", 4),
                        tech.th, "rise", 0.25) == pytest.approx(0.25e-9)
    # The physical ramp is twice as long, so the measured crossing / derate = limit.
    ramp = max_tran_ramp_seconds(tech.th, "rise", 0.25)
    assert ramp == pytest.approx(0.5e-9 / 0.6, rel=1e-9, abs=0.0)
    assert len(p.stage_sigma_rise_late_s) == 1


def test_the_first_stage_slew_without_a_limit_is_the_measured_predriver_output(
        pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    variation = RecordingVariation()
    tech = _with_variation(tech, variation)
    tech.th = replace(pdk.th, slew_derate=2.0)
    patch_runner(monkeypatch, tech, good_runner())
    p = simulate(tech, route(pdk, length_um=2000.0), 1)
    # The fake pre-driver output crosses its 20-80% band over 30 ps; the
    # library declares a 2x derate, so the table slew is 15 ps.
    assert variation.calls[0][1] == pytest.approx(15e-12, rel=1e-12, abs=0.0)
    assert len(p.stage_sigma_rise_late_s) == 1


def test_decimate_waveforms_reads_each_full_file_once(tmp_path, monkeypatch):
    from longhaul.probe import _decimate_waveforms

    full = tmp_path / "cycle_wave_full.dat"
    rows = ["time v(x)"] + [f"{i * 1e-12:.6e} 1.0" for i in range(5)]
    full.write_text("\n".join(rows) + "\n")
    reads = []
    original = Path.read_text

    def counting(self, *args, **kwargs):
        if self == full:
            reads.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    _decimate_waveforms(tmp_path)
    assert reads == [1]
    assert (tmp_path / "cycle_wave.dat").exists()
    assert not full.exists()


def test_ir_pairing_inverter(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    result = simulate(tech, route(pdk, family="inv", length_um=2000.0), 2)

    # The first inverter flips the measured input window; the second restores it.
    assert result.stage_ir_out_rise_v == pytest.approx((0.024, 0.030), abs=1e-12)
    assert result.stage_ir_out_fall_v == pytest.approx((0.015, 0.048), abs=1e-12)


def test_ir_missing_window_is_none_and_probe_succeeds(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)

    def runner(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        values = _cycle_values(deck)
        values.pop("ire_2_rise", None)  # the stage-2 output crossing never happened
        return deck, RunOutput(values, "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, runner)
    result = simulate(tech, route(pdk, length_um=2000.0), 2)
    assert result.infeasible is None and result.delay_rise_s > 0
    assert result.stage_ir_out_rise_v[1] is None
    assert result.stage_ir_out_fall_v[1] == pytest.approx(0.048, rel=1e-9, abs=0.0)


def test_ir_zero_ohms_stores_zeros(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    result = simulate(tech, route(pdk, length_um=2000.0, supply_pin_ohms=0.0), 2)
    assert result.stage_ir_out_rise_v == (0.0, 0.0)
    assert result.stage_ir_out_fall_v == (0.0, 0.0)


def test_infeasible_stores_no_ir(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, cycle_runner(infeasible=True))
    result = simulate(tech, _active_route(pdk), 2)
    assert result.infeasible is not None
    assert result.stage_ir_out_rise_v == () and result.stage_ir_out_fall_v == ()


def test_probe_json_roundtrip_with_ir():
    p = dataclasses.replace(
        ProbeResult("k", 2, 100.0, 1e-9, 2e-9, (1e-10, 3e-10), (2e-10, 5e-10),
                    Path("/x"), 0.5, 2, False),
        stage_ir_out_rise_v=(0.01, None), stage_ir_out_fall_v=(0.02, -0.001))
    d = p.to_json()
    assert d["stage_ir_out_rise_v"] == [0.01, None]
    q = ProbeResult.from_json(d, Path("/y"))
    assert q.stage_ir_out_rise_v == (0.01, None)
    assert q.stage_ir_out_fall_v == (0.02, -0.001)


def test_validate_ir_lengths():
    two = (1e-10, 1e-10)
    zeros = (0.0, 0.0)
    p = dataclasses.replace(
        ProbeResult("k", 2, 100.0, 1e-9, 2e-9, (1e-10, 3e-10), (2e-10, 5e-10),
                    Path("/x"), 0.5, 2, False),
        stage_delay_rise_s=two, stage_delay_fall_s=two,
        stage_sigma_rise_early_s=zeros, stage_sigma_rise_late_s=zeros,
        stage_sigma_fall_early_s=zeros, stage_sigma_fall_late_s=zeros,
        stage_ir_out_fall_v=(0.02, 0.02), stage_ir_out_rise_v=(0.01,))
    with pytest.raises(ValueError, match="stage_ir_out_rise_v"):
        ProbeResult.from_json(p.to_json(), Path("/y"), expected_stages=2)


def test_a_published_probe_has_its_key_parts(pdk, tmp_path, monkeypatch):
    from longhaul.cache import _digest

    tech = fake_tech(pdk, tmp_path)
    patch_runner(monkeypatch, tech, good_runner())
    r = route(pdk, length_um=2000.0)
    p = simulate(tech, r, 2)
    parts = json.loads((p.run_dir / "key.json").read_text())
    assert _digest(parts) == p.key == p.run_dir.name
    assert set(parts) == {"key_version", "longhaul", "simulator", "decks", "files", "post"}
    # A probe published without key.json is still a cache hit.
    (p.run_dir / "key.json").unlink()
    patch_runner(monkeypatch, tech, lambda *a, **k: pytest.fail("ran"))
    assert simulate(tech, r, 2).cached


# --- probe decks for viewing --------------------------------------------------


def test_probe_decks_match_what_a_probe_runs(pdk, tmp_path):
    from longhaul.probe import probe_decks, probe_job

    tech = fake_tech(pdk, tmp_path)
    r = route(pdk, length_um=2000.0)
    built = probe_decks(tech, r, 2, end_kind="end_load", max_tran_ns=0.25)
    assert built.key == probe_key(tech, r, 2, max_tran_ns=0.25)
    assert built.simulator == tech.transient_backend.identity
    assert list(built.decks) == ["cycle"]
    job = probe_job(tech, r, 2, max_tran_ns=0.25)
    assert job.decks == ("cycle",) and job.retries == 0
    assert built.decks["cycle"].text == job.make_deck("cycle", None).text
    assert built.decks["cycle"].tstop_s == job.make_deck("cycle", None).tstop_s


def test_probe_decks_build_the_restorer_end(pdk, tmp_path):
    from longhaul.model import end_spec
    from longhaul.probe import probe_decks

    tech = fake_tech(pdk, tmp_path)
    r = route(pdk, family="inv", drive=2, length_um=2000.0)
    end_load = probe_decks(tech, r, 2, end_kind="end_load", max_tran_ns=None)
    restorer = probe_decks(tech, r, 2, end_kind="restorer", max_tran_ns=None)
    assert restorer.key != end_load.key
    cell = end_spec(tech.cfg, tech.catalog, r, "restorer").cell
    assert cell is not None
    for deck in restorer.decks.values():
        assert cell.name in deck.text
        assert "XR " in deck.text


def test_probe_decks_build_one_cycle_deck_for_every_route(pdk, tmp_path):
    from longhaul.probe import probe_decks
    from longhaul.sides import SideRoutes

    tech = fake_tech(pdk, tmp_path)
    r = route(pdk, sides=SideRoutes(period_ns=20.0))
    built = probe_decks(tech, r, 2, end_kind="end_load", max_tran_ns=None)
    assert list(built.decks) == ["cycle"]
    assert built.key == probe_key(tech, r, 2)
    assert built.decks["cycle"].edge == "cycle"


def test_a_wrdata_line_with_non_numeric_columns_is_neither_sample_nor_header(tmp_path):
    from longhaul.probe import _wave_head_and_rows

    path = tmp_path / "wave.dat"
    path.write_text("time v(in) v(out)\n0.0 0.1 0.2\n0.5 a b\n1.0 0.3 0.4\n")
    parsed = _wave_head_and_rows(path)
    assert parsed is not None
    head, rows = parsed
    assert head == ["time v(in) v(out)"]
    assert rows == [(0.0, "0.1", "0.2"), (1.0, "0.3", "0.4")]

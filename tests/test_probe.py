import dataclasses
import json
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from helpers import fake_tech, route
from longhaul import probe
from longhaul.cache import probe_key, run_settings
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.model import default_route
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.probe import ProbeResult, simulate


def _values(deck):
    base = 1e-9 if deck.edge == "rise" else 2e-9
    vals = {"delay": base}
    for k in range(1, deck.n_stages + 1):
        vals[f"tr_{k}"] = base * k * deck.derate
    return vals


def good_runner(calls=None):
    def run(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        if calls is not None:
            calls.append(deck.edge)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        return deck, RunOutput(_values(deck), "ok", 0.1, runs=1)
    return run


def failing_runner(make_deck, workdir, cancel, retries=3):
    deck = make_deck(None)
    (workdir / f"{deck.edge}.log").write_text("boom")
    if deck.edge == "fall":
        raise SimulationFailed("measurement missing", [workdir / "fall.log"])
    return deck, RunOutput(_values(deck), "ok", 0.1)


def test_probe_result_json_roundtrip():
    p = ProbeResult("k", 2, 100.0, 1e-9, 2e-9, (1e-10, 3e-10), (2e-10, 5e-10),
                    Path("/x"), 0.5, 2, False)
    d = p.to_json()
    assert "run_dir" not in d and "cached" not in d
    assert d["tran_rise_s"] == [1e-10, 3e-10]
    q = ProbeResult.from_json({**d, "extra": 1}, Path("/y"))
    assert q == dataclasses.replace(p, run_dir=Path("/y"), cached=True)
    assert p.worst_tran_s() == 5e-10


@pytest.mark.parametrize("name", [
    "end_kind", "end_cell", "end_fanout", "energy_rise_j", "energy_fall_j",
    "i_init_rise_a", "i_init_fall_a", "t_settle_rise_s", "t_settle_fall_s",
    "tran_step_ps",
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


def test_simulate_computes_publishes_and_caches(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    calls = []
    monkeypatch.setattr(probe, "run_with_retry", good_runner(calls))
    r = route(pdk, length_um=2000.0)
    p = simulate(tech, r, 2)
    key = probe_key(tech, r, 2)
    assert sorted(calls) == ["fall", "rise"]
    assert not p.cached and p.key == key and p.run_dir == tmp_path / "probes" / key
    assert p.ngspice_runs == 2 and p.stage_length_um == 1000.0
    assert p.delay_rise_s == 1e-9 and p.delay_fall_s == 2e-9
    assert p.tran_rise_s == pytest.approx((1e-9, 2e-9)) and len(p.tran_fall_s) == 2
    assert (p.run_dir / "rise.sp").exists() and (p.run_dir / "fall.log").exists()
    rec = json.loads((p.run_dir / "result.json").read_text())
    assert rec["route"] == dataclasses.asdict(r) and "timestamp" in rec
    assert rec["settings"] == run_settings(tech)
    lines = (tmp_path / "probes.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["key"] == key
    assert json.loads(lines[0])["settings"] == run_settings(tech)
    assert not list((tmp_path / "probes").glob(".staging-*"))

    monkeypatch.setattr(probe, "run_with_retry", lambda *a, **k: pytest.fail("ran"))
    again = simulate(tech, r, 2)
    assert again.cached and again.delay_rise_s == p.delay_rise_s
    assert again.tran_fall_s == p.tran_fall_s
    assert len((tmp_path / "probes.jsonl").read_text().splitlines()) == 1


def test_failed_probe_not_published(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr(probe, "run_with_retry", failing_runner)
    with pytest.raises(SimulationFailed, match="fall-input deck: measurement missing") as exc:
        simulate(tech, route(pdk), 1)
    probes = tmp_path / "probes"
    assert [d.name for d in probes.iterdir()] == ["failed"]
    failed = list((probes / "failed").iterdir())
    assert len(failed) == 1
    assert [p.name for p in exc.value.log_paths] == ["fall.log", "rise.log"]
    assert all(p.parent == failed[0] for p in exc.value.log_paths)
    assert not (tmp_path / "probes.jsonl").exists()


def test_both_edges_failing_reports_rise_first(pdk, tmp_path, monkeypatch):
    def both_fail(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.log").write_text("boom")
        raise SimulationFailed(f"{deck.edge} broke", [workdir / f"{deck.edge}.log"])

    monkeypatch.setattr(probe, "run_with_retry", both_fail)
    with pytest.raises(SimulationFailed, match="rise-input deck: rise broke") as exc:
        simulate(fake_tech(pdk, tmp_path), route(pdk), 1)
    assert [p.name for p in exc.value.log_paths] == ["rise.log", "fall.log"]


@pytest.mark.parametrize("content", ["{not json", "{}", None])
def test_unreadable_result_is_a_cache_miss(pdk, tmp_path, monkeypatch, content):
    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr(probe, "run_with_retry", good_runner())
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
    monkeypatch.setattr(probe, "run_with_retry", good_runner())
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

    monkeypatch.setattr(probe, "run_with_retry", blocking)
    threading.Timer(0.1, token.cancel).start()
    with pytest.raises(Cancelled):
        simulate(tech, route(pdk), 1, token)
    assert not list((tmp_path / "probes").glob(".staging-*"))
    assert not (tmp_path / "probes" / "failed").exists() or \
        not list((tmp_path / "probes" / "failed").iterdir())


def test_losing_publish_race_appends_nothing(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr(probe, "run_with_retry", good_runner())
    monkeypatch.setattr(probe, "publish_atomic", lambda staging, final: (
        __import__("shutil").rmtree(staging), False)[1])
    p = simulate(tech, route(pdk), 1)
    assert not p.cached and p.run_dir == tmp_path / "probes" / p.key
    assert not (tmp_path / "probes.jsonl").exists()
    assert not list((tmp_path / "probes").glob(".staging-*"))


@pytest.mark.slow
def test_probe_runs_both_edges_and_caches(tech):
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=2000.0)
    p = simulate(tech, r, 2)
    assert not p.cached and p.ngspice_runs >= 2 and len(p.tran_rise_s) == len(p.tran_fall_s) == 2
    assert 0 < p.delay_rise_s < 5e-9 and 0 < p.delay_fall_s < 5e-9
    assert (p.run_dir / "rise.sp").exists() and (p.run_dir / "fall.sp").exists()
    again = simulate(tech, r, 2)
    assert again.cached and again.delay_rise_s == p.delay_rise_s

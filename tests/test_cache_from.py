"""`--cache-from`: probe keys, run classification and attached-cache reads."""

import json
import logging
import os
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import DEMO_CONFIG
from helpers import FakeWireRCBackend, fake_tech, patch_runner
from helpers import route as make_route

from longhaul.cache import probe_key
from longhaul.cache_from import (
    SKIP_REASONS,
    AttachedRun,
    CacheFromReport,
    attach,
    cache_dirs,
    classify,
    resolve_cache_from,
)
from longhaul.model import default_route, end_spec
from longhaul.probe import ProbeLedger, ProbeResult, simulate
from longhaul.run_dir import create_run_paths, set_run_paths
from longhaul.tech import load_tech

OURS = {"version": "2026.12.19", "config": "/work/a.toml",
        "tran_step_ps": 10, "settings": {"x": 1}}


def _tech_in_new_run(tmp_path, *parts, minute=0, hour=1):
    root = tmp_path.joinpath(*parts) if parts else tmp_path
    run = create_run_paths(
        root=root, activate=False,
        now=datetime(2026, 12, 19, hour, minute, 0))
    set_run_paths(run)
    tech = load_tech(DEMO_CONFIG, cache_dir=run.cache_dir, run=run)
    tech.wire_rc_backend = FakeWireRCBackend()
    tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
    return run, tech


@pytest.mark.usefixtures("fake_tool_identities")
def test_probe_key_is_the_same_in_two_run_roots(tmp_path):
    run_a, tech_a = _tech_in_new_run(tmp_path, "a", hour=1)
    run_b, tech_b = _tech_in_new_run(
        tmp_path, "b", hour=2)
    assert run_a.run_id != run_b.run_id
    assert run_a.cache_dir != run_b.cache_dir
    route_a = replace(default_route(tech_a.cfg, tech_a.catalog, tech_a.stack),
                      length_um=1000.0)
    route_b = replace(default_route(tech_b.cfg, tech_b.catalog, tech_b.stack),
                      length_um=1000.0)
    assert probe_key(tech_a, route_a, 3) == probe_key(tech_b, route_b, 3)


def _record(settings=None, **extra):
    return {"settings": OURS if settings is None else settings, **extra}


def _run(tmp_path, name, records=None, *, raw=None):
    run_dir = tmp_path / name
    cache = run_dir / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        (cache / "probes.jsonl").write_text(raw, encoding="utf-8")
    elif records is not None:
        (cache / "probes.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8")
    return run_dir


def test_classify_skip_reasons(tmp_path):
    assert classify(tmp_path / "missing", OURS) == "not a run"
    no_cache = tmp_path / "no-cache"
    no_cache.mkdir()
    assert classify(no_cache, OURS) == "not a run"
    no_probes = _run(tmp_path, "no-probes")
    assert classify(no_probes, OURS) == "empty cache"
    empty = _run(tmp_path, "empty", raw="")
    assert classify(empty, OURS) == "empty cache"
    garbage = _run(tmp_path, "garbage", raw="not json\n{\n")
    assert classify(garbage, OURS) == "empty cache"
    old = _run(tmp_path, "old", [_record({**OURS, "version": "2025.01.01"})])
    assert classify(old, OURS) == "other version"
    assert set(SKIP_REASONS) == {
        "this run", "not a run", "empty cache", "other version"}


def test_classify_counts_matching_and_other_settings(tmp_path):
    other_config = {**OURS, "config": "/somewhere/else.toml"}
    other_settings = {**OURS, "tran_step_ps": 99}
    run = _run(tmp_path, "run", [
        _record(),
        _record(other_config),
        _record(other_settings),
        _record({**OURS, "version": "0.0.1"}),
    ])
    attached = classify(run, OURS)
    assert isinstance(attached, AttachedRun)
    assert attached.run_dir == run.resolve()
    assert attached.cache_dir == (run / "cache").resolve()
    assert attached.probes == 2
    assert attached.other == 1


def test_classify_skips_other_version_records_but_attaches_mixed(tmp_path):
    run = _run(tmp_path, "run", [
        _record({**OURS, "version": "0.0.1"}),
        _record({**OURS, "tran_step_ps": 99}),
    ])
    attached = classify(run, OURS)
    assert isinstance(attached, AttachedRun)
    assert attached.probes == 0 and attached.other == 1


def test_classify_tolerates_a_half_written_last_line(tmp_path):
    raw = json.dumps(_record()) + "\n" + '{"settings": {"vers'
    run = _run(tmp_path, "writing", raw=raw)
    attached = classify(run, OURS)
    assert isinstance(attached, AttachedRun)
    assert attached.probes == 1 and attached.other == 0


def test_resolve_skips_this_run(tmp_path):
    runs = tmp_path / "runs"
    ours = _run(runs, "20261219-000001-1", [_record()])
    other = _run(runs, "20261219-000002-1", [_record()])
    report = resolve_cache_from([str(runs / "*")], OURS, own_run_dir=ours)
    assert report.matched == 2
    assert [run.run_dir for run in report.attached] == [other.resolve()]
    assert report.skipped == ((ours.resolve(), "this run"),)


def test_resolve_normalises_a_cache_dir_to_its_run(tmp_path):
    run = _run(tmp_path, "runs/one", [_record()])
    report = resolve_cache_from([str(run / "cache")], OURS, own_run_dir=None)
    assert report.matched == 1
    assert len(report.attached) == 1
    assert report.attached[0].run_dir == run.resolve()
    assert report.attached[0].cache_dir == (run / "cache").resolve()


def test_resolve_dedupes_overlapping_patterns(tmp_path):
    runs = tmp_path / "runs"
    a = _run(runs, "a", [_record()])
    b = _run(runs, "b", [_record()])
    report = resolve_cache_from(
        [str(runs / "*"), str(a), str(a / "cache")], OURS, own_run_dir=None)
    assert report.matched == 2
    assert {run.run_dir for run in report.attached} == {
        a.resolve(), b.resolve()}
    assert len(report.attached) == 2


def test_resolve_orders_attached_by_probes_mtime_newest_first(tmp_path):
    runs = tmp_path / "runs"
    old = _run(runs, "old", [_record()])
    newest = _run(runs, "newest", [_record()])
    middle = _run(runs, "middle", [_record()])
    for run, mtime in ((old, 1000), (middle, 2000), (newest, 3000)):
        os.utime(run / "cache" / "probes.jsonl", (mtime, mtime))
    report = resolve_cache_from([str(runs / "*")], OURS, own_run_dir=None)
    assert [run.run_dir.name for run in report.attached] == [
        "newest", "middle", "old"]


def test_resolve_empty_pattern(tmp_path):
    pattern = str(tmp_path / "nope*")
    report = resolve_cache_from([pattern], OURS, own_run_dir=None)
    assert report.matched == 0
    assert report.attached == ()
    assert report.skipped == ()
    assert report.empty_patterns == (pattern,)


def test_summary_exact_form():
    attached = tuple(
        AttachedRun(Path(f"/runs/r{i}"), Path(f"/runs/r{i}/cache"),
                    720 if i == 8 else 300, 0)
        for i in range(9))
    skipped = tuple(
        [(Path(f"/runs/o{i}"), "other version") for i in range(25)]
        + [(Path(f"/runs/n{i}"), "empty cache") for i in range(6)]
        + [(Path("/runs/self"), "this run")])
    report = CacheFromReport(
        patterns=("longhaul/runs/*",), matched=41, attached=attached,
        skipped=skipped, empty_patterns=())
    assert report.summary() == (
        "cache-from 'longhaul/runs/*': 41 runs, 9 attached "
        "(3120 cached results for this config); skipped 25 other version, "
        "6 empty cache, 1 this run")
    assert report.warning() is None


def test_summary_multiple_patterns_and_omits_empty_skipped():
    report = CacheFromReport(
        patterns=("a", "b"), matched=1,
        attached=(AttachedRun(Path("/runs/a"), Path("/runs/a/cache"), 2, 3),),
        skipped=(), empty_patterns=())
    assert report.summary() == (
        "cache-from 'a', 'b': 1 runs, 1 attached (2 cached results for this config)")


def test_summary_counts_zero_skipped_reasons_omitted():
    skipped = ((Path("/runs/n"), "empty cache"), (Path("/runs/old"), "other version"))
    report = CacheFromReport(
        patterns=("p",), matched=3, attached=(),
        skipped=skipped, empty_patterns=())
    assert report.summary() == (
        "cache-from 'p': 3 runs, 0 attached (0 cached results for this config); "
        "skipped 1 other version, 1 empty cache")


def test_warning_messages():
    pattern = "/work/longhaul/runs/*"
    empty = CacheFromReport((pattern,), 0, (), (), (pattern,))
    assert empty.warning() == (
        f"cache-from: no run matched '{pattern}'; "
        "cache-from: no usable run; everything will be simulated")
    nothing = CacheFromReport(("a",), 0, (), (), ())
    assert nothing.warning() == (
        "cache-from: no usable run; everything will be simulated")
    attached = AttachedRun(Path("/runs/a"), Path("/runs/a/cache"), 1, 0)
    partial = CacheFromReport(("a", "b"), 1, (attached,), (), ("b",))
    assert partial.warning() == "cache-from: no run matched 'b'"
    good = CacheFromReport(("a",), 1, (attached,), (), ())
    assert good.warning() is None
    two_empty = CacheFromReport(("x", "y"), 0, (), (), ("x", "y"))
    assert two_empty.warning() == (
        "cache-from: no run matched 'x'; cache-from: no run matched 'y'; "
        "cache-from: no usable run; everything will be simulated")


def test_details_has_one_line_per_run():
    attached = AttachedRun(Path("/runs/a"), Path("/runs/a/cache"), 4, 2)
    report = CacheFromReport(
        ("p",), 2, (attached,), ((Path("/runs/s"), "empty cache"),), ())
    lines = report.details().splitlines()
    assert len(lines) == 2
    assert "/runs/a" in lines[0] and "4" in lines[0]
    assert "/runs/s" in lines[1] and "empty cache" in lines[1]


def test_attach_and_cache_dirs(tmp_path):
    a = AttachedRun(tmp_path / "a", tmp_path / "a_cache", 1, 0)
    b = AttachedRun(tmp_path / "b", tmp_path / "b_cache", 2, 0)
    report = CacheFromReport(("p",), 2, (b, a), (), ())
    tech = SimpleNamespace(cache_dir=tmp_path / "own")
    attach(tech, report)
    assert tech.cache_from == (b.cache_dir, a.cache_dir)
    assert cache_dirs(tech) == (tmp_path / "own", tmp_path / "b_cache",
                                tmp_path / "a_cache")


def _tree(root: Path):
    if not root.exists():
        return ()
    paths = [root, *sorted(root.rglob("*"))]
    return tuple((str(path.relative_to(root)), path.stat().st_mtime_ns)
                 for path in paths)


def _publish_fake(cache_dir, tech, r, n_stages=2):
    key = probe_key(tech, r, n_stages)
    probe_dir = cache_dir / "probes" / key
    probe_dir.mkdir(parents=True)
    end = end_spec(tech.cfg, tech.catalog, r)
    count = n_stages + (1 if end.kind == "restorer" else 0)
    result = ProbeResult(
        key=key, n_stages=n_stages, stage_length_um=r.length_um / n_stages,
        delay_rise_s=1e-9, delay_fall_s=1.1e-9,
        tran_rise_s=(1e-10,) * count, tran_fall_s=(1e-10,) * count,
        run_dir=probe_dir, seconds=0.25, ngspice_runs=1, cached=False,
        end_kind=end.kind,
        end_cell=end.cell.name if end.cell is not None else None,
        end_fanout=end.fanout,
        energy_rise_j=1e-14, energy_fall_j=1e-14,
        i_init_rise_a=1e-6, i_init_fall_a=1e-6, tran_step_ps=10.0,
        stage_delay_rise_s=(1e-9 / n_stages,) * n_stages,
        stage_delay_fall_s=(1.1e-9 / n_stages,) * n_stages,
        stage_sigma_rise_early_s=(0.0,) * count,
        stage_sigma_rise_late_s=(0.0,) * count,
        stage_sigma_fall_early_s=(0.0,) * count,
        stage_sigma_fall_late_s=(0.0,) * count,
        stage_ir_out_rise_v=(0.0,) * count,
        stage_ir_out_fall_v=(0.0,) * count,
    )
    (probe_dir / "result.json").write_text(
        json.dumps(result.to_json()), encoding="utf-8")
    return key, probe_dir


def test_probe_reads_through_to_attached_cache_without_writing(
        pdk, tmp_path, monkeypatch, caplog):
    tech_a = fake_tech(pdk, tmp_path / "run-a" / "cache")
    tech_b = fake_tech(pdk, tmp_path / "run-b" / "cache")
    r = make_route(pdk, length_um=1000.0)
    tech_b.cache_from = (tech_a.cache_dir,)
    key, probe_dir = _publish_fake(tech_a.cache_dir, tech_a, r, 2)
    before_a = _tree(tech_a.cache_dir)
    patch_runner(monkeypatch, tech_b, lambda *a, **k: pytest.fail("ran"))
    ledger = ProbeLedger()
    with caplog.at_level(logging.DEBUG, logger="longhaul.probe"):
        result = simulate(tech_b, r, 2, ledger=ledger)
    assert result.cached is True
    assert result.key == key
    assert result.run_dir == probe_dir
    assert ledger.hits == 1 and ledger.launched == 0
    assert not (tech_b.cache_dir / "probes").exists()
    assert _tree(tech_a.cache_dir) == before_a
    assert any(f"cache hit in {tech_a.cache_dir.parent}" in record.getMessage()
               for record in caplog.records)


@pytest.mark.parametrize("breakage", ["corrupt", "wrong key"])
def test_attached_bad_result_is_a_miss_without_touching_it(
        pdk, tmp_path, monkeypatch, breakage):
    tech_a = fake_tech(pdk, tmp_path / "run-a" / "cache")
    tech_b = fake_tech(pdk, tmp_path / "run-b" / "cache")
    r = make_route(pdk, length_um=1000.0)
    tech_b.cache_from = (tech_a.cache_dir,)
    _key, probe_dir = _publish_fake(tech_a.cache_dir, tech_a, r, 2)
    path = probe_dir / "result.json"
    if breakage == "corrupt":
        path.write_text("{not json", encoding="utf-8")
    else:
        document = json.loads(path.read_text(encoding="utf-8"))
        document["key"] = "another-key"
        path.write_text(json.dumps(document), encoding="utf-8")
    before_a = _tree(tech_a.cache_dir)
    calls = []

    def runner(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("should simulate")

    patch_runner(monkeypatch, tech_b, runner)
    with pytest.raises(RuntimeError, match="should simulate"):
        simulate(tech_b, r, 2)
    assert calls == [1]
    assert _tree(tech_a.cache_dir) == before_a


def test_sweep_records_read_attached_solves_journals(tmp_path):
    from longhaul import sweep

    own = tmp_path / "own"
    other = tmp_path / "other"
    missing = tmp_path / "missing"
    own.mkdir()
    other.mkdir()
    (own / "solves.jsonl").write_text(json.dumps({"n": 1}) + "\n", encoding="utf-8")
    (other / "solves.jsonl").write_text(
        json.dumps({"n": 2}) + "\nnot json\n" + json.dumps({"n": 3}) + "\n",
        encoding="utf-8")
    tech = SimpleNamespace(cache_dir=own, cache_from=(other, missing))
    assert [record["n"] for record in sweep._records(tech)] == [1, 2, 3]


def test_uncached_limits_honours_attached_probe_dirs(pdk, tmp_path):
    from longhaul.sweep import PlannedRoute, Point, SolveHistory

    r = default_route(pdk.cfg, pdk.catalog, pdk.stack)
    record = {
        "route": asdict(r), "settings": {}, "status": "met",
        "simulated": 1, "seconds": 0.5, "max_tran_s": 0.5e-9,
        "probe_keys": [{"key": "abc"}],
    }
    planned = PlannedRoute(
        r, (Point(0.5, r.length_um, (("max_tran_ns", 0.5),)),))
    history = SolveHistory([record])
    own = tmp_path / "own"
    other = tmp_path / "other"
    own.mkdir()
    other.mkdir()
    assert history.uncached_limits(
        SimpleNamespace(cache_dir=own), "{}", planned) == 1
    (other / "probes" / "abc").mkdir(parents=True)
    tech = SimpleNamespace(cache_dir=own, cache_from=(other,))
    assert history.uncached_limits(tech, "{}", planned) == 0


def test_solve_history_ignores_the_config_path(pdk):
    """A batch run that used another copy of the same config still counts."""
    from longhaul.sweep import SolveHistory, _settings_key

    r = default_route(pdk.cfg, pdk.catalog, pdk.stack)
    record = {
        "route": asdict(r), "settings": {"config": "/batch/c.toml", "version": "1"},
        "status": "met", "simulated": 1, "seconds": 0.5, "max_tran_s": 0.5e-9,
        "probe_keys": [],
    }
    history = SolveHistory([record])
    ours = _settings_key({"config": "/gui/c.toml", "version": "1"})
    other_version = _settings_key({"config": "/batch/c.toml", "version": "2"})
    assert history._by_route.get((ours, _key_of(r)))
    assert not history._by_route.get((other_version, _key_of(r)))


def _key_of(route):
    from longhaul.sweep import _key

    return _key(asdict(route))

"""The sample probe job (doctor's) and config diagnosis checks."""

import hashlib
import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import cycle_values, fake_tech, patch_runner
from helpers import route as make_route

from longhaul.cache import probe_key
from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.doctor import Check, run_doctor
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import FarmStats, LocalExecutor, ProbeOutcome
from longhaul.farm_worker import run_request
from longhaul.model import end_spec
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.probe import probe_job
from longhaul.sides import SideRoutes
from longhaul.transient import SimulationOutput


def test_probe_job_matches_simulate_key(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    route = replace(make_route(pdk), length_um=1000.0)
    resolved = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, resolved))
    wire = tech.wire(route, end_cell=resolved.cell)
    expected = probe_key(tech, route, 1, wire, end=resolved, netlists=netlists,
                         max_tran_ns=0.5)
    job = probe_job(tech, route, 1, max_tran_ns=0.5)
    assert job.key == expected
    assert job.decks == ("cycle",) and job.retries == 0


def test_probe_job_builds_a_cycle_job_for_any_route(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    route = replace(make_route(pdk), sides=SideRoutes(mode="opposite"))
    job = probe_job(tech, route, 1)
    assert job.decks == ("cycle",) and job.retries == 0


def test_probe_job_touches_no_cache(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path / "cache")
    patch_runner(monkeypatch, tech, _doctor_runner)
    route = replace(make_route(pdk), length_um=1000.0)
    job = probe_job(tech, route, 1, max_tran_ns=0.5)
    staging = tmp_path / "staging"
    staging.mkdir()
    outcome = LocalExecutor(tech.transient_backend).run_probe(job, staging)
    assert outcome.edges["cycle"].output.values["at1_rise"] > 0
    assert not (tmp_path / "cache" / "probes").exists()
    assert not (tmp_path / "cache" / "probes.jsonl").exists()


def _doctor_runner(make_deck, workdir, cancel, retries=6):
    """Canned doctor sample runner: writes the usual files, launches nothing."""
    deck = make_deck(None)
    (workdir / f"{deck.edge}.sp").write_text(deck.text)
    (workdir / f"{deck.edge}.log").write_text("ok")
    values = cycle_values(deck, 20e-12)
    # FakeFarm's mismatch test scales every value by 1.01; keep the previous-edge
    # crossing well inside the quiet region so the scaled sample stays feasible.
    for name in values:
        if name.startswith("pre"):
            values[name] *= 0.5
    return deck, SimulationOutput(values, "ok", 0.01, 1)


def _attempt(edge: str, tstop_s: float) -> dict:
    deck = Deck(text=f"{edge} deck {tstop_s}", edge=edge, n_stages=1,
                tstop_s=tstop_s, names=("delay", "tr_1"), derate=1.0)
    return {"text": deck.text, "n_stages": deck.n_stages, "tstop_s": deck.tstop_s,
            "names": list(deck.names), "optional": [], "derate": deck.derate,
            "tran_step_ps": None, "measures": [], "waveform": [],
            "sha256": hashlib.sha256(deck.text.encode()).hexdigest()}


def test_farm_response_carries_the_host(tmp_path):
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "version": 3, "key": "k", "backend": "ngspice:test",
        "simulator": "ngspice-test",
        "edges": [{"edge": "rise", "attempts": [_attempt("rise", 1e-9)]},
                  {"edge": "fall", "attempts": [_attempt("fall", 1e-9)]}]}))
    response = tmp_path / "response.json"

    def run(deck, workdir, cancel):
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput({name: 1.5 for name in deck.names}, "ok", 0.1, runs=1)

    assert run_request(request, response,
                       backends={"ngspice": (run, lambda: "ngspice-test")}) == 0
    assert json.loads(response.read_text())["host"] == socket.gethostname()


# -- The doctor checks ----------------------------------------------------------


def _demo_copy(tmp_path, *replacements, source="demo.toml"):
    demo_dir = Path(__file__).resolve().parent.parent / "src" / "longhaul" / "demo"
    text = (demo_dir / source).read_text()
    # Two mesh pieces per stage unless the test itself replaces it: doctor
    # checks plumbing (report lines, farm/local agreement), not wire accuracy,
    # and two pieces per stage simulates far faster.
    if not any("mesh" in old for old, _new in replacements):
        text = text.replace('mesh = "auto"', "mesh = 1000000.0", 1)
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new, 1)
    cfg = tmp_path / "doctor.toml"
    cfg.write_text(text)
    for name in ("ihp-sg13cmos5l", "bin"):
        (tmp_path / name).symlink_to(demo_dir / name, target_is_directory=True)
    return cfg


def _lsf_settings(**changes) -> LsfSettings:
    base = LsfSettings(enabled=True, queue="normal", project=None,
                       max_jobs=20, memory_mb=1024, timeout_s=600)
    return replace(base, **changes)


def _patch_tech(monkeypatch, pdk, tmp_path, *, lsf=None):
    tech = fake_tech(pdk, tmp_path / "cache")
    patch_runner(monkeypatch, tech, _doctor_runner)
    if lsf is not None:
        tech.cfg = replace(tech.cfg, execution_lsf=lsf)
    monkeypatch.setattr("longhaul.doctor.load_tech", lambda *a, **k: tech)
    # Hermetic farm commands: the bkill round-trip gets a fake scheduler that
    # ends its job at once (bkill tests substitute their own scripted one).
    monkeypatch.setattr("longhaul.doctor.shutil.which", lambda c: f"/fake/{c}")
    monkeypatch.setattr("longhaul.doctor.LsfScheduler",
                        lambda *a, **k: FakeKillScheduler(["failed"]))
    return tech


def _run(config, **kwargs):
    lines = []
    code = run_doctor(config, emit=lines.append, **kwargs)
    rendered = [item if isinstance(item, str) else f"{item.status} {item.text}"
                for item in lines]
    return code, lines, rendered


def _checks(lines, status):
    return [i for i in lines if isinstance(i, Check) and i.status == status]


class FakeFarm:
    """An LsfExecutor stand-in delegating to the local backend."""

    def __init__(self, backend, *, scale=1.0, error=None, on_run=None, transfer_s=0.25):
        self.backend = backend
        self.scale = scale
        self.error = error
        self.on_run = on_run
        self.transfer_s = transfer_s
        self.seen_cancel = None

    def run_probe(self, job, work_dir, *, progress=None, cancel=None):
        self.seen_cancel = cancel
        if self.on_run is not None:
            self.on_run(cancel)
        if self.error is not None:
            raise self.error
        out = LocalExecutor(self.backend).run_probe(job, work_dir, cancel=cancel)
        if self.scale != 1.0:
            from longhaul.execution import EdgeOutcome

            scaled = {}
            for edge, eo in out.edges.items():
                scaled[edge] = EdgeOutcome(eo.deck, SimulationOutput(
                    {k: v * self.scale for k, v in eo.output.values.items()},
                    log=eo.output.log, seconds=eo.output.seconds, runs=eo.output.runs))
            out = ProbeOutcome(scaled)
        return ProbeOutcome(out.edges, farm=FarmStats(
            job_id="77", submit_name="longhaul-doctor-77", queue_wait_s=1.5,
            runtime_s=2.5, transfer_s=self.transfer_s, host="exec9"))

    def close(self):
        pass


def test_missing_paths_all_reported(tmp_path):
    cfg = _demo_copy(
        tmp_path,
        ("ihp-sg13cmos5l/magic/ihp-sg13cmos5l-extract.tech", "ihp-sg13cmos5l/magic/missing.tech"),
        ("ihp-sg13cmos5l/ngspice/models/cornerMOSlv.lib", "ihp-sg13cmos5l/ngspice/models/missing.lib"))
    _code, lines, _rendered = _run(cfg)
    missing = [c.text for c in _checks(lines, "FAIL") if "does not exist" in c.text]
    assert any(t.startswith("magic_tech:") for t in missing)
    assert any(t.startswith("models[0].path:") for t in missing)


def test_load_failure_skips_sims_keeps_farm_static_checks(tmp_path):
    cfg = _demo_copy(tmp_path, ('mesh = "auto"', "mesh = 0.0"),
                     source="lsf.toml")
    code, _lines, rendered = _run(cfg)
    assert code == 1
    assert any("bsub" in r for r in rendered)  # scheduler-command checks ran
    assert any("skipped" in r for r in rendered)
    assert len([r for r in rendered if "skipped" in r]) >= 2


def test_run_doctor_passes_its_explicit_run_to_load_tech(pdk, tmp_path, monkeypatch):
    from longhaul.run_dir import RunPaths

    tech = _patch_tech(monkeypatch, pdk, tmp_path)
    seen = {}

    def recording_load_tech(config, **kwargs):
        seen.update(kwargs)
        return tech

    monkeypatch.setattr("longhaul.doctor.load_tech", recording_load_tech)
    explicit = RunPaths(root=tmp_path / "umbrella", run_id="doctor-run")
    code, _lines, _rendered = _run(_demo_copy(tmp_path), local_only=True,
                                   run=explicit)
    assert code == 0
    assert seen.get("run") is explicit


def test_doctor_prints_the_wire_rc_line(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    code, _lines, rendered = _run(_demo_copy(tmp_path), local_only=True)
    assert code == 0
    assert any("Wire RC:" in r for r in rendered)


def test_local_sample_prints_delays(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    code, _lines, rendered = _run(_demo_copy(tmp_path), local_only=True)
    assert code == 0
    local = next(r for r in rendered if r.startswith("ok") and "rise" in r)
    assert "fall" in local and "worst" in local and "ns" in local


def _library_with_companion(pdk, tmp_path, companion: Path | None):
    """A cell-netlist stand-in naming a tmiInput sidecar beside itself.

    The deck still runs locally (the option rides on a comment line, which
    staging scans but the simulator ignores); only farm staging needs the
    sidecar file itself.
    """
    lib_dir = tmp_path / "library"
    lib_dir.mkdir()
    source = Path(pdk.cfg.netlists[0]).read_text()
    library = lib_dir / "cells.sp"
    library.write_text(source + '\n* .option tmiInput="missing_sidecar.cfg"\n')
    if companion is not None:
        (lib_dir / "missing_sidecar.cfg").write_text(companion.read_text()
                                                     if companion.exists() else "sidecar\n")
    return library


def _point_netlists_at(monkeypatch, tech, library):
    monkeypatch.setattr(tech, "cell_netlists",
                        lambda cells, cancel=None: {c.name: library for c in cells})


def test_doctor_reports_a_companion_staging_would_leave_behind(
        pdk, tmp_path, monkeypatch):
    library = _library_with_companion(pdk, tmp_path, None)
    tech = _patch_tech(monkeypatch, pdk, tmp_path)
    _point_netlists_at(monkeypatch, tech, library)
    config = _demo_copy(tmp_path)

    code, lines, rendered = _run(config, local_only=True)

    assert code == 1
    fails = _checks(lines, "FAIL")
    assert any("companion" in c.text and "missing_sidecar.cfg" in c.text
               for c in fails), rendered


def test_doctor_passes_when_the_companion_is_staged(
        pdk, tmp_path, monkeypatch):
    marker = tmp_path / "marker.cfg"
    marker.write_text("sidecar\n")
    library = _library_with_companion(pdk, tmp_path, marker)
    tech = _patch_tech(monkeypatch, pdk, tmp_path)
    _point_netlists_at(monkeypatch, tech, library)
    config = _demo_copy(tmp_path)

    code, lines, rendered = _run(config, local_only=True)

    assert code == 0, rendered
    assert any("companion" in c.text for c in _checks(lines, "ok"))


def test_doctor_reports_the_liberty_pool(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    monkeypatch.setattr("longhaul.liberty.available_memory", lambda: 10**12)
    config = _demo_copy(tmp_path)

    code, lines, rendered = _run(config, local_only=True)

    assert code == 0, rendered
    assert any("Liberty pool:" in c.text for c in _checks(lines, "ok"))
    assert any("Liberty skip_kinds: ccsn, output_current" in c.text
               for c in _checks(lines, "ok"))
    assert not [c for c in _checks(lines, "warn") if "ceiling" in c.text]


def test_doctor_warns_when_a_file_estimate_exceeds_the_ceiling(
        pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    # The demo library is 1.72 MB plain: its floor fits 2.7 MB, its
    # all-cells estimate (4.63 MB) does not.
    monkeypatch.setattr("longhaul.liberty.available_memory", lambda: 3_000_000)
    monkeypatch.setattr("longhaul.liberty._process_rss", lambda: 0)
    config = _demo_copy(tmp_path)

    code, lines, rendered = _run(config, local_only=True)

    assert code == 0, rendered  # a warning, not a failure
    assert any("may not fit" in c.text and "estimated peak" in c.text
               for c in _checks(lines, "warn")), rendered
    assert any("Liberty memory ceiling: 2.7 MB" in c.text
               for c in _checks(lines, "ok")), rendered


def test_doctor_reports_a_file_too_large_to_hold_whole_as_streaming(
        pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    monkeypatch.setattr("longhaul.liberty.available_memory", lambda: 1_000_000)
    monkeypatch.setattr("longhaul.liberty._process_rss", lambda: 0)
    config = _demo_copy(tmp_path)

    code, lines, rendered = _run(config, local_only=True)

    assert code == 0, rendered
    assert not _checks(lines, "FAIL"), rendered
    assert any("streams" in c.text and "cells.regex selects" in c.text
               for c in _checks(lines, "ok")), rendered


def test_lsf_disabled_says_not_configured(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    code, _lines, rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any("not configured" in r for r in rendered)


def test_local_flag_skips_farm(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    code, _lines, rendered = _run(_demo_copy(tmp_path), local_only=True)
    assert code == 0
    assert any("skipped (--local)" in r for r in rendered)
    assert not any("bsub" in r for r in rendered)


def test_missing_bsub_fails(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    monkeypatch.setattr("longhaul.doctor.shutil.which",
                        lambda name: None if name == "bsub" else f"/usr/bin/{name}")
    monkeypatch.setattr("longhaul.doctor._farm_executor",
                        lambda settings, tech, **k: (FakeFarm(tech.transient_backend), None))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 1
    assert any("bsub" in c.text for c in _checks(lines, "FAIL"))


def test_unwritable_farm_dir_fails(pdk, tmp_path, monkeypatch):
    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    run.farm_dir.parent.mkdir(parents=True, exist_ok=True)
    run.farm_dir.write_text("x")  # a file where the farm dir must be created
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    monkeypatch.setattr("longhaul.doctor._farm_executor",
                        lambda settings, tech, **k: (FakeFarm(tech.transient_backend), None))
    code, lines, _rendered = _run(_demo_copy(tmp_path), run=run)
    assert code == 1
    assert any("farm dir" in c.text for c in _checks(lines, "FAIL"))


def test_unset_env_name_warns(pdk, tmp_path, monkeypatch):
    name = "LONGHAUL_DOCTOR_MISSING_XYZ"
    monkeypatch.delenv(name, raising=False)
    _patch_tech(monkeypatch, pdk, tmp_path,
                lsf=_lsf_settings(env=(name,)))
    monkeypatch.setattr("longhaul.doctor._farm_executor",
                        lambda settings, tech, **k: (FakeFarm(tech.transient_backend), None))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any(name in c.text for c in _checks(lines, "warn"))


def test_local_filesystem_warns(pdk, tmp_path, monkeypatch):
    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    monkeypatch.setattr(
        "longhaul.doctor._mounts_text",
        lambda: f"proc /proc proc rw 0 0\n/dev/sda1 {tmp_path} ext4 rw 0 0\n")
    monkeypatch.setattr("longhaul.doctor._farm_executor",
                        lambda settings, tech, **k: (FakeFarm(tech.transient_backend), None))
    code, lines, _rendered = _run(_demo_copy(tmp_path), run=run)
    assert code == 0
    assert any("ext4" in c.text and "farm dir" in c.text
               for c in _checks(lines, "warn"))


def test_farm_sample_matches_local(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    monkeypatch.setattr("longhaul.doctor._farm_executor",
                        lambda settings, tech_, **k: (
                            FakeFarm(tech_.transient_backend), None))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    farm_line = next(c.text for c in _checks(lines, "ok") if "job 77" in c.text)
    assert "exec9" in farm_line and "queue" in farm_line and "match" in farm_line


def test_farm_sample_mismatch_warns(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    monkeypatch.setattr(
        "longhaul.doctor._farm_executor",
        lambda settings, tech, **k: (
            FakeFarm(tech.transient_backend, scale=1.01), None))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    warned = next(c.text for c in _checks(lines, "warn") if "job 77" in c.text)
    assert "%" in warned


def test_farm_sample_failure_shows_job_dir_and_log_tail(pdk, tmp_path, monkeypatch):
    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())

    def fail(settings, tech, **kwargs):
        def on_run(cancel):
            job_dir = run.farm_dir / "longhaul-doctor-kept"
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "scheduler.log").write_text(
                "".join(f"log line {i}\n" for i in range(1, 26)))

        return (FakeFarm(tech.transient_backend, on_run=on_run,
                         error=SimulationFailed("the farm job produced no response")),
                None)

    monkeypatch.setattr("longhaul.doctor._farm_executor", fail)
    code, lines, _rendered = _run(_demo_copy(tmp_path), run=run)
    assert code == 1
    failed = next(c.text for c in _checks(lines, "FAIL") if "no response" in c.text)
    assert "longhaul-doctor-kept" in failed
    assert "log line 25" in failed
    assert "log line 1\n" not in failed


def test_doctor_stages_under_the_run_and_packrats_a_failed_farm_sample(
        pdk, tmp_path, monkeypatch, caplog):
    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())

    class FailingFarm(FakeFarm):
        def run_probe(self, job, work_dir, *, progress=None, cancel=None):
            (Path(work_dir) / "staging-marker.txt").write_text("keep me\n")
            raise SimulationFailed("the farm job produced no response")

    monkeypatch.setattr(
        "longhaul.doctor._farm_executor",
        lambda settings, tech, **k: (FailingFarm(tech.transient_backend), None))
    with caplog.at_level(5, logger="longhaul.doctor"):
        code, lines, _r = _run(_demo_copy(tmp_path), run=run)

    assert code == 1
    failed = next(c.text for c in _checks(lines, "FAIL") if "no response" in c.text)
    assert "staging kept at" in failed
    preserved = [p for p in run.logs_dir.iterdir()
                 if p.is_dir() and p.name.startswith("doctor-farm-failed-")]
    assert len(preserved) == 1 and preserved[0].parent == run.logs_dir
    assert (preserved[0] / "staging-marker.txt").read_text() == "keep me\n"
    assert str(preserved[0]) in failed
    # Every doctor check is also in the VERBOSE doctor log.
    messages = [r.getMessage() for r in caplog.records]
    assert any("farm sample job failed" in m for m in messages)
    assert any("local simulation" in m for m in messages)


def test_doctor_uses_the_run_farm_dir(pdk, tmp_path, monkeypatch):
    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings())

    code, lines, _r = _run(_demo_copy(tmp_path), run=run)

    assert code == 0
    assert any(str(run.farm_dir) in c.text and "writable" in c.text
               for c in _checks(lines, "ok"))
    farm_line = next(c.text for c in _checks(lines, "ok") if "job 77" in c.text)
    assert "match" in farm_line
    assert run.farm_dir.is_dir()


class FakeKillScheduler:
    """A scripted LsfScheduler for the bkill round-trip: job 55, canned states."""

    def __init__(self, statuses=(), on_submit=None, *, calls_text: str = "",
                 supports_ptl: bool = False):
        self.statuses = list(statuses)
        self.on_submit = on_submit
        self.submitted = []
        self.cancelled = []
        self._calls_text = calls_text
        self._supports_ptl = supports_ptl

    def supports_pending_limit(self) -> bool:
        return self._supports_ptl

    def calls_text(self) -> str:
        return self._calls_text

    def submit(self, spec, cancel=None):
        self.submitted.append(spec)
        if self.on_submit is not None:
            self.on_submit(spec)
        return "55"

    def status(self, job_id, cancel=None):
        state = self.statuses.pop(0) if self.statuses else "running"
        return state, self.submitted[0].name

    def cancel(self, job_id):
        self.cancelled.append(job_id)


def _patch_kill(monkeypatch, sched, present=("bsub", "bjobs", "bkill")):
    monkeypatch.setattr("longhaul.doctor.shutil.which",
                        lambda c: f"/fake/{c}" if c in present else None)
    monkeypatch.setattr("longhaul.doctor.LsfScheduler", lambda *a, **k: sched)


def _patch_farm(monkeypatch, pdk, tmp_path, settings, **farm_kwargs):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=settings)
    monkeypatch.setattr(
        "longhaul.doctor._farm_executor",
        lambda s, tech, **k: (FakeFarm(tech.transient_backend, **farm_kwargs),
                              None))


def test_doctor_shows_the_bsub_command(pdk, tmp_path, monkeypatch):
    import shlex

    from longhaul.lsf import job_spec, submit_argv
    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    settings = _lsf_settings(select="type==X86_64")
    _patch_farm(monkeypatch, pdk, tmp_path, settings)
    code, lines, _rendered = _run(_demo_copy(tmp_path), run=run)
    assert code == 0
    expected = shlex.join(submit_argv(job_spec(
        settings, name="<job name>", command=("/bin/sh", "<job script>"),
        directory=run.farm_dir / "<job name>", timeout_s=600)))
    assert f"bsub command: {expected}" in lines
    assert "select[type==X86_64]" in expected


def test_doctor_reports_the_staging_mode(pdk, tmp_path, monkeypatch):
    cfg = _demo_copy(tmp_path)
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings())
    code, lines, _r = _run(cfg)
    assert code == 0
    assert any(c.text == "inputs staged into each job" for c in _checks(lines, "ok"))

    _patch_farm(monkeypatch, pdk, tmp_path,
                _lsf_settings(stage_inputs=False))
    code, lines, _r = _run(cfg)
    assert code == 0
    shown = next(c for c in _checks(lines, "ok")
                 if c.text.startswith("inputs read in place (stage_inputs = false)"))
    assert "same absolute path" in shown.text


def test_doctor_reports_the_pilot_setting(pdk, tmp_path, monkeypatch):
    cfg = _demo_copy(tmp_path)
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings(pilot_idle_min=10.0))
    code, lines, _r = _run(cfg)
    assert code == 0
    shown = next(c.text for c in _checks(lines, "ok")
                 if c.text.startswith("LSF pilots:"))
    assert "pilot_idle_min = 10" in shown and "wall cap 12 h" in shown

    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings(pilot_idle_min=0.0))
    code, lines, _r = _run(cfg)
    assert code == 0
    shown = next(c.text for c in _checks(lines, "ok")
                 if c.text.startswith("LSF pilots:"))
    assert "disabled" in shown and "pilot_idle_min = 0" in shown


def test_sample_line_reports_filesystem_lag(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings())
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any(c.text == "response visible 0.25 s after DONE" for c in _checks(lines, "ok"))


def test_slow_filesystem_warns(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings(grace_s=60.0),
                transfer_s=40.0)
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 0
    warned = next(c for c in _checks(lines, "warn") if "response visible" in c.text)
    assert "40 s after DONE" in warned.text and "grace_s" in warned.hint


def _kill_settings(**changes):
    return _lsf_settings(poll_interval_s=0.01, **changes)


def test_bkill_check_kills_its_job(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings())
    sched = FakeKillScheduler(["running", "failed"])
    _patch_kill(monkeypatch, sched)
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any(c.text == "bkill: job 55 ended after kill (EXIT)"
               for c in _checks(lines, "ok"))
    assert sched.cancelled == ["55"]
    submitted = sched.submitted[0]
    assert submitted.name.startswith("longhaul-doctor-kill-")
    assert "sleep 600" in " ".join(submitted.command)


def test_bkill_check_fails_when_the_job_survives(pdk, tmp_path, monkeypatch):
    import types

    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings())
    sched = FakeKillScheduler()  # running forever
    _patch_kill(monkeypatch, sched)
    ticks = iter(range(0, 10_000, 10))
    monkeypatch.setattr("longhaul.doctor.time",
                        types.SimpleNamespace(monotonic=lambda: next(ticks),
                                              sleep=lambda s: None))
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 1
    failed = next(c for c in _checks(lines, "FAIL") if c.text.startswith("bkill: job 55"))
    assert failed.hint == "bkill 55 by hand; check your LSF permissions"


def test_bkill_check_cancel_still_kills(pdk, tmp_path, monkeypatch):
    import threading

    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings())
    token = CancelToken()
    sched = FakeKillScheduler(on_submit=lambda spec: threading.Timer(0.05, token.cancel).start())
    _patch_kill(monkeypatch, sched)
    code, _lines, _r = _run(_demo_copy(tmp_path), cancel=token)
    assert code == 130
    assert sched.cancelled == ["55"]


def test_bkill_check_runs_after_a_failed_sample(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_kill_settings())
    monkeypatch.setattr(
        "longhaul.doctor._farm_executor",
        lambda s, tech, **k: (FakeFarm(
            tech.transient_backend,
            error=SimulationFailed("the farm job produced no response")), None))
    sched = FakeKillScheduler(["failed"])
    _patch_kill(monkeypatch, sched)
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 1
    assert any(c.text.startswith("bkill: job 55") for c in _checks(lines, "ok"))


def test_bkill_check_skipped_without_bkill(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings())
    sched = FakeKillScheduler(["failed"])
    _patch_kill(monkeypatch, sched, present=("bsub", "bjobs"))
    _code, lines, _r = _run(_demo_copy(tmp_path))
    assert sched.submitted == []
    assert not any(c.text.startswith("bkill:") for c in lines if isinstance(c, Check))


def test_doctor_turns_pending_explanations_on(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    seen = []

    def make(settings, tech, explain_pending=False, **kwargs):
        seen.append(explain_pending)
        return FakeFarm(tech.transient_backend), None

    monkeypatch.setattr("longhaul.doctor._farm_executor", make)
    code, _lines, _r = _run(_demo_copy(tmp_path))
    assert code == 0
    assert seen == [True]


def test_doctor_cancel_kills_only_its_job(pdk, tmp_path, monkeypatch):
    import threading

    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    farm = FakeFarm(None)

    def on_run(cancel):
        threading.Timer(0.3, cancel.cancel).start()
        if cancel.wait(10):
            raise Cancelled("cancelled")

    def make(settings, tech, **kwargs):
        farm.backend = tech.transient_backend
        farm.on_run = on_run
        return farm, None

    monkeypatch.setattr("longhaul.doctor._farm_executor", make)
    code, _lines, _rendered = _run(_demo_copy(tmp_path), cancel=CancelToken())
    assert code == 130
    assert farm.seen_cancel is not None and farm.seen_cancel.cancelled


def test_doctor_reports_bsub_ptl_support_and_scheduler_calls(
        pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path,
                _lsf_settings(pilot_pending_limit_min=10.0))
    sched = FakeKillScheduler(
        ["failed"], calls_text="bsub (0 ids) x1, bjobs (1 id) x1",
        supports_ptl=True)
    monkeypatch.setattr("longhaul.doctor.LsfScheduler", lambda *a, **k: sched)
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any("bsub -ptl: supported" in c.text and "pilots get -ptl 10 min" in c.text
               for c in _checks(lines, "ok"))
    assert any(c.text.startswith("scheduler calls during the sample:")
               and "bjobs (1 id) x1" in c.text
               for c in _checks(lines, "ok"))


def test_doctor_warns_when_ptl_is_unsupported(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path,
                _lsf_settings(pilot_pending_limit_min=10.0))
    sched = FakeKillScheduler(["failed"])
    monkeypatch.setattr("longhaul.doctor.LsfScheduler", lambda *a, **k: sched)
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    warned = next(c for c in _checks(lines, "warn")
                  if "does not support -ptl" in c.text)
    assert "pilot_pending_limit_min" in warned.text


def test_doctor_reports_pilot_connect_latency_and_unreadable_collateral(
        pdk, tmp_path, monkeypatch):
    from longhaul.pilot import PilotStats

    class FakePool:
        def __init__(self, *, via_files=0, reason=None, unreadable=None):
            self._via = via_files
            self._reason = reason
            self.unreadable_collateral = unreadable or {}

        def stats(self):
            return PilotStats(running=1, total=1, pending=0, via_files=self._via)

        def fallback_reasons(self):
            return {"pilot-1": self._reason} if self._reason else {}

        def ping(self, timeout_s=2.0):
            return 0.0004

    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    pool = FakePool(unreadable={"/pdk/missing.lib": "pilot-1"})
    monkeypatch.setattr(
        "longhaul.doctor._farm_executor",
        lambda s, tech, **k: (FakeFarm(tech.transient_backend), pool))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 1
    assert any("pilot connect: TCP connected" in c.text
               for c in _checks(lines, "ok"))
    assert any("pilot round-trip latency" in c.text and "0.4 ms" in c.text
               for c in _checks(lines, "ok"))
    failed = next(c for c in _checks(lines, "FAIL")
                  if "collateral path unreadable" in c.text)
    assert "/pdk/missing.lib" in failed.text

    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()
    _patch_tech(monkeypatch, pdk, fallback_dir, lsf=_lsf_settings())
    pool = FakePool(via_files=1, reason="TCP connect failed: refused")
    monkeypatch.setattr(
        "longhaul.doctor._farm_executor",
        lambda s, tech, **k: (FakeFarm(tech.transient_backend), pool))
    code, lines, _rendered = _run(_demo_copy(fallback_dir))
    assert code == 0
    warned = next(c for c in _checks(lines, "warn")
                  if "fell back to files" in c.text)
    assert "TCP connect failed: refused" in warned.text


def test_doctor_fails_fast_on_an_exit_127_pilot_with_the_pool_message(tmp_path):
    from longhaul.doctor import _wait_pilot_start
    from longhaul.pilot import PilotStats

    jobs_dir = tmp_path / "jobs"

    class Pool:
        def __init__(self):
            self.jobs_dir = jobs_dir

        def stats(self):
            return PilotStats(running=0, total=1, pending=1)

        def unconnected_pilots(self):
            return [("1234", "longhaul-pilot-dead")]

    class Scheduler:
        def status_details(self, job_ids):
            return {"1234": ("failed", "longhaul-pilot-dead", 127)}

        def pending_reason(self, job_id, cancel=None):
            return None

    pool = Pool()
    settings = _lsf_settings(timeout_s=0.05)
    with pytest.raises(SimulationFailed) as caught:
        _wait_pilot_start(pool, Scheduler(), settings, lambda _m: None, None)
    text = str(caught.value)
    assert "LSF pilot 1234 exited 127 before connecting" in text
    assert "exit 127 usually means the command was not found on the " \
           "execution host" in text
    assert f"scheduler log {jobs_dir / 'longhaul-pilot-dead' / 'scheduler.log'}" \
        in text


def test_doctor_waits_for_a_slow_bsub_before_asking_why_a_pilot_pends(tmp_path):
    """The grace period counts from the submission, not from before bsub returns."""
    import time

    from longhaul.doctor import _wait_pilot_start
    from longhaul.pilot import PilotStats

    started = time.monotonic()

    class Pool:
        jobs_dir = tmp_path / "jobs"

        def stats(self):
            return PilotStats(running=0, total=1, pending=0)

        def unconnected_pilots(self):
            submitted = time.monotonic() - started > 1.3
            return [("12", "longhaul-pilot-slow")] if submitted else []

    class Scheduler:
        def status_details(self, job_ids):
            return {"12": ("pending", "longhaul-pilot-slow", None)}

        def pending_reason(self, job_id, cancel=None):
            return "no host matches select"

    said = []
    reason = _wait_pilot_start(
        Pool(), Scheduler(), _lsf_settings(timeout_s=5), said.append, None)
    assert reason == "no host matches select"
    assert said == ["LSF pilot job 12: pending: no host matches select"]


def test_doctor_names_a_pending_limit_kill(tmp_path):
    from longhaul.doctor import _wait_pilot_start
    from longhaul.pilot import PilotStats

    class Pool:
        def __init__(self):
            self.jobs_dir = tmp_path / "jobs"

        def stats(self):
            return PilotStats(running=0, total=1, pending=1)

        def unconnected_pilots(self):
            return [("1234", "longhaul-pilot-pendlim")]

    class Scheduler:
        def status_details(self, job_ids):
            return {"1234": ("failed", "longhaul-pilot-pendlim", None)}

        def exit_reason(self, job_id, cancel=None):
            return "pending time limit reached"

        def pending_reason(self, job_id, cancel=None):
            return None

    with pytest.raises(SimulationFailed) as caught:
        _wait_pilot_start(
            Pool(), Scheduler(), _lsf_settings(timeout_s=0.05),
            lambda _m: None, None)
    text = str(caught.value)
    assert "was killed before connecting: pending time limit reached" in text
    assert "exited" not in text.split("scheduler log", 1)[0]


def test_doctor_farm_executor_uses_one_pilot_pool_when_pilots_are_on(
        pdk, tmp_path, monkeypatch):
    from longhaul.doctor import _Farm, _farm_executor
    from longhaul.run_dir import RunPaths

    created = {}

    class FakePool:
        def __init__(self, settings, farm_dir, **kwargs):
            created["settings"] = settings
            created["farm_dir"] = farm_dir
            created["pool_kwargs"] = kwargs

        def start(self):
            created["started"] = True

    class FakePilotExecutor:
        def __init__(self, settings, pool, **kwargs):
            created["executor_settings"] = settings
            created["pool"] = pool

    monkeypatch.setattr("longhaul.pilot.PilotPool", FakePool)
    monkeypatch.setattr("longhaul.pilot.PilotExecutor", FakePilotExecutor)
    tech = _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings())
    run = RunPaths(root=tmp_path / "umbrella", run_id="doctor-test")
    executor, pool = _farm_executor(
        tech.cfg.execution_lsf, tech, farm=_Farm(True, run.farm_dir, ()),
        run=run, scheduler=object(), explain_pending=True)
    assert isinstance(executor, FakePilotExecutor)
    assert pool is created["pool"]
    assert created["settings"].max_jobs == 1
    assert created["started"] is True
    assert created["farm_dir"] == run.farm_dir


@pytest.mark.slow
def test_doctor_end_to_end_on_the_emulator(tmp_path, monkeypatch):
    """The real farm path against the lsf-emulator, like the scheduler test:
    skip when the emulator or its daemon is unavailable."""
    import os
    import shutil
    import subprocess
    import sys
    import time

    from longhaul.cache import default_cache_dir
    from longhaul.lsf import JobSpec, LsfScheduler

    bindir = Path(sys.executable).parent
    if not (bindir / "bsub").exists():
        found = shutil.which("bsub")
        if found is None:
            pytest.skip("lsf-emulator binaries not installed (dev dependency)")
        bindir = Path(found).parent
    monkeypatch.setenv("LSF_EMULATOR_ROOT", str(tmp_path / "lsfem-root"))
    monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])

    def probe_cache_snapshot():
        cache = default_cache_dir()
        snapshot = {}
        for base in (cache / "probes",):
            if base.is_dir():
                for path in sorted(base.rglob("*")):
                    if path.is_file():
                        snapshot[str(path.relative_to(cache))] = path.read_bytes()
        journal = cache / "probes.jsonl"
        if journal.is_file():
            snapshot["probes.jsonl"] = journal.read_bytes()
        return snapshot

    sched = LsfScheduler()
    try:
        try:
            job_id = sched.submit(JobSpec(
                name="longhaul-doctor-emulator-check", command=("/bin/sh", "-c", "true"),
                queue="normal", project=None, slots=1, memory_mb=1024,
                memory_limit_mb=None, wall_minutes=1,
                log_path=tmp_path / "scheduler.log", cwd=tmp_path))
        except SimulationFailed as error:
            pytest.skip(f"emulator daemon unavailable: {error}")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status, _name = sched.status(job_id)
            if status in ("done", "failed", "gone"):
                break
            time.sleep(0.1)
        if status != "done":
            pytest.skip(f"emulator probe job did not complete: {status}")

        cfg = _demo_copy(tmp_path,
                         ("poll_interval_s = 0.5", "poll_interval_s = 0.1"),
                         source="lsf.toml")
        before = probe_cache_snapshot()
        code, lines, _rendered = _run(cfg)
        assert code == 0
        farm_line = next(c.text for c in _checks(lines, "ok") if "job " in c.text
                         and "queue" in c.text)
        assert "match" in farm_line
        assert probe_cache_snapshot() == before
        assert any(c.text.startswith("bkill: job") and "ended after kill" in c.text
                   for c in _checks(lines, "ok"))

        # The unstaged variant: jobs read the vendored files in place.
        demo_dir = Path(__file__).resolve().parent.parent / "src" / "longhaul" / "demo"
        text = (demo_dir / "lsf.toml").read_text()
        text = text.replace("poll_interval_s = 0.5",
                            "poll_interval_s = 0.1\nstage_inputs = false")
        unstaged = tmp_path / "doctor-unstaged.toml"
        unstaged.write_text(text)
        code, lines, _rendered = _run(unstaged)
        assert code == 0
        farm_line = next(c.text for c in _checks(lines, "ok") if "job " in c.text
                         and "queue" in c.text)
        assert "match" in farm_line
        assert any(c.text.startswith("inputs read in place (stage_inputs = false)")
                   for c in _checks(lines, "ok"))
        assert probe_cache_snapshot() == before
    finally:
        try:
            subprocess.run([str(bindir / "lsf-emulator"), "daemon", "stop"],
                           capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _emulated_env(tmp_path, monkeypatch, *, hidden=()):
    """A private emulator instance: queue normal on emulated host exec01.

    Probe-submits one trivial job so an environment whose daemon refuses
    emulated hosts (no unshare/namespaces) skips instead of failing. The
    caller stops the daemon with _stop_emulator in a finally block.
    """
    import os
    import shutil
    import sys
    import time

    from longhaul.lsf import JobSpec, LsfScheduler

    bindir = Path(sys.executable).parent
    if not (bindir / "bsub").exists():
        found = shutil.which("bsub")
        if found is None:
            pytest.skip("lsf-emulator binaries not installed (dev dependency)")
        bindir = Path(found).parent
    root = tmp_path / "lsfem-root"
    conf = root / "conf"
    conf.mkdir(parents=True)
    hidden_text = "(" + " ".join(str(p) for p in hidden) + ")" if hidden else "()"
    (conf / "lsb.hosts").write_text(
        "Begin Host\n"
        "HOST_NAME MXJ EMULATED TYPE NCPUS MAXMEM RESOURCES HIDDEN_PATHS\n"
        f"exec01 4 Y X86_64 4 8192 () {hidden_text}\n"
        "End Host\n")
    (conf / "lsb.queues").write_text(
        "Begin Queue\nQUEUE_NAME = normal\nHOSTS = exec01\nEnd Queue\n")
    monkeypatch.setenv("LSF_EMULATOR_ROOT", str(root))
    monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])

    sched = LsfScheduler()
    try:
        job_id = sched.submit(JobSpec(
            name="longhaul-doctor-emulator-probe", command=("/bin/sh", "-c", "true"),
            queue="normal", project=None, slots=1, memory_mb=1024,
            memory_limit_mb=None, wall_minutes=1,
            log_path=tmp_path / "probe.log", cwd=tmp_path))
    except SimulationFailed as error:
        _stop_emulator(bindir)
        pytest.skip(f"emulator refuses emulated hosts here: {error}")
    deadline = time.monotonic() + 30
    status = ""
    while time.monotonic() < deadline:
        status, _name = sched.status(job_id)
        if status in ("done", "failed", "gone"):
            break
        time.sleep(0.1)
    if status != "done":
        _stop_emulator(bindir)
        pytest.skip(f"emulated probe job did not complete: {status}")
    return bindir


def _stop_emulator(bindir):
    import subprocess

    try:
        subprocess.run([str(bindir / "lsf-emulator"), "daemon", "stop"],
                       capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _assert_no_pending_jobs(bindir):
    import subprocess

    out = subprocess.run([str(bindir / "bjobs"), "-a", "-o", "JOBID STAT JOB_NAME",
                          "-noheader"],
                         capture_output=True, text=True, timeout=30, check=False)
    if out.returncode != 0:  # -noheader unsupported: headed form
        out = subprocess.run([str(bindir / "bjobs"), "-a", "-o", "JOBID STAT JOB_NAME"],
                             capture_output=True, text=True, timeout=30, check=False)
    stuck = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("PEND", "RUN") and "longhaul" in line:
            stuck.append(line)
    assert not stuck, stuck


def _emulated_cfg(tmp_path, *extra):
    return _demo_copy(tmp_path, *extra, source="lsf.toml")


def _farm_ok_line(lines):
    return next(c.text for c in _checks(lines, "ok") if "job " in c.text
                and "queue" in c.text)


@pytest.mark.slow
def test_doctor_emulated_host_runs_elsewhere(tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch)
    try:
        code, lines, _r = _run(_emulated_cfg(tmp_path))
        assert code == 0
        farm_line = _farm_ok_line(lines)
        assert "on exec01" in farm_line and "match" in farm_line
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_doctor_select_satisfied(tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch)
    try:
        cfg = _emulated_cfg(tmp_path,
                            ("poll_interval_s = 0.5",
                             'poll_interval_s = 0.5\nselect = "type==X86_64"'))
        code, lines, _r = _run(cfg)
        assert code == 0
        assert "match" in _farm_ok_line(lines)
        assert any(isinstance(ln, str) and "bsub command:" in ln
                   and "select[type==X86_64]" in ln for ln in lines)
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_doctor_select_unsatisfiable(tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch)
    try:
        cfg = _emulated_cfg(tmp_path,
                            ("timeout_s = 600", "timeout_s = 3"),
                            ("poll_interval_s = 0.5",
                             'poll_interval_s = 0.1\nselect = "type==SPARC"'))
        code, lines, _r = _run(cfg)
        assert code == 1
        pending = [ln for ln in lines if isinstance(ln, str) and ": pending:" in ln]
        assert pending, lines
        reason = pending[0].split(": pending: ", 1)[1]
        failed = next(c for c in _checks(lines, "FAIL") if "timed out" in c.text)
        assert reason in failed.text
        assert failed.hint == "the job never started: check queue, project and select"
        assert any(c.text.startswith("bkill: job") and "ended after kill" in c.text
                   for c in _checks(lines, "ok"))
        _assert_no_pending_jobs(bindir)
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_doctor_hidden_farm_dir_still_runs_over_tcp_pilots(tmp_path, monkeypatch):
    # TCP pilots bootstrap inline (#85): an execution host that cannot see the
    # run root still connects and runs the sample; doctor only warns.
    from longhaul.run_dir import current_run_paths

    farm_dir = current_run_paths().farm_dir
    farm_dir.mkdir(parents=True, exist_ok=True)
    bindir = _emulated_env(tmp_path, monkeypatch, hidden=(farm_dir,))
    try:
        code, lines, rendered = _run(_emulated_cfg(tmp_path))
        assert code == 0, [c.text for c in _checks(lines, "FAIL")]
        assert any("pilot connect: TCP connected" in c.text
                   for c in _checks(lines, "ok"))
        assert not any("farm sample job failed" in c.text
                       for c in _checks(lines, "FAIL"))
        assert not any("Traceback" in r for r in rendered)
        _assert_no_pending_jobs(bindir)
    finally:
        _stop_emulator(bindir)


def _vendored_pdk():
    demo = Path(__file__).resolve().parent.parent / "src" / "longhaul" / "demo"
    return (demo / "ihp-sg13cmos5l").resolve()


@pytest.mark.slow
def test_doctor_hidden_pdk_pilot_fails_naming_unreadable_collateral(
        tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch, hidden=(_vendored_pdk(),))
    try:
        cfg = _emulated_cfg(tmp_path,
                            ("poll_interval_s = 0.5",
                             "poll_interval_s = 0.5\nstage_inputs = true"))
        code, lines, _r = _run(cfg)
        assert code == 1
        unreadable = [c for c in _checks(lines, "FAIL")
                      if "collateral path unreadable" in c.text]
        assert unreadable
        assert any("cornerMOSlv.lib" in c.text for c in unreadable)
        failed = next(c for c in _checks(lines, "FAIL")
                      if "farm sample job failed" in c.text)
        assert "farm directory" in failed.hint
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_doctor_hidden_pdk_staged_passes_on_the_one_job_path(
        tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch, hidden=(_vendored_pdk(),))
    try:
        cfg = _emulated_cfg(tmp_path,
                            ("poll_interval_s = 0.5",
                             "poll_interval_s = 0.5\nstage_inputs = true"),
                            ("# pilot_idle_min = 10.0", "pilot_idle_min = 0.0"))
        code, lines, _r = _run(cfg)
        assert code == 0
        assert "match" in _farm_ok_line(lines)
    finally:
        _stop_emulator(bindir)


@pytest.mark.slow
def test_doctor_hidden_pdk_unstaged_fails(tmp_path, monkeypatch):
    bindir = _emulated_env(tmp_path, monkeypatch, hidden=(_vendored_pdk(),))
    try:
        cfg = _emulated_cfg(tmp_path,
                            ("poll_interval_s = 0.5",
                             "poll_interval_s = 0.5\nstage_inputs = false"))
        code, lines, _r = _run(cfg)
        assert code == 1
        failed = next(c for c in _checks(lines, "FAIL")
                      if "farm sample job failed" in c.text)
        assert "stage_inputs" in failed.hint
    finally:
        _stop_emulator(bindir)


def test_cli_doctor_exit_status(pdk, tmp_path, monkeypatch, capsys):
    from longhaul.cli import main

    def fake_doctor(config, *, local_only=False, emit, cancel=None):
        emit(Check("FAIL", "something is wrong", "fix it"))
        emit("done")
        return 1

    monkeypatch.setattr("longhaul.cli.run_doctor", fake_doctor)
    assert main(["doctor", "--config", "cfg.toml"]) == 1
    out = capsys.readouterr().out
    assert "FAIL something is wrong" in out
    assert "hint: fix it" in out

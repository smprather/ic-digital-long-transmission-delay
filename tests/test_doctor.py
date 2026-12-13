"""The sample probe job (doctor's) and config diagnosis checks."""

import hashlib
import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import fake_tech
from helpers import route as make_route

from longhaul.cache import probe_key
from longhaul.config import LsfSettings
from longhaul.deck import Deck, end_spec
from longhaul.doctor import Check, run_doctor
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import FarmStats, LocalExecutor, ProbeOutcome
from longhaul.farm_worker import run_request
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.probe import probe_job
from longhaul.sides import Aggressor, SideRoutes
from longhaul.transient import SimulationOutput


def test_probe_job_matches_simulate_key(tech):
    route = replace(make_route(tech), length_um=1000.0)
    resolved = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, resolved))
    wire = tech.wire(route, end_cell=resolved.cell)
    expected = probe_key(tech, route, 1, wire, end=resolved, netlists=netlists,
                         max_tran_ns=0.5)
    job = probe_job(tech, route, 1, max_tran_ns=0.5)
    assert job.key == expected
    assert job.decks == ("rise", "fall")


def test_probe_job_refuses_an_active_route(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    route = replace(make_route(pdk), sides=SideRoutes(
        active=True, left=Aggressor("opposite")))
    with pytest.raises(ValueError, match="lumped"):
        probe_job(tech, route, 1)


def test_probe_job_touches_no_cache(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    route = replace(make_route(pdk), length_um=1000.0)
    job = probe_job(tech, route, 1, max_tran_ns=0.5)
    staging = tmp_path / "staging"
    staging.mkdir()
    outcome = LocalExecutor(tech.transient_backend).run_probe(job, staging)
    assert outcome.edges["rise"].output.values["delay"] > 0
    assert not (tmp_path / "cache" / "probes").exists()
    assert not (tmp_path / "cache" / "probes.jsonl").exists()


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
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new, 1)
    cfg = tmp_path / "doctor.toml"
    cfg.write_text(text)
    for name in ("ihp-sg13cmos5l", "bin"):
        (tmp_path / name).symlink_to(demo_dir / name, target_is_directory=True)
    return cfg


def _lsf_settings(work_dir: Path, **changes) -> LsfSettings:
    base = LsfSettings(enabled=True, queue="normal", project=None, work_dir=work_dir,
                       max_jobs=20, memory_mb=1024, timeout_s=600)
    return replace(base, **changes)


def _patch_tech(monkeypatch, pdk, tmp_path, *, lsf=None):
    tech = fake_tech(pdk, tmp_path / "cache")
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
    cfg = _demo_copy(tmp_path, ("pi_per_span = 8", "pi_per_span = 0"),
                     source="lsf.toml")
    code, _lines, rendered = _run(cfg)
    assert code == 1
    assert any("bsub" in r for r in rendered)  # scheduler-command checks ran
    assert any("skipped" in r for r in rendered)
    assert len([r for r in rendered if "skipped" in r]) >= 2


def test_local_sample_prints_delays(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    code, _lines, rendered = _run(_demo_copy(tmp_path), local_only=True)
    assert code == 0
    local = next(r for r in rendered if r.startswith("ok") and "rise" in r)
    assert "fall" in local and "worst" in local and "ns" in local


def test_lsf_disabled_says_not_configured(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path)
    code, _lines, rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any("not configured" in r for r in rendered)


def test_local_flag_skips_farm(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(tmp_path / "work"))
    code, _lines, rendered = _run(_demo_copy(tmp_path), local_only=True)
    assert code == 0
    assert any("skipped (--local)" in r for r in rendered)
    assert not any("bsub" in r for r in rendered)


def test_missing_bsub_fails(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(tmp_path / "work"))
    monkeypatch.setattr("longhaul.doctor.shutil.which",
                        lambda name: None if name == "bsub" else f"/usr/bin/{name}")
    monkeypatch.setattr("longhaul.doctor._lsf_executor",
                        lambda settings, tech: FakeFarm(tech.transient_backend))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 1
    assert any("bsub" in c.text for c in _checks(lines, "FAIL"))


def test_unwritable_work_dir_fails(pdk, tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(blocker))
    monkeypatch.setattr("longhaul.doctor._lsf_executor",
                        lambda settings, tech: FakeFarm(tech.transient_backend))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 1
    assert any("work_dir" in c.text for c in _checks(lines, "FAIL"))


def test_unset_env_name_warns(pdk, tmp_path, monkeypatch):
    name = "LONGHAUL_DOCTOR_MISSING_XYZ"
    monkeypatch.delenv(name, raising=False)
    _patch_tech(monkeypatch, pdk, tmp_path,
                lsf=_lsf_settings(tmp_path / "work", env=(name,)))
    monkeypatch.setattr("longhaul.doctor._lsf_executor",
                        lambda settings, tech: FakeFarm(tech.transient_backend))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any(name in c.text for c in _checks(lines, "warn"))


def test_local_filesystem_warns(pdk, tmp_path, monkeypatch):
    work = tmp_path / "work"
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(work))
    monkeypatch.setattr(
        "longhaul.doctor._mounts_text",
        lambda: f"proc /proc proc rw 0 0\n/dev/sda1 {tmp_path} ext4 rw 0 0\n")
    monkeypatch.setattr("longhaul.doctor._lsf_executor",
                        lambda settings, tech: FakeFarm(tech.transient_backend))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any("ext4" in c.text for c in _checks(lines, "warn"))


def test_farm_sample_matches_local(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(tmp_path / "work"))
    monkeypatch.setattr("longhaul.doctor._lsf_executor",
                        lambda settings, tech_: FakeFarm(tech_.transient_backend))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    farm_line = next(c.text for c in _checks(lines, "ok") if "job 77" in c.text)
    assert "exec9" in farm_line and "queue" in farm_line and "match" in farm_line


def test_farm_sample_mismatch_warns(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(tmp_path / "work"))
    monkeypatch.setattr(
        "longhaul.doctor._lsf_executor",
        lambda settings, tech: FakeFarm(tech.transient_backend, scale=1.01))
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    warned = next(c.text for c in _checks(lines, "warn") if "job 77" in c.text)
    assert "%" in warned


def test_farm_sample_failure_shows_job_dir_and_log_tail(pdk, tmp_path, monkeypatch):
    work = tmp_path / "work"
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(work))

    def fail(settings, tech):
        def on_run(cancel):
            job_dir = work / "longhaul-doctor-kept"
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "scheduler.log").write_text(
                "".join(f"log line {i}\n" for i in range(1, 26)))

        return FakeFarm(tech.transient_backend, on_run=on_run,
                        error=SimulationFailed("the farm job produced no response"))

    monkeypatch.setattr("longhaul.doctor._lsf_executor", fail)
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 1
    failed = next(c.text for c in _checks(lines, "FAIL") if "no response" in c.text)
    assert "longhaul-doctor-kept" in failed
    assert "log line 25" in failed
    assert "log line 1\n" not in failed


class FakeKillScheduler:
    """A scripted LsfScheduler for the bkill round-trip: job 55, canned states."""

    def __init__(self, statuses=(), on_submit=None):
        self.statuses = list(statuses)
        self.on_submit = on_submit
        self.submitted = []
        self.cancelled = []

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
        "longhaul.doctor._lsf_executor",
        lambda s, tech: FakeFarm(tech.transient_backend, **farm_kwargs))


def test_doctor_shows_the_bsub_command(pdk, tmp_path, monkeypatch):
    import shlex

    from longhaul.lsf import job_spec, submit_argv

    work = tmp_path / "work"
    settings = _lsf_settings(work, select="type==X86_64")
    _patch_farm(monkeypatch, pdk, tmp_path, settings)
    code, lines, _rendered = _run(_demo_copy(tmp_path))
    assert code == 0
    expected = shlex.join(submit_argv(job_spec(
        settings, name="<job name>", command=("/bin/sh", "<job script>"),
        directory=work / "<job name>", timeout_s=600)))
    assert f"bsub command: {expected}" in lines
    assert "select[type==X86_64]" in expected


def test_doctor_reports_the_staging_mode(pdk, tmp_path, monkeypatch):
    cfg = _demo_copy(tmp_path)
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings(tmp_path / "work"))
    code, lines, _r = _run(cfg)
    assert code == 0
    assert any(c.text == "inputs staged into each job" for c in _checks(lines, "ok"))

    _patch_farm(monkeypatch, pdk, tmp_path,
                _lsf_settings(tmp_path / "work", stage_inputs=False))
    code, lines, _r = _run(cfg)
    assert code == 0
    shown = next(c for c in _checks(lines, "ok")
                 if c.text.startswith("inputs read in place (stage_inputs = false)"))
    assert "same absolute path" in shown.text


def test_sample_line_reports_filesystem_lag(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings(tmp_path / "work"))
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 0
    assert any(c.text == "response visible 0.25 s after DONE" for c in _checks(lines, "ok"))


def test_slow_filesystem_warns(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _lsf_settings(tmp_path / "work", grace_s=60.0),
                transfer_s=40.0)
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 0
    warned = next(c for c in _checks(lines, "warn") if "response visible" in c.text)
    assert "40 s after DONE" in warned.text and "grace_s" in warned.hint


def _kill_settings(tmp_path, **changes):
    return _lsf_settings(tmp_path / "work", poll_interval_s=0.01, **changes)


def test_bkill_check_kills_its_job(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings(tmp_path))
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

    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings(tmp_path))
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

    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings(tmp_path))
    token = CancelToken()
    sched = FakeKillScheduler(on_submit=lambda spec: threading.Timer(0.05, token.cancel).start())
    _patch_kill(monkeypatch, sched)
    code, _lines, _r = _run(_demo_copy(tmp_path), cancel=token)
    assert code == 130
    assert sched.cancelled == ["55"]


def test_bkill_check_runs_after_a_failed_sample(pdk, tmp_path, monkeypatch):
    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_kill_settings(tmp_path))
    monkeypatch.setattr(
        "longhaul.doctor._lsf_executor",
        lambda s, tech: FakeFarm(tech.transient_backend,
                                 error=SimulationFailed("the farm job produced no response")))
    sched = FakeKillScheduler(["failed"])
    _patch_kill(monkeypatch, sched)
    code, lines, _r = _run(_demo_copy(tmp_path))
    assert code == 1
    assert any(c.text.startswith("bkill: job 55") for c in _checks(lines, "ok"))


def test_bkill_check_skipped_without_bkill(pdk, tmp_path, monkeypatch):
    _patch_farm(monkeypatch, pdk, tmp_path, _kill_settings(tmp_path))
    sched = FakeKillScheduler(["failed"])
    _patch_kill(monkeypatch, sched, present=("bsub", "bjobs"))
    _code, lines, _r = _run(_demo_copy(tmp_path))
    assert sched.submitted == []
    assert not any(c.text.startswith("bkill:") for c in lines if isinstance(c, Check))


def test_doctor_cancel_kills_only_its_job(pdk, tmp_path, monkeypatch):
    import threading

    _patch_tech(monkeypatch, pdk, tmp_path, lsf=_lsf_settings(tmp_path / "work"))
    farm = FakeFarm(None)

    def on_run(cancel):
        threading.Timer(0.3, cancel.cancel).start()
        if cancel.wait(10):
            raise Cancelled("cancelled")

    def make(settings, tech):
        farm.backend = tech.transient_backend
        farm.on_run = on_run
        return farm

    monkeypatch.setattr("longhaul.doctor._lsf_executor", make)
    code, _lines, _rendered = _run(_demo_copy(tmp_path), cancel=CancelToken())
    assert code == 130
    assert farm.seen_cancel is not None and farm.seen_cancel.cancelled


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

        work = tmp_path / "work"
        cfg = _demo_copy(
            tmp_path,
            ('work_dir = "/tmp/longhaul-lsf-work"', f'work_dir = "{work}"'),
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
        text = text.replace('work_dir = "/tmp/longhaul-lsf-work"', f'work_dir = "{work}"')
        text = text.replace("poll_interval_s = 0.5",
                            "poll_interval_s = 0.5\nstage_inputs = false")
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

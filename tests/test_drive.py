"""Measured cell drive resistance: deck, executor, cache, cache-from and failures."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from helpers import fake_tech

from longhaul import drive
from longhaul.config import LsfSettings
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.execution import EdgeOutcome, ProbeOutcome
from longhaul.farm_worker import run_request
from longhaul.lsf import LsfExecutor, Scheduler
from longhaul.ngspice import RunOutput
from longhaul.transient import SimulationOutput

R_RISE = 120.0
R_FALL = 180.0
OFFSET_RISE = 1.2e-10
OFFSET_FALL = 2.1e-10


def _load(text: str, name: str) -> float:
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == name:
            return float(parts[3])
    raise AssertionError(f"no load {name} in deck")


def _linear_values(deck, *, inverting=False):
    c1, c2 = _load(deck.text, "C1"), _load(deck.text, "C2")
    in_rise, in_fall = 1.0e-9, 5.0e-9
    if inverting:
        rise_from, fall_from = in_fall, in_rise
    else:
        rise_from, fall_from = in_rise, in_fall
    return {
        "in_rise": in_rise,
        "in_fall": in_fall,
        "o1_rise": rise_from + OFFSET_RISE + R_RISE * c1,
        "o2_rise": rise_from + OFFSET_RISE + R_RISE * c2,
        "o1_fall": fall_from + OFFSET_FALL + R_FALL * c1,
        "o2_fall": fall_from + OFFSET_FALL + R_FALL * c2,
    }


class RecordingExecutor:
    """A stand-in study executor: records each drive job and returns linear values."""

    def __init__(self, *, inverting=False, fail=False, runner=None):
        self.jobs = []
        self.decks = []
        self.progresses = []
        self.inverting = inverting
        self.fail = fail
        self.runner = runner

    def run_probe(self, job, work_dir, *, progress=None, cancel=None):
        self.jobs.append(job)
        self.progresses.append(progress)
        deck = job.make_deck(job.decks[0], None)
        self.decks.append(deck)
        if self.runner is not None:
            values = self.runner(deck, work_dir, cancel)
        elif self.fail:
            (Path(work_dir) / f"{deck.edge}.log").write_text("drive failed")
            raise SimulationFailed(
                "measurement missing", [Path(work_dir) / f"{deck.edge}.log"])
        else:
            values = _linear_values(deck, inverting=self.inverting)
        return ProbeOutcome({deck.edge: EdgeOutcome(
            deck, SimulationOutput(values, "ok", 0.01, 1))})

    def close(self):
        pass


def test_the_drive_deck_uses_a_predriver_and_two_loads(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    executor = RecordingExecutor()
    ohms = drive.cell_drive_ohms(tech, cell, executor=executor)
    assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
    assert len(executor.jobs) == 1
    deck = executor.decks[0]
    text = deck.text
    assert deck.edge == "drive"
    assert {"in_rise", "in_fall", "o1_rise", "o1_fall", "o2_rise", "o2_fall"} == set(deck.names)
    # Two copies of the cell drive 4*Cin and 16*Cin lumped loads.
    assert text.count(f" {cell.name}") >= 3  # pre-driver plus the two test cells
    assert _load(text, "C1") == pytest.approx(4 * cell.input_cap_f, rel=1e-9, abs=0.0)
    assert _load(text, "C2") == pytest.approx(16 * cell.input_cap_f, rel=1e-9, abs=0.0)
    # The pre-driver input is an ideal ramp of solve.stimulus_ramp_ns.
    assert f"{(pdk.cfg.stimulus_ramp_ns * 1e-9):.12g}" in text
    assert "TEMP=" in text and ".lib" in text and ".include" in text


def test_the_slope_uses_the_larger_edge(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    assert drive.cell_drive_ohms(tech, cell, executor=RecordingExecutor()) == pytest.approx(
        R_FALL, rel=1e-12, abs=0.0)


def test_an_inverting_cell_measures_from_the_opposite_predriver_edge(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "inv", 4)
    assert cell.inverting

    def runner(deck, workdir, cancel):
        assert "inverted" in deck.text.lower() or "inverting" in deck.text.lower()
        return _linear_values(deck, inverting=True)

    executor = RecordingExecutor(runner=runner)
    assert drive.cell_drive_ohms(tech, cell, executor=executor) == pytest.approx(
        R_FALL, rel=1e-12, abs=0.0)


def test_drive_is_cached_and_reused_through_cache_from(pdk, tmp_path):
    executor = RecordingExecutor()
    cell = pdk.catalog.get("std", "buf", 4)
    tech_a = fake_tech(pdk, tmp_path / "run-a" / "cache")
    ohms = drive.cell_drive_ohms(tech_a, cell, executor=executor)
    assert len(executor.jobs) == 1
    files = list((tech_a.cache_dir / "drive").glob("*.json"))
    assert len(files) == 1
    assert drive.cell_drive_ohms(tech_a, cell, executor=executor) == ohms
    assert len(executor.jobs) == 1

    attached_before = {path: path.read_bytes()
                       for path in (tech_a.cache_dir / "drive").glob("*.json")}
    tech_b = fake_tech(pdk, tmp_path / "run-b" / "cache")
    tech_b.cache_from = (tech_a.cache_dir,)
    hit_executor = RecordingExecutor()
    assert drive.cell_drive_ohms(tech_b, cell, executor=hit_executor) == ohms
    assert hit_executor.jobs == []  # a drive cache hit starts no job
    # The attached measurement is read-only: it is not copied into this run.
    assert not (tech_b.cache_dir / "drive").exists()
    assert {path: path.read_bytes()
            for path in (tech_a.cache_dir / "drive").glob("*.json")} == attached_before


def test_a_changed_drive_setting_misses_the_cache(pdk, tmp_path):
    executor = RecordingExecutor()
    cell = pdk.catalog.get("std", "buf", 4)
    tech = fake_tech(pdk, tmp_path)
    drive.cell_drive_ohms(tech, cell, executor=executor)
    tech.cfg = replace(tech.cfg, stimulus_ramp_ns=0.05)
    drive.cell_drive_ohms(tech, cell, executor=executor)
    assert len(executor.jobs) == 2
    assert len(list((tech.cache_dir / "drive").glob("*.json"))) == 2


def test_concurrent_requests_measure_a_cell_once(pdk, tmp_path):
    import threading
    entered = threading.Event()
    release = threading.Event()

    def runner(deck, workdir, cancel):
        entered.set()
        release.wait(5)
        return _linear_values(deck)

    executor = RecordingExecutor(runner=runner)
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(drive.cell_drive_ohms, tech, cell, executor=executor)
        assert entered.wait(5)
        second = pool.submit(drive.cell_drive_ohms, tech, cell, executor=executor)
        release.set()
        assert first.result(timeout=5) == second.result(timeout=5)
    assert len(executor.jobs) == 1


def test_the_drive_job_carries_the_configured_deck_timeout_and_progress(pdk, tmp_path):
    executor = RecordingExecutor()
    progress_calls = []

    def progress(message):
        progress_calls.append(message)

    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    tech.cfg = replace(tech.cfg, deck_timeout_min=0.0)
    drive.cell_drive_ohms(tech, cell, executor=executor, progress=progress)
    assert executor.jobs[0].deck_timeout_min == 0.0
    assert executor.progresses == [progress]
    tech.cfg = replace(tech.cfg, deck_timeout_min=0.01)
    drive.cell_drive_ohms(tech, pdk.catalog.get("std", "buf", 8),
                          executor=executor, progress=progress)
    assert executor.jobs[1].deck_timeout_min == 0.01
    # The timeout is not part of the drive cache key: a cached cell is reused.
    tech.cfg = replace(tech.cfg, deck_timeout_min=5.0)
    drive.cell_drive_ohms(tech, cell, executor=executor)
    assert len(executor.jobs) == 2


def test_a_failed_measurement_is_a_config_error_naming_cell_and_log(pdk, tmp_path):
    executor = RecordingExecutor(fail=True)
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    with pytest.raises(ConfigError) as error:
        drive.cell_drive_ohms(tech, cell, executor=executor)
    message = str(error.value)
    assert cell.name in message and "drive.log" in message
    logs = [Path(part) for part in message.split() if part.endswith("drive.log")]
    assert logs and logs[0].is_file()


def test_the_drive_key_does_not_embed_the_cache_location(pdk, tmp_path):
    cell = pdk.catalog.get("std", "buf", 4)
    keys = []
    for name in ("one", "two"):
        tech = fake_tech(pdk, tmp_path / name / "cache")
        tech.cell_netlists = lambda cells, cancel=None, t=tech: {
            c.name: _same_netlist(t, pdk) for c in cells}
        drive.cell_drive_ohms(tech, cell, executor=RecordingExecutor())
        files = list((tech.cache_dir / "drive").glob("*.json"))
        assert len(files) == 1
        keys.append(files[0].name)
    assert keys[0] == keys[1]


def _same_netlist(tech, pdk):
    path = tech.cache_dir / "cell.spice"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(pdk.cfg.netlists[0].read_text())
    return path


def _spectre_tech(pdk, tmp_path, simulator_args=()):
    from longhaul.spectre import SpectreTransientBackend

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, simulator="spectre", osdi=(),
                       simulator_args=tuple(simulator_args))
    tech.transient_backend = SpectreTransientBackend(
        "sp-1", simulator_args=tuple(simulator_args))
    return tech


def test_a_ngspice_drive_job_carries_the_backend_and_its_args(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    executor = RecordingExecutor()
    cell = pdk.catalog.get("std", "buf", 4)
    ohms = drive.cell_drive_ohms(tech, cell, executor=executor)
    assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
    assert len(executor.jobs) == 1
    job = executor.jobs[0]
    assert job.decks == ("drive",)
    assert job.backend_identity == tech.transient_backend.identity
    assert job.simulator_identity == "ngspice-test"
    assert job.simulator_args == ()
    assert job.deck_timeout_min == tech.cfg.deck_timeout_min
    assert executor.decks[0].edge == "drive"
    assert [m.name for m in executor.decks[0].measures] == list(drive._MEASURE_NAMES)
    hit = RecordingExecutor()
    assert drive.cell_drive_ohms(tech, cell, executor=hit) == ohms
    assert hit.jobs == []


def test_a_spectre_drive_job_carries_the_backend_and_configured_args(pdk, tmp_path):
    configured = ("+aps=moderate", "-mt")
    tech = _spectre_tech(pdk, tmp_path, configured)
    executor = RecordingExecutor()
    progress_calls = []

    def progress(message):
        progress_calls.append(message)

    cell = pdk.catalog.get("std", "buf", 4)
    ohms = drive.cell_drive_ohms(tech, cell, executor=executor, progress=progress)
    assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
    assert len(executor.jobs) == 1
    job = executor.jobs[0]
    assert job.decks == ("drive",)
    assert job.backend_identity == tech.transient_backend.identity
    assert job.simulator_identity == "sp-1"
    assert job.simulator_args == configured
    assert job.deck_timeout_min == tech.cfg.deck_timeout_min
    assert executor.progresses == [progress]
    deck = executor.decks[0]
    assert deck.edge == "drive" and deck.tran_step_ps == drive.DRIVE_STEP_PS
    lines = deck.text.splitlines()
    assert not any(line.startswith(".control") for line in lines)
    assert ".option probe" in lines
    assert ".probe tran v(in) v(out1) v(out2)" in lines
    assert "simulator lang=spectre" in lines
    assert 'lhopts options precision="%.12g"' in lines
    assert lines[-1] == ".end"
    assert [m.name for m in deck.measures] == list(drive._MEASURE_NAMES)
    assert all(m.kind == "when" and m.targ is not None for m in deck.measures)
    assert {m.targ.edge for m in deck.measures} == {"rise", "fall"}
    assert all(m.targ.level == pytest.approx(0.5 * tech.pvt.voltage)
               for m in deck.measures)


def test_a_local_spectre_drive_runs_the_spectre_backend(pdk, tmp_path, monkeypatch):
    from longhaul import spectre as spectre_mod

    configured = ("+aps=moderate", "-mt")
    tech = _spectre_tech(pdk, tmp_path, configured)
    seen = []

    def spectre_run(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        seen.append((deck, simulator_args, deck_timeout_min))
        (Path(workdir) / f"{deck.edge}.log").write_text("ok")
        return RunOutput(_linear_values(deck), "ok", 0.01, 1)

    monkeypatch.setattr(spectre_mod, "run_spectre_deck", spectre_run)
    cell = pdk.catalog.get("std", "buf", 4)
    assert drive.cell_drive_ohms(tech, cell) == pytest.approx(
        R_FALL, rel=1e-12, abs=0.0)
    assert len(seen) == 1
    deck, args, timeout = seen[0]
    assert deck.edge == "drive"
    assert args == configured
    assert timeout == tech.cfg.deck_timeout_min


def test_probe_setup_routes_the_drive_measurement_through_its_executor(pdk, tmp_path):
    from types import MethodType

    from helpers import route as make_route

    from longhaul import probe
    from longhaul.tech import Tech

    tech = fake_tech(pdk, tmp_path)
    tech.drive_ohms = MethodType(Tech.drive_ohms, tech)
    executor = RecordingExecutor()
    messages = []

    def progress(message):
        messages.append(message)

    route = make_route(pdk, family="buf", drive=4)
    _end, _wire, _netlists, _key, _parts, ohms = probe._probe_setup(
        tech, route, 1, max_tran_ns=0.5, cancel=None, end=None, netlists=None,
        executor=executor, progress=progress)
    assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
    assert len(executor.jobs) == 1
    assert executor.jobs[0].decks == ("drive",)
    assert executor.progresses == [progress]


def test_a_local_drive_holds_one_study_slot_and_reports_active_simulations(
        pdk, tmp_path, monkeypatch):
    from longhaul.compute import ComputeBudget

    tech = fake_tech(pdk, tmp_path)
    client = ComputeBudget(local=1, preparation=1).client("study", interactive=False)
    tech.client = lambda: client
    seen = []

    def run_deck(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        seen.append(client.active_simulations())
        return SimulationOutput(_linear_values(deck), "ok", 0.01, 1)

    monkeypatch.setattr(tech.transient_backend, "run_deck", run_deck)
    cell = pdk.catalog.get("std", "buf", 4)
    drive.cell_drive_ohms(tech, cell)
    assert seen == [1]
    assert client.active_simulations() == 0


def test_a_spectre_drive_rejects_osdi(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, simulator="spectre")
    assert tech.cfg.osdi
    cell = pdk.catalog.get("std", "buf", 4)
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        drive.cell_drive_ohms(tech, cell, executor=RecordingExecutor())


def test_the_drive_cache_key_separates_the_transient_backends(pdk, tmp_path):
    from types import SimpleNamespace

    from longhaul.cache import _digest, drive_key_parts

    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    deck = drive._build_deck(tech, cell, pdk.cfg.netlists[0])
    parts = drive_key_parts(tech, cell, deck, simulator_args=())
    assert parts["simulator"] == tech.transient_backend.identity
    assert "ngspice_id" not in parts
    tech.transient_backend = SimpleNamespace(identity="spectre:sp-1")
    spectre_parts = drive_key_parts(tech, cell, deck, simulator_args=())
    assert spectre_parts["simulator"] == "spectre:sp-1"
    assert _digest(spectre_parts) != _digest(parts)


def test_drive_values_do_not_share_a_cache_entry_between_backends(pdk, tmp_path):
    from longhaul.spectre import SpectreTransientBackend

    cell = pdk.catalog.get("std", "buf", 4)
    tech = fake_tech(pdk, tmp_path / "cache")
    ngspice_executor = RecordingExecutor()
    drive.cell_drive_ohms(tech, cell, executor=ngspice_executor)
    tech.cfg = replace(tech.cfg, simulator="spectre", osdi=())
    tech.transient_backend = SpectreTransientBackend("sp-1")
    spectre_executor = RecordingExecutor()
    drive.cell_drive_ohms(tech, cell, executor=spectre_executor)
    assert len(ngspice_executor.jobs) == 1 and len(spectre_executor.jobs) == 1
    assert len(list((tech.cache_dir / "drive").glob("*.json"))) == 2


def _farm_run(deck, workdir, cancel, simulator_args=(), deck_timeout_min=None):
    (Path(workdir) / f"{deck.edge}.sp").write_text(deck.text)
    (Path(workdir) / f"{deck.edge}.log").write_text("ok")
    return RunOutput(_linear_values(deck), "ok", 0.01, 1)


class WorkerScheduler:
    """Submit by running the real farm worker synchronously; report done."""

    def __init__(self, backend, simulator, run_fn):
        self.backend = backend
        self.simulator = simulator
        self.run_fn = run_fn
        self.next_id = 1
        self.names = {}
        self.requests = []

    def submit(self, spec):
        job_id = str(self.next_id)
        self.next_id += 1
        self.names[job_id] = spec.name
        job_dir = Path(spec.cwd)
        self.requests.append(json.loads((job_dir / "request.json").read_text()))
        assert run_request(
            job_dir / "request.json", job_dir / "response.json",
            backends={self.backend: (self.run_fn, lambda: self.simulator)}) == 0
        return job_id

    def status(self, job_id):
        return "done", self.names[job_id]

    def cancel(self, job_id):
        pass

    def find(self, name):
        return None


def _farm_executor(tmp_path, tech, scheduler):
    args = tuple(getattr(tech.transient_backend, "simulator_args", ())) or tuple(
        getattr(tech.cfg, "simulator_args", ()))
    settings = LsfSettings(enabled=True, queue="q", project=None, max_jobs=1,
                           memory_mb=512, timeout_s=2.0, poll_interval_s=0.01,
                           grace_s=0.2)
    return LsfExecutor(settings, simulator_id=tech.transient_backend.simulator_identity,
                       backend_identity=tech.transient_backend.identity,
                       simulator_args=args, scheduler=cast(Scheduler, scheduler),
                       study_id="drive", work_dir=tmp_path / "farm")


def test_a_ngspice_drive_round_trips_through_the_farm_worker(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    cell = pdk.catalog.get("std", "buf", 4)
    scheduler = WorkerScheduler("ngspice", "ngspice-test", _farm_run)
    farm = _farm_executor(tmp_path, tech, scheduler)
    try:
        ohms = drive.cell_drive_ohms(tech, cell, executor=farm)
        assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
        assert drive.cell_drive_ohms(tech, cell, executor=farm) == ohms
    finally:
        farm.close()
    assert len(scheduler.requests) == 1
    request = scheduler.requests[0]
    assert [item["edge"] for item in request["edges"]] == ["drive"]
    attempt = request["edges"][0]["attempts"][0]
    assert attempt["names"] == list(drive._MEASURE_NAMES)
    assert attempt["measures"]
    assert request["backend"] == tech.transient_backend.identity
    assert request["simulator"] == "ngspice-test"
    assert request.get("simulator_args", []) == []
    assert list((tech.cache_dir / "drive").glob("*.json"))


def test_a_spectre_drive_round_trips_through_the_farm_worker(pdk, tmp_path):
    configured = ("+aps=moderate", "-mt")
    tech = _spectre_tech(pdk, tmp_path / "cache", configured)
    cell = pdk.catalog.get("std", "buf", 4)
    scheduler = WorkerScheduler("spectre", "sp-1", _farm_run)
    farm = _farm_executor(tmp_path, tech, scheduler)
    try:
        ohms = drive.cell_drive_ohms(tech, cell, executor=farm)
        assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
        assert drive.cell_drive_ohms(tech, cell, executor=farm) == ohms
    finally:
        farm.close()
    assert len(scheduler.requests) == 1
    request = scheduler.requests[0]
    assert [item["edge"] for item in request["edges"]] == ["drive"]
    attempt = request["edges"][0]["attempts"][0]
    assert attempt["names"] == list(drive._MEASURE_NAMES)
    assert attempt["measures"]
    assert request["backend"] == tech.transient_backend.identity_for_args(configured)
    assert request["simulator_args"] == list(configured)
    assert request["simulator"] == "sp-1"
    assert list((tech.cache_dir / "drive").glob("*.json"))


@pytest.mark.slow
def test_real_ngspice_measures_drive_and_solves_a_demo_route(pdk, tech):
    from longhaul.model import default_route
    from longhaul.solve import solve

    cell = tech.catalog.get("std", "buf", 16)
    ohms = tech.drive_ohms(cell)
    assert 10.0 < ohms < 1.0e4
    assert list((tech.cache_dir / "drive").glob("*.json"))

    route = replace(default_route(tech.cfg, tech.catalog, tech.stack),
                    family="buf", drive=16, length_um=500.0)
    result = solve(tech, route, 0.5)
    assert result.status == "met"
    assert result.n_stages == 1
    assert result.probe is not None
    assert result.probe.worst_tran_s() <= 0.5e-9

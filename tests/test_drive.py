"""Measured cell drive resistance: deck, cache, cache-from and failures."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import fake_tech

from longhaul import drive
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.ngspice import RunOutput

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


def _fake_runner(calls: list | None = None, decks: list | None = None,
                 fail: bool = False):
    def run(deck, workdir: Path, cancel, simulator_args=(), deck_timeout_min=10.0):
        if calls is not None:
            calls.append((deck, simulator_args))
        if decks is not None:
            decks.append(deck)
        if fail:
            (Path(workdir) / f"{deck.edge}.log").write_text("drive failed")
            raise SimulationFailed("measurement missing", [Path(workdir) / f"{deck.edge}.log"])
        return RunOutput(_linear_values(deck), "ok", 0.01, 1)
    return run


def test_the_drive_deck_uses_a_predriver_and_two_loads(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    seen = []
    monkeypatch.setattr(drive, "run_deck", _fake_runner(decks=seen))
    ohms = drive.cell_drive_ohms(tech, cell)
    assert ohms == pytest.approx(R_FALL, rel=1e-12, abs=0.0)
    assert len(seen) == 1
    deck = seen[0]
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


def test_the_slope_uses_the_larger_edge(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    monkeypatch.setattr(drive, "run_deck", _fake_runner())
    assert drive.cell_drive_ohms(tech, cell) == pytest.approx(R_FALL, rel=1e-12, abs=0.0)


def test_an_inverting_cell_measures_from_the_opposite_predriver_edge(pdk, tmp_path,
                                                                      monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "inv", 4)
    assert cell.inverting

    def runner(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        assert "inverted" in deck.text.lower() or "inverting" in deck.text.lower()
        return RunOutput(_linear_values(deck, inverting=True), "ok", 0.01, 1)

    monkeypatch.setattr(drive, "run_deck", runner)
    assert drive.cell_drive_ohms(tech, cell) == pytest.approx(R_FALL, rel=1e-12, abs=0.0)


def test_drive_is_cached_and_reused_through_cache_from(pdk, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(drive, "run_deck", _fake_runner(calls))
    cell = pdk.catalog.get("std", "buf", 4)
    tech_a = fake_tech(pdk, tmp_path / "run-a" / "cache")
    ohms = drive.cell_drive_ohms(tech_a, cell)
    assert len(calls) == 1
    files = list((tech_a.cache_dir / "drive").glob("*.json"))
    assert len(files) == 1
    assert drive.cell_drive_ohms(tech_a, cell) == ohms
    assert len(calls) == 1

    attached_before = {path: path.read_bytes()
                       for path in (tech_a.cache_dir / "drive").glob("*.json")}
    tech_b = fake_tech(pdk, tmp_path / "run-b" / "cache")
    tech_b.cache_from = (tech_a.cache_dir,)
    assert drive.cell_drive_ohms(tech_b, cell) == ohms
    assert len(calls) == 1
    # The attached measurement is read-only: it is not copied into this run.
    assert not (tech_b.cache_dir / "drive").exists()
    assert {path: path.read_bytes()
            for path in (tech_a.cache_dir / "drive").glob("*.json")} == attached_before


def test_a_changed_drive_setting_misses_the_cache(pdk, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(drive, "run_deck", _fake_runner(calls))
    cell = pdk.catalog.get("std", "buf", 4)
    tech = fake_tech(pdk, tmp_path)
    drive.cell_drive_ohms(tech, cell)
    tech.cfg = replace(tech.cfg, stimulus_ramp_ns=0.05)
    drive.cell_drive_ohms(tech, cell)
    assert len(calls) == 2
    assert len(list((tech.cache_dir / "drive").glob("*.json"))) == 2


def test_concurrent_requests_measure_a_cell_once(pdk, tmp_path, monkeypatch):
    import threading
    calls = []
    entered = threading.Event()
    release = threading.Event()

    def runner(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        calls.append(deck)
        entered.set()
        release.wait(5)
        return RunOutput(_linear_values(deck), "ok", 0.01, 1)

    monkeypatch.setattr(drive, "run_deck", runner)
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(drive.cell_drive_ohms, tech, cell)
        assert entered.wait(5)
        second = pool.submit(drive.cell_drive_ohms, tech, cell)
        release.set()
        assert first.result(timeout=5) == second.result(timeout=5)
    assert len(calls) == 1


def test_the_drive_deck_uses_the_configured_deck_timeout(pdk, tmp_path, monkeypatch):
    seen = []

    def runner(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        seen.append(deck_timeout_min)
        return RunOutput(_linear_values(deck), "ok", 0.01, 1)

    monkeypatch.setattr(drive, "run_deck", runner)
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    tech.cfg = replace(tech.cfg, deck_timeout_min=0.0)
    drive.cell_drive_ohms(tech, cell)
    assert seen == [0.0]
    tech.cfg = replace(tech.cfg, deck_timeout_min=0.01)
    drive.cell_drive_ohms(tech, pdk.catalog.get("std", "buf", 8))
    assert seen == [0.0, 0.01]
    # The timeout is not part of the drive cache key: a cached cell is reused.
    tech.cfg = replace(tech.cfg, deck_timeout_min=5.0)
    drive.cell_drive_ohms(tech, cell)
    assert seen == [0.0, 0.01]


def test_a_failed_measurement_is_a_config_error_naming_cell_and_log(pdk, tmp_path,
                                                                    monkeypatch):
    monkeypatch.setattr(drive, "run_deck", _fake_runner(fail=True))
    tech = fake_tech(pdk, tmp_path)
    cell = pdk.catalog.get("std", "buf", 4)
    with pytest.raises(ConfigError) as error:
        drive.cell_drive_ohms(tech, cell)
    message = str(error.value)
    assert cell.name in message and "drive.log" in message
    logs = [Path(part) for part in message.split() if part.endswith("drive.log")]
    assert logs and logs[0].is_file()


def test_the_drive_key_does_not_embed_the_cache_location(pdk, tmp_path, monkeypatch):
    monkeypatch.setattr(drive, "run_deck", _fake_runner())
    cell = pdk.catalog.get("std", "buf", 4)
    keys = []
    for name in ("one", "two"):
        tech = fake_tech(pdk, tmp_path / name / "cache")
        tech.cell_netlists = lambda cells, cancel=None, t=tech: {
            c.name: _same_netlist(t, pdk) for c in cells}
        drive.cell_drive_ohms(tech, cell)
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


def test_a_spectre_drive_runs_through_spectre_with_the_configured_args(
        pdk, tmp_path, monkeypatch):
    configured = ("+aps=moderate", "-mt")
    tech = _spectre_tech(pdk, tmp_path, configured)
    seen = []

    def spectre_run(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        seen.append((deck, simulator_args, deck_timeout_min))
        return RunOutput(_linear_values(deck), "ok", 0.01, 1)

    def ngspice_run(*args, **kwargs):
        raise AssertionError("the ngspice runner must not run under Spectre")

    monkeypatch.setattr(drive, "run_spectre_deck", spectre_run)
    monkeypatch.setattr(drive, "run_deck", ngspice_run)
    cell = pdk.catalog.get("std", "buf", 4)
    assert drive.cell_drive_ohms(tech, cell) == pytest.approx(
        R_FALL, rel=1e-12, abs=0.0)
    assert len(seen) == 1
    deck, args, timeout = seen[0]
    assert args == configured
    assert timeout == tech.cfg.deck_timeout_min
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


def test_a_spectre_drive_rejects_osdi(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, simulator="spectre")
    assert tech.cfg.osdi
    cell = pdk.catalog.get("std", "buf", 4)
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        drive.cell_drive_ohms(tech, cell)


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


def test_drive_values_do_not_share_a_cache_entry_between_backends(
        pdk, tmp_path, monkeypatch):
    from longhaul.spectre import SpectreTransientBackend

    calls, spectre_calls = [], []

    def spectre_run(deck, workdir, cancel, simulator_args=(), deck_timeout_min=10.0):
        spectre_calls.append(deck)
        return RunOutput(_linear_values(deck), "ok", 0.01, 1)

    monkeypatch.setattr(drive, "run_deck", _fake_runner(calls))
    monkeypatch.setattr(drive, "run_spectre_deck", spectre_run)
    cell = pdk.catalog.get("std", "buf", 4)
    tech = fake_tech(pdk, tmp_path / "cache")
    drive.cell_drive_ohms(tech, cell)
    tech.cfg = replace(tech.cfg, simulator="spectre", osdi=())
    tech.transient_backend = SpectreTransientBackend("sp-1")
    drive.cell_drive_ohms(tech, cell)
    assert len(calls) == 1 and len(spectre_calls) == 1
    assert len(list((tech.cache_dir / "drive").glob("*.json"))) == 2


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

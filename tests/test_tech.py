import re

import pytest

from conftest import CONFIG
from dataclasses import replace

from helpers import (config_with_end_load_drive, config_with_key,
                     config_with_osdi, config_without_magic_layer)
from longhaul.deck import build_deck
from longhaul.errors import ConfigError
from longhaul.model import default_route
from longhaul.ngspice import run_with_retry
from longhaul.tech import load_tech


def test_missing_ngspice_named(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(ConfigError, match="ngspice"):
        load_tech(CONFIG)


def test_missing_magic_named(monkeypatch, tmp_path):
    ngspice = tmp_path / "ngspice"
    ngspice.write_text("#!/bin/sh\n")
    ngspice.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ConfigError, match="magic"):
        load_tech(CONFIG)


def test_missing_file_named(tmp_path):
    with pytest.raises(ConfigError, match="no_such.osdi"):
        load_tech(config_with_osdi(tmp_path, "/tmp/no_such.osdi"))


def test_unmapped_layer_named(tmp_path):
    with pytest.raises(ConfigError, match="magic_layers has no entry for Metal3"):
        load_tech(config_without_magic_layer(tmp_path, "Metal3"))


def test_missing_end_load_cell_named(tmp_path):
    with pytest.raises(ConfigError, match=r"end_load cell buf_3 missing for vth \w+"):
        load_tech(config_with_end_load_drive(tmp_path, 3))


@pytest.mark.slow
def test_tech_loads_with_identities(tech):
    assert "ngspice-" in tech.ngspice_id and tech.magic_id
    assert tech.file_hashes and tech.workers >= 1


@pytest.mark.slow
def test_one_stage_deck_runs(tech, tmp_path):
    from dataclasses import replace

    route = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=1000)
    wire = tech.wire(route)

    netlists = tech.cell_netlists(tech.cells_for(route, tech.end_spec(route)))

    def make(tstop):
        return build_deck(tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, 1, "rise", tstop,
                          netlists=netlists)

    deck, out = run_with_retry(make, tmp_path, None)
    assert {"delay", "tr_1", "d_1", "t_settle", "i_init", "q_route"} == set(out.values)
    # Times in seconds, on this 1 mm route.
    assert all(0 < out.values[name] < 5e-9 for name in ("delay", "tr_1", "t_settle"))
    # The route supply delivers charge from the DC operating point it leaks at.
    assert out.values["q_route"] > 0 and out.values["i_init"] > 0


@pytest.mark.parametrize("field,value", [("layer", "Metal9"), ("ground_plane", "Metal4")])
def test_bad_default_wire_named(tmp_path, field, value):
    import re
    text = re.sub(rf"^{field} = .*$", f'{field} = "{value}"', CONFIG.read_text(), flags=re.M)
    copy = tmp_path / "c.toml"
    copy.write_text(text)
    with pytest.raises(ConfigError, match=field):
        load_tech(copy)


@pytest.mark.slow
def test_load_tech_resolves_cache_dir_and_clears_stale_staging(tmp_path, monkeypatch):
    import os
    import time

    stale = tmp_path / "c/probes/.staging-x-1"
    stale.mkdir(parents=True)
    os.utime(stale, (time.time() - 7200,) * 2)
    monkeypatch.chdir(tmp_path)
    tech = load_tech(CONFIG, cache_dir="c")
    assert tech.cache_dir == (tmp_path / "c").resolve()
    assert not stale.exists()


# --- Task 12: the restorer cell and the LPE source ---------------------------


def test_a_missing_restorer_cell_is_named(tmp_path):
    with pytest.raises(ConfigError, match=r"\[polarity\].*3"):
        load_tech(config_with_key(tmp_path, "polarity.restore_drive", 3))


def test_a_missing_lpe_gds_is_named(tmp_path):
    cfg = config_with_key(tmp_path, "solve.max_stages", 64)
    text = cfg.read_text().replace(
        'gds = "~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/gds/sg13cmos5l_stdcell.gds"',
        'gds = "/tmp/no_such_stdcell.gds"')
    cfg.write_text(text)
    with pytest.raises(ConfigError, match=r"no_such_stdcell\.gds.*spice\.lpe\.gds"):
        load_tech(cfg)


def test_a_missing_reducer_binary_names_the_key_and_the_build_command(tmp_path):
    cfg = config_with_key(tmp_path, "solve.max_stages", 64)
    text = cfg.read_text()
    broken = re.sub(r'binary = "[^"]*"', 'binary = "/tmp/no_such_reducer"', text)
    assert broken != text
    cfg.write_text(broken)
    with pytest.raises(ConfigError, match=r"spice\.lpe\.reduce\.binary"):
        load_tech(cfg)
    with pytest.raises(ConfigError, match="cargo build --release"):
        load_tech(cfg)


@pytest.mark.slow
def test_cells_for_includes_the_end_cell_once(tech):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    end = tech.end_spec(route)
    cells = tech.cells_for(route, end)
    assert [c.name for c in cells] == ["sg13cmos5l_buf_4"]
    rest = tech.end_spec(route, "restorer")
    names = [c.name for c in tech.cells_for(replace(route, family="inv"), rest)]
    assert names == ["sg13cmos5l_inv_4", "sg13cmos5l_inv_2"]


@pytest.mark.slow
def test_end_spec_on_tech_matches_the_model(tech):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    assert tech.end_spec(route).kind == "end_load"
    assert tech.end_spec(route, "restorer").kind == "restorer"


@pytest.mark.slow
def test_cell_netlists_returns_one_extracted_file_per_cell(tmp_path):
    tech = load_tech(CONFIG, cache_dir=tmp_path / "cache", workers=2)
    cell = tech.catalog.get("std", "buf", 4)
    nets = tech.cell_netlists([cell, cell])
    assert list(nets) == ["sg13cmos5l_buf_4"]
    path = nets["sg13cmos5l_buf_4"]
    # The shipped reduction is lump, so the file is the reduced netlist in the
    # cache: no resistors left.
    assert path.parent == tmp_path / "cache" / "lpe_reduced"
    text = path.read_text()
    assert ".subckt sg13cmos5l_buf_4" in text.lower()
    assert not [ln for ln in text.splitlines() if ln[:1] in ("R", "r")]
    # It is memoised, so a second call does not run Magic again.
    assert tech.cell_netlists([cell]) == nets


def test_a_non_inverting_restorer_family_is_refused(tmp_path):
    # The restorer exists to flip an inverted signal back; a buffer would not.
    with pytest.raises(ConfigError, match=r"\[polarity\].*restore_family.*invert"):
        load_tech(config_with_key(tmp_path, "polarity.restore_family", "buf"))


# --- Task 4: one technology revision per logical run --------------------------


def _models_with_an_include(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / "top.lib").write_text('.LIB mos_ss\n.include "inner.lib"\n.ENDL mos_ss\n')
    inner = models / "inner.lib"
    inner.write_text("* one\n")
    return models, inner


def _tech_on_models(pdk, tmp_path, models):
    from longhaul.cache import input_file_hashes
    from longhaul.tech import Tech
    from longhaul.wire_rc import AnalyticalWireRCBackend
    from longhaul.transient import _ngspice_build_deck, _ngspice_run_deck

    cfg = replace(pdk.cfg, models=(replace(pdk.cfg.models[0], path=models / "top.lib"),))
    
    # Create simple backends for testing
    wire_rc_backend = AnalyticalWireRCBackend()
    
    class NgspiceBackend:
        name = "ngspice"
        @property
        def identity(self):
            return "ngspice:test"
        def build_deck(self, *args, **kwargs):
            return _ngspice_build_deck(*args, **kwargs)
        def run_deck(self, *args, **kwargs):
            return _ngspice_run_deck(*args, **kwargs)
        def parse_output(self, *args, **kwargs):
            from longhaul.transient import _ngspice_parse_output
            return _ngspice_parse_output(*args, **kwargs)
    
    return Tech(cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules,
                input_file_hashes(cfg), "ngspice-test", "magic-test",
                tmp_path / "cache", 2,
                wire_rc_backend, NgspiceBackend())


def _stub_preparation(tech, pdk, netlist):
    """No Magic and no reducer: the wire and the cell netlists are given."""
    from helpers import fake_cap
    from longhaul.model import wire_model

    def wire(route, end_cell=None, cancel=None):
        return wire_model(tech.cfg, tech.pvt, tech.catalog, tech.stack, tech.rules, route,
                          fake_cap, end_cell=end_cell)

    tech.wire = wire
    tech.cell_netlists = lambda cells, cancel=None: {c.name: netlist for c in cells}


def _runner(make_deck, workdir, cancel, retries=3):
    from longhaul.ngspice import RunOutput

    deck = make_deck(None)
    (workdir / f"{deck.edge}.sp").write_text(deck.text)
    values = {"delay": 1e-9, "t_settle": 4e-10, "q_route": 2e-13, "i_init": 1e-6}
    for name in deck.names:
        if name.startswith("tr_"):
            values[name] = 1e-11 * deck.derate
        elif name.startswith("d_"):
            values[name] = 1e-10
    return deck, RunOutput(values, "ok", 0.1, runs=1)


def test_begin_run_refreshes_the_technology_revision(pdk, tmp_path):
    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    # The first boundary also reads the real tool identities, so the revision
    # moves once; from then on it only moves when an input does.
    first = tech.begin_run()
    assert len(first) == 64 and tech.revision == first and tech.begin_run() == first
    inner.write_text("* two\n")
    assert tech.changed_inputs() == (str(inner.resolve()),)
    second = tech.begin_run()
    assert second != first and tech.revision == second
    assert tech.changed_inputs() == ()


def test_changed_transitive_model_invalidates_persistent_session(pdk, tmp_path, monkeypatch):
    from longhaul import probe
    from longhaul.probe import simulate
    from helpers import route

    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    netlist = tmp_path / "cell.spice"
    netlist.write_text("* cell\n")
    _stub_preparation(tech, pdk, netlist)
    monkeypatch.setattr(probe, "run_with_retry", _runner)
    r = route(pdk, length_um=2000.0)

    first = simulate(tech, r, 2)
    assert not first.cached
    assert simulate(tech, r, 2).cached

    # The same session, one logical run later: a transitive include of the model
    # library changed, so the published probe must not be reused.
    inner.write_text("* changed\n")
    tech.begin_run()
    second = simulate(tech, r, 2)
    assert not second.cached and second.key != first.key
    assert (tech.cache_dir / "probes" / first.key).is_dir()


def test_a_mid_run_input_change_prevents_publication(pdk, tmp_path, monkeypatch):
    from longhaul import probe
    from longhaul.probe import simulate
    from helpers import route

    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    netlist = tmp_path / "cell.spice"
    netlist.write_text("* cell\n")
    _stub_preparation(tech, pdk, netlist)

    def changing(make_deck, workdir, cancel, retries=3):
        deck, out = _runner(make_deck, workdir, cancel, retries)
        inner.write_text("* changed mid run\n")
        return deck, out

    monkeypatch.setattr(probe, "run_with_retry", changing)
    with pytest.raises(ConfigError, match="inner.lib"):
        simulate(tech, route(pdk, length_um=2000.0), 2)
    probes = tech.cache_dir / "probes"
    assert not probes.exists() or not [p for p in probes.iterdir()
                                       if not p.name.startswith(".")]
    assert not (tech.cache_dir / "probes.jsonl").exists()


def test_a_changed_input_is_not_served_from_the_cache(pdk, tmp_path, monkeypatch):
    from longhaul import probe
    from longhaul.probe import simulate
    from helpers import route

    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    netlist = tmp_path / "cell.spice"
    netlist.write_text("* cell\n")
    _stub_preparation(tech, pdk, netlist)
    monkeypatch.setattr(probe, "run_with_retry", _runner)
    r = route(pdk, length_um=2000.0)
    assert not simulate(tech, r, 2).cached
    inner.write_text("* changed\n")
    with pytest.raises(ConfigError, match="inner.lib"):
        simulate(tech, r, 2)


@pytest.mark.slow
def test_solve_accepts_spaced_paths_from_another_cwd(tmp_path, monkeypatch):
    import shutil

    from longhaul.config import load_config
    from longhaul.liberty import find_libraries
    from longhaul.model import default_route
    from longhaul.solve import solve
    from test_config import config_with_assets

    cfg = load_config(CONFIG)
    assets = tmp_path / "my assets"
    (assets / "lib").mkdir(parents=True)
    (assets / "lef").mkdir()
    (assets / "spice").mkdir()
    (assets / "gds").mkdir()
    (assets / "osdi").mkdir()
    (assets / "bin").mkdir()
    shutil.copytree(cfg.magicrc.parent, assets / "magic", symlinks=False)
    shutil.copytree(cfg.models[0].path.parent, assets / "models", symlinks=False)
    for path, _vth in find_libraries(cfg):
        shutil.copy2(path, assets / "lib" / path.name)
    for path in cfg.lef_files:
        shutil.copy2(path, assets / "lef" / path.name)
    for path in cfg.netlists:
        shutil.copy2(path, assets / "spice" / path.name)
    for path in cfg.osdi:
        shutil.copy2(path, assets / "osdi" / path.name)
    shutil.copy2(cfg.lpe_gds, assets / "gds" / cfg.lpe_gds.name)
    shutil.copy2(cfg.reduce_binary, assets / "bin" / cfg.reduce_binary.name)

    def listed(paths):
        return "[" + ", ".join(f'"{p}"' for p in paths) + "]"

    config = config_with_assets(
        assets,
        search_paths=listed([assets / "lib"]),
        magic_tech=f'"{assets}/magic/{cfg.magic_tech.name}"',
        magicrc=f'"{assets}/magic/{cfg.magicrc.name}"',
        lef_files=listed(assets / "lef" / p.name for p in cfg.lef_files),
        netlists=listed(assets / "spice" / p.name for p in cfg.netlists),
        osdi=listed(assets / "osdi" / p.name for p in cfg.osdi),
        gds=f'"{assets}/gds/{cfg.lpe_gds.name}"',
        model=f'"{assets}/models/{cfg.models[0].path.name}"',
        binary=f'"{assets}/bin/{cfg.reduce_binary.name}"')

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    tech = load_tech(config, cache_dir=tmp_path / "my cache", workers=2)
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=50.0)
    result = solve(tech, r, 0.5)
    assert result.status == "met", result.error
    assert result.probe is not None
    assert (tech.cache_dir / "probes" / result.probe.key).is_dir()

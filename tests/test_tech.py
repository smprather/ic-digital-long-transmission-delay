import re

import pytest

from conftest import CONFIG
from dataclasses import replace

from helpers import (_config_copy, config_with_end_load_drive, config_with_key,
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

    def make(tstop):
        return build_deck(tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, 1, "rise", tstop)

    deck, out = run_with_retry(make, tmp_path, None)
    assert {"delay", "tr_1", "t_settle", "i_init", "q_route"} == set(out.values)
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
    cfg = config_with_key(tmp_path, "spice.netlist_source", "lpe")
    text = cfg.read_text().replace(
        'gds = "~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/gds/sg13cmos5l_stdcell.gds"',
        'gds = "/tmp/no_such_stdcell.gds"')
    cfg.write_text(text)
    with pytest.raises(ConfigError, match=r"no_such_stdcell\.gds.*spice\.lpe\.gds"):
        load_tech(cfg)


def test_a_missing_reducer_binary_names_the_key_and_the_build_command(tmp_path):
    # One config file with both edits: config_with_key starts from the reference each time.
    cfg = config_with_key(tmp_path, "spice.netlist_source", "lpe")
    text = cfg.read_text().replace("binary = \"../vendor/", "binary = \"/tmp/")
    cfg.write_text(text)
    with pytest.raises(ConfigError, match=r"spice\.lpe\.reduce\.binary"):
        load_tech(cfg)
    with pytest.raises(ConfigError, match="cargo build --release"):
        load_tech(cfg)


def _absolute_lpe_config(tmp_path):
    """An LPE config whose reducer is the built one in this tree, by absolute path.

    The copy lives outside configs/, so the shipped relative `binary` would not
    resolve. config_with_key starts from the reference each time, so the second
    edit is made on the first one's file.
    """
    cfg = config_with_key(tmp_path, "spice.netlist_source", "lpe")
    binary = (CONFIG.parent.parent / "vendor/spice-subckt-rc-reduce/target/release/"
                                   "spice-subckt-rc-reduce")
    text = cfg.read_text()
    shipped = 'binary = "../vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce"'
    assert text.count(shipped) == 1
    cfg.write_text(text.replace(shipped, f'binary = "{binary}"'))
    return cfg


@pytest.mark.slow
def test_schematic_source_needs_no_gds_or_cargo(tmp_path):
    # The GDS is irrelevant to the schematic source, so a missing one is fine.
    cfg = config_with_key(tmp_path, "spice.lpe.gds", "/tmp/no_such.gds")
    tech = load_tech(cfg)
    assert tech.cfg.netlist_source == "schematic"


@pytest.mark.slow
def test_schematic_source_generates_no_cell_netlists(tech):
    # The schematic library is included whole, so no cell maps to a generated file.
    cell = tech.catalog.get("std", "buf", 4)
    assert tech.cell_netlists([cell, cell]) == {}


@pytest.mark.slow
def test_a_schematic_deck_includes_every_configured_netlist(tmp_path):
    # A cell's .subckt may live in any [spice] netlists file, or instantiate one
    # from another, so a schematic deck includes the whole library, as before LPE.
    extra = tmp_path / "extra.spice"
    extra.write_text("* a second library file with no cells\n")
    shipped = ("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/spice/"
               "sg13cmos5l_stdcell.spice")
    cfg = _config_copy(tmp_path, r"^netlists = \[.*?\]$",
                       f'netlists = ["{shipped}", "{extra}"]', flags=re.M | re.S)
    tech = load_tech(cfg, cache_dir=tmp_path / "cache")
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    end = tech.end_spec(route)
    netlists = tech.cell_netlists(tech.cells_for(route, end))
    deck = build_deck(tech.cfg, tech.pvt, tech.th, tech.catalog, route, tech.wire(route), 2,
                      "rise", end=end, netlists=netlists)
    assert deck.includes == tuple(tech.cfg.netlists)
    assert len(deck.includes) == 2 and f".include {extra}" in deck.text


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
def test_lpe_source_returns_one_generated_file_per_cell(tmp_path):
    cfg = _absolute_lpe_config(tmp_path)
    tech = load_tech(cfg, cache_dir=tmp_path / "cache", workers=2)
    cell = tech.catalog.get("std", "buf", 4)
    nets = tech.cell_netlists([cell, cell])
    assert list(nets) == ["sg13cmos5l_buf_4"]
    path = nets["sg13cmos5l_buf_4"]
    # The shipped reduction is lump, so the file is the reduced netlist in the
    # cache: no resistors left, and not the schematic library.
    assert tech.cfg.netlist_source == "lpe"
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

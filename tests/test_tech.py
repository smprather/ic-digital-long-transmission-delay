import pytest

from conftest import CONFIG
from helpers import config_with_end_load_drive, config_with_osdi, config_without_magic_layer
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

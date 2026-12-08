import re
from dataclasses import replace

import pytest
from conftest import CONFIG
from helpers import (
    FakeWireRCBackend,
    FixedTransientBackend,
    config_with_end_load_drive,
    config_with_key,
    config_with_osdi,
    config_without_magic_layer,
    patch_runner,
)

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

    from helpers import _demo_text
    text = re.sub(rf"^{field} = .*$", f'{field} = "{value}"', _demo_text(), flags=re.M)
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
    from conftest import DEMO_CONFIG

    tech = load_tech(DEMO_CONFIG, cache_dir="c")
    assert tech.cache_dir == (tmp_path / "c").resolve()
    assert not stale.exists()


# --- Task 12: the restorer cell and the LPE source ---------------------------


def test_a_missing_restorer_cell_is_named(tmp_path):
    with pytest.raises(ConfigError, match=r"\[polarity\].*3"):
        load_tech(config_with_key(tmp_path, "polarity.restore_drive", 3))


def _demo_copy(tmp_path):
    """The demo config, moved to tmp_path with every relative asset absolute."""
    from conftest import DEMO_CONFIG

    text = DEMO_CONFIG.read_text()
    for prefix in ('"ihp-sg13cmos5l/', '"bin/'):
        text = text.replace(prefix, f'"{DEMO_CONFIG.parent}/{prefix[1:]}')
    path = tmp_path / "demo.toml"
    path.write_text(text)
    return path


def test_a_missing_reducer_binary_names_the_key_and_the_build_command(tmp_path):
    cfg = _demo_copy(tmp_path)
    broken = re.sub(r'binary = "[^"]*"', 'binary = "/tmp/no_such_reducer"',
                    cfg.read_text())
    assert broken != cfg.read_text()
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


def test_cell_netlists_returns_one_vendored_file_per_cell(tmp_path):
    from conftest import DEMO_CONFIG

    tech = load_tech(DEMO_CONFIG, cache_dir=tmp_path / "cache", workers=2)
    cell = tech.catalog.get("std", "buf", 4)
    nets = tech.cell_netlists([cell, cell])
    assert list(nets) == ["sg13cmos5l_buf_4"]
    path = nets["sg13cmos5l_buf_4"]
    # The full-accuracy extraction ships with the demo; no Magic ran, and the
    # configured lump reduction left the cached netlist resistor-free.
    assert path.parent == tmp_path / "cache" / "lpe_reduced"
    text = path.read_text()
    assert ".subckt sg13cmos5l_buf_4" in text.lower()
    assert not [ln for ln in text.splitlines() if ln[:1] in ("R", "r")]
    # It is memoised.
    assert tech.cell_netlists([cell]) == nets


def _bare_tech(pdk, tmp_path, prebuilt):
    from longhaul.tech import Tech

    cfg = replace(pdk.cfg, lpe_prebuilt=tuple(prebuilt))
    return Tech(cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules, {},
                "ngspice-test", "magic-test", tmp_path / "cache", 1,
                FakeWireRCBackend(), FixedTransientBackend())


def _shipped_netlist(cell):
    from conftest import CONFIG

    return CONFIG.parent / "ihp-sg13cmos5l/lpe" / f"{cell.name}.spice"


def test_a_prebuilt_cell_netlist_skips_extraction(pdk, tmp_path, monkeypatch):
    import shutil

    from longhaul import tech as tech_module

    cell = pdk.catalog.get("std", "buf", 4)
    prebuilt = tmp_path / "prebuilt"
    prebuilt.mkdir()
    shutil.copy2(_shipped_netlist(cell), prebuilt / f"{cell.name}.spice")
    tech = _bare_tech(pdk, tmp_path, [prebuilt])
    monkeypatch.setattr(tech_module, "extract_cell_lpe",
                        lambda *a, **k: pytest.fail("extracted a prebuilt cell"))
    calls = []
    monkeypatch.setattr(tech_module, "reduced_cell_netlist",
                        lambda cfg, cache, src, cancel=None: calls.append(src) or src)
    assert tech.cell_netlists([cell]) == {cell.name: prebuilt / f"{cell.name}.spice"}
    # Prebuilt skips extraction, but the configured reduction still runs.
    assert calls == [prebuilt / f"{cell.name}.spice"]


def test_a_default_width_promotes_the_config_default_via_cuts(pdk, tmp_path):
    tech = load_tech(config_with_key(tmp_path, "wire.width_factor.default", 10.0),
                     cache_dir=tmp_path / "cache",
                     wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    assert route.width_factor == 10.0
    assert route.via_cuts == 2


def test_the_packaged_demo_needs_only_the_vendored_subset(tmp_path):
    """The demo config must not reach the IHP PDK, and its prebuilt netlists
    must cover the catalog so no GDS is needed."""
    from longhaul.cli import DEMO_CONFIG
    from longhaul.tech import load_tech

    tech = load_tech(DEMO_CONFIG, cache_dir=tmp_path,
                     wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())
    assert tech.cfg.lpe_gds is None
    assert "/pdk/" not in str(tech.cfg.path)
    cell = tech.catalog.get("std", "buf", 4)
    assert tech.cell_netlists([cell])[cell.name].is_file()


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

    cfg = replace(pdk.cfg, models=(replace(pdk.cfg.models[0], path=models / "top.lib"),))
    return Tech(cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules,
                input_file_hashes(cfg), "ngspice-test", "magic-test",
                tmp_path / "cache", 2,
                FakeWireRCBackend(), FixedTransientBackend())


def _stub_preparation(tech, pdk, netlist):
    """No Magic and no reducer: the cell netlists are given; the wire stays on the backend."""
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
    first = tech.begin_run()
    assert len(first) == 64 and tech.revision == first and tech.begin_run() == first
    inner.write_text("* two\n")
    assert tech.changed_inputs() == (str(inner.resolve()),)
    second = tech.begin_run()
    assert second != first and tech.revision == second
    assert tech.changed_inputs() == ()


def test_changed_transitive_model_invalidates_persistent_session(pdk, tmp_path, monkeypatch):
    from helpers import route

    from longhaul.probe import simulate

    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    netlist = tmp_path / "cell.spice"
    netlist.write_text("* cell\n")
    _stub_preparation(tech, pdk, netlist)
    patch_runner(monkeypatch, tech, _runner)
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
    from helpers import route

    from longhaul.probe import simulate

    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    netlist = tmp_path / "cell.spice"
    netlist.write_text("* cell\n")
    _stub_preparation(tech, pdk, netlist)

    def changing(make_deck, workdir, cancel, retries=3):
        deck, out = _runner(make_deck, workdir, cancel, retries)
        inner.write_text("* changed mid run\n")
        return deck, out

    patch_runner(monkeypatch, tech, changing)
    with pytest.raises(ConfigError, match="inner.lib"):
        simulate(tech, route(pdk, length_um=2000.0), 2)
    probes = tech.cache_dir / "probes"
    assert not probes.exists() or not [p for p in probes.iterdir()
                                       if not p.name.startswith(".")]
    assert not (tech.cache_dir / "probes.jsonl").exists()


def test_a_changed_input_is_not_served_from_the_cache(pdk, tmp_path, monkeypatch):
    from helpers import route

    from longhaul.probe import simulate

    models, inner = _models_with_an_include(tmp_path)
    tech = _tech_on_models(pdk, tmp_path, models)
    netlist = tmp_path / "cell.spice"
    netlist.write_text("* cell\n")
    _stub_preparation(tech, pdk, netlist)
    patch_runner(monkeypatch, tech, _runner)
    r = route(pdk, length_um=2000.0)
    assert not simulate(tech, r, 2).cached
    inner.write_text("* changed\n")
    with pytest.raises(ConfigError, match="inner.lib"):
        simulate(tech, r, 2)


# --- Review follow-up: identity probes obey cancellation and corruption ------


def test_cancel_during_tool_identity_stops_before_magic(pdk, tmp_path, monkeypatch):
    import os
    import threading
    import time

    from longhaul.errors import Cancelled, SimulationFailed
    from longhaul.ngspice import CancelToken, run_tool, tool_version
    from longhaul.tech import Tech
    from longhaul.transient import NgspiceTransientBackend
    from longhaul.wire_rc import MagicWireRCBackend

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    started = tmp_path / "ngspice.pid"
    magic_started = tmp_path / "magic-started"
    ngspice = bin_dir / "ngspice"
    ngspice.write_text("#!/bin/sh\n"
                       f'printf "%s\\n" "$$" > "{started}"\n'
                       "sleep 30\n"
                       "echo ngspice-1\n")
    ngspice.chmod(0o755)
    magic = bin_dir / "magic"
    magic.write_text(f'#!/bin/sh\ntouch "{magic_started}"\necho magic-1\n')
    magic.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    cache = tmp_path / "cache"
    tech = Tech(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules, {},
                "", "", cache, 1,
                MagicWireRCBackend(pdk.cfg.magicrc, "ngspice", "", cache),
                NgspiceTransientBackend(""))

    token = CancelToken()

    def cancel_when_started():
        deadline = time.monotonic() + 5
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        token.cancel()

    threading.Thread(target=cancel_when_started, daemon=True).start()
    began = time.monotonic()
    with pytest.raises(Cancelled):
        tech.begin_run(cancel=token)
    assert time.monotonic() - began < 10
    assert started.is_file()
    pid = int(started.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not magic_started.exists(), "Magic was launched after cancellable ngspice identity"

    # The no-token paths still behave as before: a version string, a typed
    # startup error, and a typed timeout.
    quick = bin_dir / "quick-ngspice"
    quick.write_text('#!/bin/sh\necho "ngspice-9"\n')
    quick.chmod(0o755)
    assert tool_version(str(quick), "ngspice") == "ngspice-9"
    bad = bin_dir / "bad-ngspice"
    bad.write_text("#!/bin/sh\necho broken >&2\nexit 42\n")
    bad.chmod(0o755)
    with pytest.raises(ConfigError, match="status 42"):
        tool_version(str(bad), "ngspice")
    with pytest.raises(SimulationFailed, match="timed out"):
        run_tool([str(ngspice)], timeout_s=0.2, tool="ngspice", phase="startup")


# --- Review follow-up: prebuilt LPE sources are part of the technology -------


def _copied_prebuilt(tmp_path, name="prebuilt"):
    import shutil

    dest = tmp_path / name
    shutil.copytree(CONFIG.parent / "ihp-sg13cmos5l/lpe", dest)
    return dest


def _tech_on_prebuilt(pdk, tmp_path, prebuilt):
    from longhaul.cache import input_file_hashes
    from longhaul.tech import Tech

    cfg = replace(pdk.cfg, lpe_prebuilt=tuple(prebuilt))
    return Tech(cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules,
                input_file_hashes(cfg), "ngspice-test", "magic-test",
                tmp_path / "cache", 2, FakeWireRCBackend(), FixedTransientBackend())


def test_prebuilt_lpe_change_invalidates_run_revision_and_probe(pdk, tmp_path, monkeypatch):
    from helpers import route

    from longhaul.probe import simulate

    prebuilt = _copied_prebuilt(tmp_path)
    source = prebuilt / "sg13cmos5l_buf_4.spice"
    original = source.read_text()
    tech = _tech_on_prebuilt(pdk, tmp_path, [prebuilt])
    cell = tech.catalog.get("std", "buf", 4)
    first_netlist = tech.cell_netlists([cell])[cell.name]
    assert first_netlist.is_file() and first_netlist.parent.name == "lpe_reduced"
    patch_runner(monkeypatch, tech, _runner)
    r = route(pdk, length_um=2000.0)
    first = simulate(tech, r, 2)
    assert not first.cached
    first_revision, first_key = tech.revision, first.key

    changed = original.replace("C3 VDD X 0.76927f", "C3 VDD X 500f")
    assert changed != original
    source.write_text(changed)
    assert tech.changed_inputs() == (str(source.resolve()),)
    with pytest.raises(ConfigError, match=source.name):
        simulate(tech, r, 2)  # the open run refuses the superseded identity

    run = tech.for_run()
    assert run.revision != first_revision and run.changed_inputs() == ()
    second_netlist = run.cell_netlists([cell])[cell.name]
    assert second_netlist != first_netlist and second_netlist.is_file()
    second = simulate(run, r, 2)
    assert not second.cached and second.key != first_key

    # The identical inputs again select the original reduction and probe.
    source.write_text(original)
    again = _tech_on_prebuilt(pdk, tmp_path, [prebuilt])
    assert again.revision == first_revision
    assert again.cell_netlists([cell])[cell.name] == first_netlist
    assert simulate(again, r, 2).cached


def test_prebuilt_precedence_follows_directory_order(pdk, tmp_path):
    import shutil

    first, second = tmp_path / "first", tmp_path / "second"
    shipped = _shipped_netlist(pdk.catalog.get("std", "buf", 4)).parent
    # Both directories cover the catalog, so the config needs no GDS; only the
    # buf_4 source is temporarily absent from the first directory.
    shutil.copytree(shipped, first)
    shutil.copytree(shipped, second)
    cell = pdk.catalog.get("std", "buf", 4)
    fallback = second / f"{cell.name}.spice"
    (first / f"{cell.name}.spice").unlink()

    tech = _tech_on_prebuilt(pdk, tmp_path, [first, second])
    only_second = tech.cell_netlists([cell])[cell.name]
    revision = tech.revision

    # A different source appears in the directory searched first.
    earlier = first / f"{cell.name}.spice"
    earlier.write_text(fallback.read_text().replace("C3 VDD X 0.76927f", "C3 VDD X 500f"))
    assert tech.changed_inputs() == (str(earlier.resolve()),)
    run = tech.for_run()
    assert run.revision != revision
    chosen = run.cell_netlists([cell])[cell.name]
    fresh = _tech_on_prebuilt(pdk, tmp_path, [first, second])
    assert chosen != only_second
    assert chosen == fresh.cell_netlists([cell])[cell.name]

    # With both sources present, swapping the directories swaps precedence.
    switched = _tech_on_prebuilt(pdk, tmp_path, [second, first])
    assert switched.revision != run.revision
    assert switched.cell_netlists([cell])[cell.name] == only_second
    assert switched.revision == _tech_on_prebuilt(
        pdk, tmp_path, [second, first]).revision


@pytest.mark.slow
def test_solve_accepts_spaced_paths_from_another_cwd(tmp_path, monkeypatch):
    import shutil

    from conftest import DEMO_CONFIG

    from longhaul.model import default_route
    from longhaul.solve import solve

    # Move the whole self-contained demo under a directory with a space, then run
    # it from an unrelated cwd: every asset path has to survive both.
    assets = tmp_path / "my assets"
    shutil.copytree(DEMO_CONFIG.parent, assets)
    config = assets / "demo.toml"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    tech = load_tech(config, cache_dir=tmp_path / "my cache", workers=2)
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=50.0)
    result = solve(tech, r, 0.5)
    assert result.status == "met", result.error
    assert result.probe is not None
    assert (tech.cache_dir / "probes" / result.probe.key).is_dir()

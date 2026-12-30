import math
import re
from dataclasses import replace

import pytest
from conftest import CONFIG
from helpers import (
    FakeWireRCBackend,
    FixedTransientBackend,
    PlaneChoiceBackend,
    SiteWireRCBackend,
    _demo_text,
    config_with_end_load_drive,
    config_with_key,
    config_with_libraries,
    config_with_osdi,
    config_without_magic_layer,
    demo_cell_library,
    patch_runner,
)

from longhaul.deck import build_deck
from longhaul.errors import ConfigError
from longhaul.model import default_route, end_spec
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


@pytest.mark.usefixtures("fake_tool_identities")
def test_tech_shares_and_reuses_the_plan_time_rc_memo(tmp_path):
    from helpers import WidthLimitBackend

    from longhaul.model import rc_geometry, rc_precheck, wire_geometry

    backend = WidthLimitBackend("Metal4", 0.5)
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=backend)
    base = replace(default_route(tech.cfg, tech.catalog, tech.stack),
                   layer="Metal4", width_factor=1.0)
    wide = replace(base, width_factor=4.0)
    if wire_geometry(tech.stack, wide)[0] <= backend.limit_um:
        raise AssertionError("the test needs a width above the backend's limit")
    refusals = rc_precheck(tech, [rc_geometry(tech.stack, base, backend),
                                  rc_geometry(tech.stack, wide, backend)])
    assert len(refusals) == 1 and "wire RC: planes: KeyError:" in next(iter(refusals.values()))
    calls = backend.calls
    tech.wire(base)
    assert backend.calls == calls  # answered from the plan-time memo
    assert tech.for_run().rc_memo is tech.rc_memo


@pytest.mark.usefixtures("fake_tool_identities")
def test_load_tech_refuses_a_below_choice_that_pairs_with_nothing(tmp_path):
    backend = PlaneChoiceBackend(
        below={"Metal3": ("Metal2", "Metal1")},
        above={"Metal3": ("Metal4", "TopMetal1")},
        pairs={"Metal3": {("Metal1", "Metal4")}})
    with pytest.raises(ConfigError) as caught:
        load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=backend)
    message = str(caught.value)
    assert "planes" in message and "Metal3" in message and "Metal2" in message
    assert "no above plane pairs" in message


@pytest.mark.usefixtures("fake_tool_identities")
def test_load_tech_refuses_an_above_choice_that_pairs_with_nothing(tmp_path):
    backend = PlaneChoiceBackend(
        below={"Metal3": ("Metal2", "Metal1")},
        above={"Metal3": ("Metal4", "TopMetal1")},
        pairs={"Metal3": {("Metal1", "Metal4"), ("Metal2", "Metal4")}})
    with pytest.raises(ConfigError) as caught:
        load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=backend)
    message = str(caught.value)
    assert "planes" in message and "Metal3" in message and "TopMetal1" in message
    assert "no below plane pairs" in message


def test_a_default_route_with_backend_only_planes_now_loads(tmp_path):
    from helpers import config_with_key

    backend = PlaneChoiceBackend(
        below={"Metal4": ("Metal1", "Metal3", "FOX")},
        above={"Metal4": ("TopMetal1", "none")})
    path = config_with_key(tmp_path, "wire.below_layer", "Metal1")
    tech = load_tech(path, cache_dir=tmp_path / "c", wire_rc_backend=backend,
                     transient_backend=FixedTransientBackend())
    assert default_route(tech.cfg, tech.catalog, tech.stack).below_layer == "Metal1"


def test_a_default_fox_the_backend_does_not_offer_is_refused_at_load(tmp_path):
    from helpers import config_with_key

    backend = PlaneChoiceBackend(below={"Metal4": ("Metal3", "Metal1")})
    path = config_with_key(tmp_path, "wire.below_layer", "FOX")
    with pytest.raises(ConfigError, match=r"below_layer.*FOX.*not offered"):
        load_tech(path, cache_dir=tmp_path / "c", wire_rc_backend=backend,
                  transient_backend=FixedTransientBackend())


def test_begin_run_refreshes_any_wire_rc_backend(tmp_path):
    class RecordingBackend(SiteWireRCBackend):
        def __init__(self):
            self.refreshed = []

        def refresh(self, cancel=None):
            self.refreshed.append(cancel)

    backend = RecordingBackend()
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=backend,
                     transient_backend=FixedTransientBackend())
    tech.begin_run()
    assert backend.refreshed == [None]


def test_begin_run_hashes_the_post_refresh_input_set(tmp_path):
    # A dynamic backend whose refresh() discovers a new input file: the
    # hashed set must be the post-refresh one, or the first probe of the new
    # run refuses its own technology as stale.
    discovered = tmp_path / "discovered.txt"

    class DiscoveringBackend(SiteWireRCBackend):
        def __init__(self):
            self.files = []

        def input_files(self):
            return [(p, "rcbackend") for p in self.files]

        def refresh(self, cancel=None):
            discovered.write_text("new input\n")
            if discovered not in self.files:
                self.files.append(discovered)

    backend = DiscoveringBackend()
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=backend,
                     transient_backend=FixedTransientBackend())
    assert str(discovered.resolve()) not in tech.file_hashes
    tech.begin_run()
    assert str(discovered.resolve()) in tech.file_hashes
    assert tech.changed_inputs() == ()


@pytest.mark.parametrize("ignored", ["Metal4", "Metal3", "TopMetal1"])
def test_ignoring_a_layer_the_default_route_uses_is_refused_at_load(tmp_path, ignored):
    from helpers import _config_copy

    path = _config_copy(
        tmp_path, r"^(\[lef\].*?^files = \[.*?\]\n)",
        f'ignore_layers = ["{ignored}"]\n', re.MULTILINE | re.DOTALL)
    with pytest.raises(ConfigError) as caught:
        load_tech(path, cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())
    message = str(caught.value)
    assert ignored in message and "ignore_layers" in message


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
                          netlists=netlists, drive_ohms=1000.0)

    deck, out = run_with_retry(make, tmp_path, None)
    assert {"q_rise", "q_fall", "i_init"} <= set(out.values) <= set(deck.names)
    assert {"a_rise", "at1_rise", "a_fall", "at1_fall"} <= set(out.values)
    # Times in seconds, on this 1 mm route.
    assert 0 < out.values["at1_rise"] - out.values["a_rise"] < 5e-9
    assert 0 < out.values["hi1_rise"] - out.values["lo1_rise"] < 5e-9
    # The route supply delivers charge from the DC operating point it leaks at.
    assert out.values["q_rise"] > 0 and out.values["i_init"] > 0


@pytest.mark.parametrize("field,value", [("layer", "Metal9"), ("below_layer", "Metal4")])
@pytest.mark.usefixtures("fake_tool_identities")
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


def test_a_missing_reducer_binary_names_the_env_and_the_build_command(tmp_path, monkeypatch):
    cfg = _demo_copy(tmp_path)
    monkeypatch.setenv("LONGHAUL_REDUCER", "/tmp/no_such_reducer")
    with pytest.raises(ConfigError, match=r"LONGHAUL_REDUCER"):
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
    assert names == ["sg13cmos5l_inv_4", "sg13cmos5l_buf_4", "sg13cmos5l_inv_2"]


@pytest.mark.slow
def test_end_spec_on_tech_matches_the_model(tech):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    assert tech.end_spec(route).kind == "end_load"
    assert tech.end_spec(route, "restorer").kind == "restorer"


@pytest.mark.usefixtures("fake_tool_identities")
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



@pytest.mark.usefixtures("fake_tool_identities")
def test_cell_netlists_memo_separates_reduction_settings(tmp_path):
    """A shallow-copied variant with other reduction settings shares the memo
    dict, so the memo key must carry those settings: an unreduced variant
    must never be handed the reduced file, nor the original the unreduced one."""
    import copy

    from conftest import DEMO_CONFIG

    tech = load_tech(DEMO_CONFIG, cache_dir=tmp_path / "cache", workers=2)
    variant = copy.copy(tech)
    object.__setattr__(variant, "cfg", replace(tech.cfg, reduce_algorithm="none"))
    cell = tech.catalog.get("std", "buf", 4)
    reduced = tech.cell_netlists([cell])[cell.name]
    unreduced = variant.cell_netlists([cell])[cell.name]
    assert reduced.parent == tmp_path / "cache" / "lpe_reduced"
    assert unreduced != reduced
    assert unreduced.parent != reduced.parent
    assert [ln for ln in unreduced.read_text().splitlines() if ln[:1] in ("R", "r")]
    assert tech.cell_netlists([cell])[cell.name] == reduced
    assert variant.cell_netlists([cell])[cell.name] == unreduced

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
    tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0


def _runner(make_deck, workdir, cancel, retries=3):
    from longhaul.ngspice import RunOutput

    deck = make_deck(None)
    (workdir / f"{deck.edge}.sp").write_text(deck.text)
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None
                                 and deck.end.kind == "restorer" else 0)
    values = {"q_rise": 2e-13, "q_fall": 1.8e-13, "i_init": 1e-6}
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.07
            values[f"irg_{k}_{edge}"] = 0.005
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
    # A successful probe that answers only on stderr (Spectre 24.1's -W) keeps its
    # version; one that answers on both streams is read from stdout.
    on_stderr = bin_dir / "stderr-tool"
    on_stderr.write_text('#!/bin/sh\necho "sub-version 24.1.0.078" >&2\n')
    on_stderr.chmod(0o755)
    assert tool_version(str(on_stderr), "spectre", args=("-W",)) == "sub-version 24.1.0.078"
    on_both = bin_dir / "both-tool"
    on_both.write_text('#!/bin/sh\necho "ngspice-9"\necho "warning: no spinit" >&2\n')
    on_both.chmod(0o755)
    assert tool_version(str(on_both), "ngspice") == "ngspice-9"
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
    tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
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
    run.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
    assert run.revision != first_revision and run.changed_inputs() == ()
    second_netlist = run.cell_netlists([cell])[cell.name]
    assert second_netlist != first_netlist and second_netlist.is_file()
    second = simulate(run, r, 2)
    assert not second.cached and second.key != first_key

    # The identical inputs again select the original reduction and probe.
    source.write_text(original)
    again = _tech_on_prebuilt(pdk, tmp_path, [prebuilt])
    again.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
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


def test_a_netlist_with_other_ports_names_the_file_and_both_port_lists(tmp_path):
    from helpers import six_port_config

    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries
    from longhaul.tech import _wired_netlist

    cfg = load_config(six_port_config(tmp_path))
    cell = build_catalog(cfg, load_libraries(cfg)[0]).get("std", "buf", 4)
    path = tmp_path / "buf_4.spice"
    path.write_text(".subckt sg13cmos5l_buf_4 X A VDD VSS\n.ends\n")
    with pytest.raises(ConfigError) as excinfo:
        _wired_netlist(path, cell)
    message = str(excinfo.value)
    assert str(path) in message
    assert "('X', 'A', 'VDD', 'VSS')" in message
    assert "('VPW', 'X', 'VDD', 'A', 'VNW', 'VSS')" in message
    assert "stale" not in message


def _six_port_cell(tmp_path):
    from helpers import six_port_config

    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries

    cfg = load_config(six_port_config(tmp_path))
    return build_catalog(cfg, load_libraries(cfg)[0]).get("std", "buf", 4)


def test_a_netlist_whose_ports_differ_only_in_case_is_accepted(tmp_path):
    from longhaul.tech import _wired_netlist

    cell = _six_port_cell(tmp_path)
    path = tmp_path / "buf_4.spice"
    path.write_text(".subckt sg13cmos5l_buf_4 vpw x vdd a vnw vss\n.ends\n")
    assert _wired_netlist(path, cell) == path


def test_a_netlist_with_a_port_spelled_two_ways_is_refused(tmp_path):
    from longhaul.tech import _wired_netlist

    cell = _six_port_cell(tmp_path)
    path = tmp_path / "buf_4.spice"
    path.write_text(".subckt sg13cmos5l_buf_4 VPW X VDD A VNW VSS vdd\n.ends\n")
    with pytest.raises(ConfigError, match=r"sg13cmos5l_buf_4.*VDD.*vdd"):
        _wired_netlist(path, cell)


def test_subckt_ports_join_continuations(tmp_path):
    from longhaul.catalog import read_subckts
    from longhaul.tech import _wired_netlist

    cell = _six_port_cell(tmp_path)
    path = tmp_path / "buf_4.spice"
    path.write_text(
        ".subckt sg13cmos5l_buf_4 VPW X VDD\n+ A VNW VSS\n.ends\n")
    assert _wired_netlist(path, cell) == path
    assert read_subckts([path]) == {
        "sg13cmos5l_buf_4": ("VPW", "X", "VDD", "A", "VNW", "VSS")}


def test_a_netlist_title_line_is_not_a_subckt(tmp_path):
    from longhaul.catalog import read_subckts
    from longhaul.tech import _wired_netlist

    cell = _six_port_cell(tmp_path)
    path = tmp_path / "buf_4.spice"
    path.write_text(
        "sg13cmos5l_buf_4 extracted netlist, ports follow on the card\n"
        ".subckt sg13cmos5l_buf_4 VPW X VDD A VNW VSS\n.ends\n")
    assert _wired_netlist(path, cell) == path
    assert read_subckts([path]) == {
        "sg13cmos5l_buf_4": ("VPW", "X", "VDD", "A", "VNW", "VSS")}


def test_load_refuses_a_catalog_vth_without_model_sections(pdk, tmp_path):
    from pathlib import Path

    from helpers import two_vth_catalog

    from longhaul.config import ModelLib
    from longhaul.tech import _check_models

    path = Path("/m/x.lib")  # _check_models reads no file
    models = (ModelLib(path, "Corner_SS", corners=("SS",)),
              ModelLib(path, "STD_Devices", vths=("std",)))
    with pytest.raises(ConfigError, match=r"Vth lvt at corner SS"):
        _check_models(replace(pdk.cfg, models=models), pdk.pvt, two_vth_catalog(pdk.catalog))


def test_load_accepts_a_fully_mapped_two_vth_catalog(pdk, tmp_path):
    from helpers import two_vth_catalog, two_vth_models

    from longhaul.tech import _check_models

    _check_models(replace(pdk.cfg, models=two_vth_models(tmp_path)), pdk.pvt,
                  two_vth_catalog(pdk.catalog))  # no error


@pytest.mark.parametrize(("workers", "slots"), [(8, 4), (3, 1), (1, 1)])
@pytest.mark.usefixtures("fake_tool_identities")
def test_a_tech_prepares_on_half_its_workers(tmp_path, workers, slots):
    from conftest import DEMO_CONFIG

    from longhaul.compute import LOCAL, PREPARATION

    tech = load_tech(DEMO_CONFIG, cache_dir=tmp_path / "cache", workers=workers)
    assert tech.compute.capacity(PREPARATION) == slots
    assert tech.compute.capacity(LOCAL) is None
    # A run shares its window's budget, so concurrent runs share the machine too.
    assert tech.for_run().compute is tech.compute


@pytest.mark.usefixtures("fake_tool_identities")
def test_for_run_shares_the_budget_and_carries_the_client(tmp_path):
    from conftest import DEMO_CONFIG

    tech = load_tech(DEMO_CONFIG, cache_dir=tmp_path / "cache", workers=2)
    client = tech.compute.client("study", interactive=False)
    run = tech.for_run(client=client)
    assert run.compute is tech.compute
    assert run.client() is client
    assert tech.for_run().client() is tech.compute.default_client
    assert tech.client() is tech.compute.default_client


def test_concurrent_for_run_does_not_interleave_identity_refresh(tmp_path):
    import threading
    import time

    tech = load_tech(CONFIG, cache_dir=tmp_path / "c",
                     wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())

    class BlockingBackend(FixedTransientBackend):
        requires_tools = True

        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()
            self._lock = threading.Lock()
            self._current = 0
            self.peak = 0

        def refresh_identity(self, cancel=None):
            with self._lock:
                self._current += 1
                self.peak = max(self.peak, self._current)
            self.entered.set()
            self.release.wait(timeout=5)
            with self._lock:
                self._current -= 1

    backend = BlockingBackend()
    tech.transient_backend = backend
    errors = []

    def run():
        try:
            tech.for_run()
        except BaseException as exc:  # noqa: BLE001 - reported to the asserting thread
            errors.append(exc)

    first = threading.Thread(target=run, daemon=True)
    second = threading.Thread(target=run, daemon=True)
    first.start()
    assert backend.entered.wait(timeout=2)
    second.start()
    deadline = time.monotonic() + 0.05
    while time.monotonic() < deadline:
        assert backend.peak == 1 and second.is_alive()
        time.sleep(0.005)
    backend.release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert backend.peak == 1


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_multi_cell_library_supplies_every_cell(tmp_path):
    path = config_with_libraries(tmp_path, [str(demo_cell_library(tmp_path))])
    tech = load_tech(path, cache_dir=tmp_path / "cache", wire_rc_backend=FakeWireRCBackend())
    cells = [tech.catalog.get("std", "buf", 4), tech.catalog.get("std", "inv", 2)]
    nets = tech.cell_netlists(cells)
    assert all(p.parent.name == "lpe_reduced" for p in nets.values())
    # The reducer writes the directive in upper case; name and port order are kept.
    header = next(line for line in nets["sg13cmos5l_buf_4"].read_text().splitlines()
                  if line.lower().startswith(".subckt"))
    assert header.split()[0].lower() == ".subckt"
    assert header.split()[1:] == ["sg13cmos5l_buf_4", "X", "A", "VDD", "VSS"]


@pytest.mark.usefixtures("fake_tool_identities")
def test_dspf_coordinate_tags_do_not_block_reduction(tmp_path):
    # Every resistor carries DSPF's " $X=... $Y=... $layer=..." tags; the reducer
    # must still read their values, so lump leaves no resistor behind.
    lib = demo_cell_library(tmp_path)
    lib.write_text("".join(
        line.rstrip("\n") + " $X=1.0 $Y=2.0 $layer=Metal1\n" if line.startswith("R") else line
        for line in lib.read_text().splitlines(keepends=True)))
    tech = load_tech(config_with_libraries(tmp_path, [str(lib)]), cache_dir=tmp_path / "cache",
                     wire_rc_backend=FakeWireRCBackend())
    (net,) = tech.cell_netlists([tech.catalog.get("std", "buf", 4)]).values()
    assert "$layer=Metal1" in lib.read_text()
    assert not [line for line in net.read_text().splitlines() if line.startswith("R")]


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_library_include_survives_reduction(tmp_path):
    lib = demo_cell_library(tmp_path, include=True)
    tech = load_tech(config_with_libraries(tmp_path, [str(lib)]), cache_dir=tmp_path / "cache",
                     wire_rc_backend=FakeWireRCBackend())
    (net,) = tech.cell_netlists([tech.catalog.get("std", "buf", 4)]).values()
    assert str((tmp_path / "extra.inc").resolve()) in net.read_text()


@pytest.mark.usefixtures("fake_tool_identities")
def test_prebuilt_directories_come_before_libraries(tmp_path):
    lpe = CONFIG.parent / "ihp-sg13cmos5l" / "lpe"
    path = config_with_libraries(tmp_path, [str(demo_cell_library(tmp_path))],
                                 prebuilt=[str(lpe)], algorithm="none")
    tech = load_tech(path, cache_dir=tmp_path / "cache", wire_rc_backend=FakeWireRCBackend())
    (net,) = tech.cell_netlists([tech.catalog.get("std", "buf", 4)]).values()
    assert net == lpe / "sg13cmos5l_buf_4.spice"


def test_libraries_count_as_lpe_coverage(tmp_path):
    # prebuilt = [], no gds: loads with the library, refuses without it
    with pytest.raises(ConfigError, match="LPE source GDS not found"):
        load_tech(config_with_libraries(tmp_path, []), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())


def test_load_refuses_an_ambiguous_catalog_cell_at_startup(tmp_path):
    lib = demo_cell_library(tmp_path)
    lib.write_text(lib.read_text() + ".subckt SG13CMOS5L_BUF_4 X A VDD VSS\n.ends\n")
    with pytest.raises(ConfigError, match=r"sg13cmos5l_buf_4.*defined 2 times"):
        load_tech(config_with_libraries(tmp_path, [str(lib)]), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())


@pytest.mark.usefixtures("fake_tool_identities")
def test_an_edited_library_is_resplit_at_the_next_run(tmp_path):
    lib = demo_cell_library(tmp_path)
    tech = load_tech(config_with_libraries(tmp_path, [str(lib)], algorithm="none"),
                     cache_dir=tmp_path / "cache", wire_rc_backend=FakeWireRCBackend())
    buf = tech.catalog.get("std", "buf", 4)
    (before,) = tech.cell_netlists([buf]).values()
    lib.write_text(lib.read_text().replace("C21 a_111_82.t1 VSS 0.11856f",
                                           "C21 a_111_82.t1 VSS 0.2f", 1))
    run = tech.for_run()
    (after,) = run.cell_netlists([buf]).values()
    assert run.revision != tech.revision and after != before
    assert "0.2f" in after.read_text()


def _tools(monkeypatch, *names):
    """`shutil.which` knows only `names`; the tool identities are fixed strings."""
    import shutil

    from longhaul import spectre as spectre_module
    from longhaul import tech as tech_module

    monkeypatch.setattr(shutil, "which",
                        lambda name: f"/bin/{name}" if name in names else None)
    monkeypatch.setattr(tech_module, "ngspice_identity", lambda cancel=None: "ngspice-test-id")
    monkeypatch.setattr(tech_module, "magic_identity", lambda cancel=None: "magic-test-id")
    monkeypatch.setattr(spectre_module, "spectre_identity",
                        lambda cancel=None: "spectre-test-id")


def _spectre_config(tmp_path, keep_osdi=False):
    path = config_with_key(tmp_path, "spice.simulator", "spectre")
    if keep_osdi:
        return path
    text, n = re.subn(r"^osdi = \[.*?\]$", "osdi = []", path.read_text(),
                      count=1, flags=re.MULTILINE | re.DOTALL)
    assert n == 1
    path.write_text(text)
    return path


def test_a_spectre_config_needs_spectre_not_ngspice(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    tech = load_tech(_spectre_config(tmp_path), cache_dir=tmp_path / "c",
                     wire_rc_backend=FakeWireRCBackend())
    assert tech.transient_backend.name == "spectre" and tech.ngspice_id == ""


def test_a_spectre_config_without_spectre_names_it(tmp_path, monkeypatch):
    _tools(monkeypatch)
    with pytest.raises(ConfigError, match="spectre is not on the PATH"):
        load_tech(_spectre_config(tmp_path), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())


def test_the_default_config_needs_ngspice_not_spectre(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice")
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=FakeWireRCBackend())
    assert tech.transient_backend.name == "ngspice"


def test_a_spectre_config_refuses_osdi_at_load(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        load_tech(_spectre_config(tmp_path, keep_osdi=True), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())


def test_an_injected_spectre_backend_needs_no_ngspice(tmp_path, monkeypatch):
    from longhaul.spectre import SpectreTransientBackend

    _tools(monkeypatch, "spectre")
    tech = load_tech(_spectre_config(tmp_path), cache_dir=tmp_path / "c",
                     wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=SpectreTransientBackend("injected"))
    assert tech.ngspice_id == ""
    assert tech.transient_backend.identity == "spectre:injected"


def test_begin_run_refreshes_the_spectre_identity(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    tech = load_tech(_spectre_config(tmp_path), cache_dir=tmp_path / "c",
                     wire_rc_backend=FakeWireRCBackend())
    assert tech.transient_backend.identity == "spectre:spectre-test-id"
    from longhaul import spectre as spectre_module

    monkeypatch.setattr(spectre_module, "spectre_identity", lambda cancel=None: "v2")
    run = tech.for_run()
    run.begin_run()
    assert run.transient_backend.identity == "spectre:v2"
    assert run.ngspice_id == ""


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_cut_layer_without_lef_resistance_is_refused_at_load(tmp_path):
    from helpers import _config_copy

    source = CONFIG.parent / "ihp-sg13cmos5l" / "lef" / "sg13cmos5l_tech.lef"
    lines = source.read_text().splitlines()
    at = next(i for i, line in enumerate(lines) if line.strip() == "LAYER Via2")
    for i in range(at, len(lines)):
        if lines[i].strip().startswith("RESISTANCE"):
            del lines[i]
            break
    broken = tmp_path / "tech-no-via2-resistance.lef"
    broken.write_text("\n".join(lines) + "\n")
    path = _config_copy(tmp_path, re.escape(str(source)), str(broken))
    with pytest.raises(ConfigError) as excinfo:
        load_tech(path, cache_dir=tmp_path / "c", wire_rc_backend=SiteWireRCBackend())
    message = str(excinfo.value)
    assert "Via2" in message and str(broken) in message and "site" in message


@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf])
def test_a_backend_via_resistance_that_is_not_positive_and_finite_is_refused(
        tmp_path, bad):
    class Overlay(SiteWireRCBackend):
        def via_cut_ohm(self, cfg, pvt, cut_layer, stack, rules=None):
            return bad
    with pytest.raises(ConfigError) as excinfo:
        load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=Overlay(),
                  transient_backend=FixedTransientBackend())
    message = str(excinfo.value)
    assert "Via1" in message and "site" in message
    assert "not positive and finite" in message


def _site_config(tmp_path, backend="helpers:site_wire_backend", simulator="ngspice",
                 lpe_gds=False, magicrc=False):
    """A demo config copy whose [rc] names only a site backend (plus magicrc if asked)."""
    drop = {"magic_tech", "corner", "magic_style", "tc_reference_c", "backend"}
    if not magicrc:
        drop.add("magicrc")
    lines = []
    section = None
    for line in _demo_text().splitlines():
        header = re.match(r"\[([^\]]+)\]", line)
        if header:
            section = header.group(1)
            if section in ("rc.magic_layers", "rc.magic_vias", "rc.tc1_ppm_per_k"):
                continue
            lines.append(line)
            if section == "rc":
                lines.append(f'backend = "{backend}"')
            continue
        if section in ("rc.magic_layers", "rc.magic_vias", "rc.tc1_ppm_per_k"):
            continue
        if section == "rc" and line.split("=")[0].strip() in drop:
            continue
        lines.append(line)
    text = "\n".join(lines) + "\n"
    text, n = re.subn(r"^simulator = .*$", f'simulator = "{simulator}"', text,
                      count=1, flags=re.MULTILINE)
    assert n == 1
    if simulator == "spectre":
        text, n = re.subn(r"^osdi = \[.*?\]$", "osdi = []", text, count=1,
                          flags=re.MULTILINE | re.DOTALL)
        assert n == 1
    if lpe_gds:
        gds = tmp_path / "empty.gds"
        gds.write_bytes(b"")
        text, n = re.subn(r"^prebuilt = \[.*?\]$", f'prebuilt = []\ngds = "{gds}"', text,
                          count=1, flags=re.MULTILINE | re.DOTALL)
        assert n == 1
    path = tmp_path / "site.toml"
    path.write_text(text)
    return path


def test_a_site_backend_needs_no_magic_and_no_magic_keys(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice")
    tech = load_tech(_site_config(tmp_path), cache_dir=tmp_path / "c")
    assert tech.magic_id == "" and tech.rules is None
    assert tech.wire_rc_backend.name == "site"


def test_a_site_backend_needs_no_core_patch(tmp_path, monkeypatch, capsys):
    from longhaul.cache import check_configured_files
    from longhaul.cli import main

    _tools(monkeypatch, "ngspice")
    data = tmp_path / "site.csv"
    data.write_text("0.05\n")
    path = _site_config(tmp_path, backend="rc_seams_site_backend:make_backend")
    path.write_text(path.read_text() + '\n[rc.options]\ndata = "site.csv"\n')

    tech = load_tech(path, cache_dir=tmp_path / "c")
    assert tech.wire_rc_backend.name == "seams-site"
    assert tech.file_hashes[str(data.resolve())].startswith("sha256:")
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    wire = tech.wire(route)
    assert wire.r_ohm_per_um == pytest.approx(0.05 / wire.width_um)

    away = tmp_path / "away.csv"
    data.rename(away)
    try:
        with pytest.raises(ConfigError, match=r"rc\.options\.data"):
            check_configured_files(tech.cfg, tech.wire_rc_backend)
    finally:
        away.rename(data)

    before = tech.revision
    data.write_text("0.06\n")
    touched = load_tech(path, cache_dir=tmp_path / "c2")
    assert touched.revision != before
    assert touched.file_hashes[str(data.resolve())] != tech.file_hashes[
        str(data.resolve())]

    assert main(["check", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "Wire RC: seams-site" in out and f"data={data}" in out


def test_spectre_with_a_site_backend_needs_neither_ngspice_nor_magic(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    config_path = _site_config(tmp_path, simulator="spectre")
    rc_keys = []
    in_rc = False
    for line in config_path.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_rc = stripped == "[rc]"
        elif in_rc and stripped and not stripped.startswith("#"):
            rc_keys.append(stripped)
    assert rc_keys == ['backend = "helpers:site_wire_backend"']
    tech = load_tech(config_path, cache_dir=tmp_path / "c")
    assert (tech.transient_backend.name, tech.wire_rc_backend.name) == ("spectre", "site")
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    end = end_spec(tech.cfg, tech.catalog, route)
    wire = tech.wire(route, end_cell=end.cell)
    cells = [tech.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    deck = tech.transient_backend.build_deck(
        tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, 2, "rise", None, end,
        {c.name: tech.cfg.netlists[0] for c in cells}, drive_ohms=1000.0)
    cuts = tech.stack.vias_between(
        tech.catalog.get(route.vth, route.family, route.drive).pin_layer, route.layer)
    # The demo tech LEF's per-cut RESISTANCE values, written out so the check does
    # not reuse the code under test.
    lef_ohms = {"Via1": 20.0, "Via2": 20.0, "Via3": 20.0, "TopVia1": 4.0}
    assert cuts and wire.via_up_ohm == pytest.approx(
        sum(lef_ohms[c] for c in cuts) / wire.cuts)
    assert ".probe tran" in deck.text


def test_gds_extraction_needs_magicrc_under_a_site_backend(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice", "magic")
    with pytest.raises(ConfigError, match=r"rc\.magicrc"):
        load_tech(_site_config(tmp_path, lpe_gds=True), cache_dir=tmp_path / "c")


def test_gds_extraction_needs_magic_under_a_site_backend(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice")
    with pytest.raises(ConfigError, match="magic is not on the PATH"):
        load_tech(_site_config(tmp_path, lpe_gds=True, magicrc=True),
                  cache_dir=tmp_path / "c")


@pytest.mark.parametrize("spec", ["no_such_module:make", "helpers:no_such_name", "helpers:route"])
@pytest.mark.usefixtures("fake_tool_identities")
def test_a_bad_site_backend_names_rc_backend(tmp_path, spec):
    with pytest.raises(ConfigError, match=r"rc\.backend"):
        load_tech(_site_config(tmp_path, backend=spec), cache_dir=tmp_path / "c")


def test_concurrent_cell_netlists_build_the_same_cell_once(pdk, tmp_path, monkeypatch):
    import shutil
    import threading
    import time

    from longhaul import tech as tech_module

    cell = pdk.catalog.get("std", "buf", 4)
    prebuilt = tmp_path / "prebuilt"
    prebuilt.mkdir()
    shutil.copy2(_shipped_netlist(cell), prebuilt / f"{cell.name}.spice")
    tech = _bare_tech(pdk, tmp_path, [prebuilt])
    calls = []
    lock = threading.Lock()

    def fake_reduce(cfg, cache, src, cancel=None):
        with lock:
            calls.append(src)
        time.sleep(0.1)  # hold the build open so the other threads pile up
        return src

    monkeypatch.setattr(tech_module, "reduced_cell_netlist", fake_reduce)
    results, errors = [], []

    def one():
        try:
            results.append(tech.cell_netlists([cell]))
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    threads = [threading.Thread(target=one) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not errors and len(results) == 4
    assert calls == [prebuilt / f"{cell.name}.spice"]
    assert all(result == results[0] for result in results)


def test_concurrent_cell_libraries_are_parsed_once(pdk, tmp_path, monkeypatch):
    import threading
    import time

    from longhaul import tech as tech_module
    from longhaul.tech import Tech

    libs = (tmp_path / "a.lib", tmp_path / "b.lib")
    cfg = replace(pdk.cfg, lpe_prebuilt_libraries=libs)
    tech = Tech(cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules, {},
                "ngspice-test", "magic-test", tmp_path / "cache", 1,
                FakeWireRCBackend(), FixedTransientBackend())
    calls = []
    lock = threading.Lock()

    def fake_read(path):
        with lock:
            calls.append(path)
        time.sleep(0.05)
        return object()

    monkeypatch.setattr(tech_module, "read_library", fake_read)
    results, errors = [], []

    def one():
        try:
            results.append(tech._cell_libraries())
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    threads = [threading.Thread(target=one) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not errors and len(results) == 4
    assert calls == list(libs)
    assert all(result is results[0] for result in results)


def test_a_build_finishing_after_a_revision_clear_is_not_memoised(
        pdk, tmp_path, monkeypatch):
    import shutil
    import threading

    from longhaul import tech as tech_module

    cell = pdk.catalog.get("std", "buf", 4)
    prebuilt = tmp_path / "prebuilt"
    prebuilt.mkdir()
    shutil.copy2(_shipped_netlist(cell), prebuilt / f"{cell.name}.spice")
    tech = _bare_tech(pdk, tmp_path, [prebuilt])
    entered, release_build = threading.Event(), threading.Event()

    def fake_reduce(cfg, cache, src, cancel=None):
        entered.set()
        release_build.wait(10)
        return src

    monkeypatch.setattr(tech_module, "reduced_cell_netlist", fake_reduce)
    results, errors = [], []

    def build():
        try:
            results.append(tech.cell_netlists([cell]))
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    thread = threading.Thread(target=build, daemon=True)
    thread.start()
    try:
        assert entered.wait(5), "the build never started"
        # A new logical run opens while the build is still in flight: the
        # revision moves, and the memo is cleared under it.
        monkeypatch.setattr(tech_module, "technology_revision", lambda _tech: "v2")
        monkeypatch.setattr(tech_module, "_metadata",
                            lambda cfg, workers=None, liberty_cache=None, index_dir=None, cancel=None: (
                                pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules))
        tech.begin_run()
    finally:
        release_build.set()
    thread.join(10)
    assert not errors and len(results) == 1
    # The in-flight caller still gets its netlist, but the new revision
    # must not serve a netlist built from the old run's inputs.
    assert results[0] == {cell.name: prebuilt / f"{cell.name}.spice"}
    assert not tech._netlists


def test_liberty_is_parsed_once_for_load_and_hashes(tmp_path, monkeypatch):
    from pathlib import Path

    import liberty_tools
    from helpers import FakeWireRCBackend, FixedTransientBackend

    from longhaul.cache import changed_inputs, input_file_hashes
    from longhaul.liberty import find_libraries

    calls = {}
    real = liberty_tools.parse_file

    def counting(path, **kwargs):
        key = Path(path).resolve()
        calls[key] = calls.get(key, 0) + 1
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", counting)
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c",
                     wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())
    tech.begin_run()
    changed_inputs(tech)
    input_file_hashes(tech.cfg, liberty_cache=tech.liberty_cache)
    assert calls
    assert all(count == 1 for count in calls.values()), calls
    assert len(calls) == len(find_libraries(tech.cfg))


@pytest.mark.usefixtures("fake_tool_identities")
def test_load_tech_with_a_liberty_cache_parses_the_libraries_once(tmp_path, monkeypatch):
    import liberty_tools

    from longhaul.liberty import LibertyCache

    calls = []
    real = liberty_tools.parse_file

    def counting(path, **kwargs):
        calls.append(path)
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", counting)
    cache = LibertyCache()
    first = load_tech(CONFIG, cache_dir=tmp_path / "c1", liberty_cache=cache)
    assert len(calls) >= 1
    parsed = len(calls)
    second = load_tech(CONFIG, cache_dir=tmp_path / "c2", liberty_cache=cache)
    assert len(calls) == parsed
    assert first.catalog.cells == second.catalog.cells
    assert first.liberty_cache is cache and second.liberty_cache is cache
    assert first.for_run().liberty_cache is cache


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_backend_with_invalid_plane_choices_is_refused_at_load(tmp_path):
    """#17: a site backend's plane choices are checked for every layer at load,
    so a broken one fails as a config error, not inside a GUI slot."""
    backend = PlaneChoiceBackend(below={"Metal3": ("FOX", "Metal5")})
    with pytest.raises(ConfigError) as excinfo:
        load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=backend)
    message = str(excinfo.value)
    assert "planes" in message and "Metal3" in message and "'Metal5'" in message


@pytest.mark.usefixtures("fake_tool_identities")
def test_the_cell_filter_builds_the_same_catalog(tmp_path, monkeypatch):
    import liberty_tools

    reference = load_tech(CONFIG, cache_dir=tmp_path / "reference")
    real = liberty_tools.parse_file

    def unfiltered(path, **kwargs):
        kwargs.pop("cell_regex", None)
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", unfiltered)
    plain = load_tech(CONFIG, cache_dir=tmp_path / "c")
    assert plain.catalog.cells == reference.catalog.cells


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_look_around_cell_regex_builds_the_same_catalog(
        tmp_path, caplog):
    import logging

    from helpers import config_with_key

    reference = load_tech(CONFIG, cache_dir=tmp_path / "reference")
    path = config_with_key(
        tmp_path, "cells.regex",
        r"(?!.*_lp)sg13cmos5l_(?P<family>buf|inv)_(?P<drive>[0-9]+)")
    with caplog.at_level(logging.WARNING, logger="longhaul.liberty"):
        filtered = load_tech(path, cache_dir=tmp_path / "c")
    assert filtered.catalog.cells == reference.catalog.cells
    assert not [r for r in caplog.records if "unfiltered" in r.getMessage()]
    assert not [r for r in caplog.records if "look-around" in r.getMessage()]


@pytest.mark.usefixtures("fake_tool_identities")
def test_lef_prefilter_narrows_liberty_cell_regex_and_ignores_non_lef_cells(
        tmp_path, monkeypatch):
    import re

    import liberty_tools

    from helpers import config_with_key

    # Broad regex matches 2-input gates (and2, ebufn) as well as 1-in/1-out cells;
    # LEF pre-filtering should pass only the 1-in/1-out LEF macros to Liberty.
    path = config_with_key(
        tmp_path, "cells.regex",
        r"^sg13cmos5l_(?P<family>ebufn|buf|inv|and2)_(?P<drive>[0-9]+)$")
    seen_patterns = []
    real_parse = liberty_tools.parse_file

    def spy(lib_path, **kwargs):
        seen_patterns.append(kwargs.get("cell_regex"))
        return real_parse(lib_path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", spy)
    loaded = load_tech(path, cache_dir=tmp_path / "c")
    assert len(loaded.catalog.cells) == 10
    assert seen_patterns
    rx = re.compile(seen_patterns[0])
    assert rx.fullmatch("sg13cmos5l_buf_4")
    assert rx.fullmatch("sg13cmos5l_inv_4")
    assert not rx.fullmatch("sg13cmos5l_ebufn_4")
    assert not rx.fullmatch("sg13cmos5l_and2_1")

    # Dropping a macro from the LEF excludes it before Liberty rather than failing
    # with "no LEF macro", while leaving the remaining LEF-present cells usable.
    from longhaul.config import load_config

    cfg = load_config(CONFIG)
    tech_lef, cells_lef = cfg.lef_files
    lef_text = cells_lef.read_text()
    m = re.search(r"^MACRO sg13cmos5l_buf_2\b.*?^END sg13cmos5l_buf_2\b[^\n]*\n",
                  lef_text, re.M | re.S)
    assert m is not None
    trimmed_lef = tmp_path / "trimmed.lef"
    trimmed_lef.write_text(lef_text[:m.start()] + lef_text[m.end():])
    trimmed_toml = tmp_path / "trimmed.toml"
    trimmed_toml.write_text(
        CONFIG.read_text()
        .replace('ihp-sg13cmos5l/lef/sg13cmos5l_tech.lef', str(tech_lef))
        .replace('ihp-sg13cmos5l/lef/sg13cmos5l_stdcell.lef', str(trimmed_lef))
        .replace('"ihp-sg13cmos5l/', f'"{CONFIG.parent / "ihp-sg13cmos5l"}/')
        .replace('"bin/', f'"{CONFIG.parent / "bin"}/'))
    trimmed_tech = load_tech(trimmed_toml, cache_dir=tmp_path / "c2")
    assert ("std", "buf", 2) not in trimmed_tech.catalog.cells
    assert trimmed_tech.catalog.drives("std", "buf") == [1, 4, 8, 16]


@pytest.mark.usefixtures("fake_tool_identities")
def test_load_tech_explicit_run_is_kept_without_pinning_it_globally(
        tmp_path, monkeypatch):
    from longhaul.run_dir import RunPaths, current_run_paths, reset_run_paths

    reset_run_paths()
    monkeypatch.setenv("LONGHAUL_ROOT", str(tmp_path / "ambient"))
    explicit = RunPaths(root=tmp_path / "explicit", run_id="r1")
    try:
        loaded = load_tech(CONFIG, run=explicit)
        assert loaded.run == explicit
        assert loaded.cache_dir == explicit.cache_dir.resolve()
        assert loaded.farm_dir == explicit.farm_dir
        assert loaded.assets_dir == explicit.assets_dir
        # The explicit run belongs to this tech; the ambient pin is untouched
        # (and was not promoted: a LONGHAUL_ROOT change still moves it).
        assert current_run_paths().root == (tmp_path / "ambient").resolve()
    finally:
        reset_run_paths()


@pytest.mark.usefixtures("fake_tool_identities")
def test_load_tech_uses_active_run_paths_and_sets_mplconfigdir(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from longhaul.run_dir import create_run_paths

    umbrella = tmp_path / "umbrella"
    monkeypatch.setenv("LONGHAUL_ROOT", str(umbrella))
    run = create_run_paths(root=umbrella)
    loaded = load_tech(CONFIG)
    assert loaded.run == run
    assert loaded.cache_dir == run.cache_dir.resolve()
    assert loaded.sweeps_dir == run.sweeps_dir
    assert loaded.optimizations_dir == run.optimizations_dir
    assert loaded.tmp_dir == run.tmp_dir
    assert loaded.farm_dir == run.farm_dir
    assert Path(os.environ["MPLCONFIGDIR"]) == run.mpl_config_dir


# --- Issue #68: run copies, staged begin_run, Magic identity, run pinning -----


def _fake_backends_tech(tmp_path):
    return load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())


def test_a_copy_drops_netlists_built_before_another_copy_refreshed_the_backend(tmp_path):
    from pathlib import Path

    tech = _fake_backends_tech(tmp_path)
    tab_b = tech.for_run()
    tab_b._netlists[("buf", False)] = Path("/tmp/buf-under-v1.spice")
    tech.wire_rc_backend.identity_value = "magic:test-v2"  # tab A refreshes in place
    tech.begin_run()
    tab_b2 = tab_b.for_run()
    assert tab_b2.revision == tech.revision
    assert ("buf", False) not in tab_b2._netlists


def test_another_copys_revision_move_keeps_this_copys_rc_memo(tmp_path):
    from longhaul.model import RcGeometry

    tech = _fake_backends_tech(tmp_path)
    tab_b = tech.for_run()
    geometry = RcGeometry("Metal4", 0.2, 0.4, "Metal3", "TopMetal1")
    tab_b.rc_memo.put(geometry, "refused")
    tech.wire_rc_backend.identity_value = "magic:test-v2"
    tech.begin_run()
    assert tech.revision != tab_b.revision
    assert tab_b.rc_memo.get(geometry) == "refused"
    assert tech.rc_memo.get(geometry) is None


def test_a_failed_begin_run_leaves_the_technology_unchanged(tmp_path, monkeypatch):
    from pathlib import Path

    import longhaul.tech as tech_module

    tech = _fake_backends_tech(tmp_path)
    tech._netlists[("buf", False)] = Path("/tmp/buf.spice")
    tech._libraries = ["libs"]
    before = (tech.revision, dict(tech.file_hashes), tech.catalog, tech.pvt)

    def failing(*_args, **_kwargs):
        raise ConfigError("metadata failed")

    monkeypatch.setattr(tech_module, "_metadata", failing)
    tech.wire_rc_backend.identity_value = "magic:test-v2"
    with pytest.raises(ConfigError, match="metadata failed"):
        tech.begin_run()
    assert (tech.revision, tech.file_hashes, tech.catalog, tech.pvt) == before
    assert ("buf", False) in tech._netlists and tech._libraries == ["libs"]


def test_begin_run_hands_its_cancel_token_to_the_metadata_load(tmp_path, monkeypatch):
    import longhaul.tech as tech_module
    from longhaul.ngspice import Cancelled, CancelToken

    tech = _fake_backends_tech(tmp_path)
    token = CancelToken()
    seen = []

    def cancelling(*_args, cancel=None, **_kwargs):
        seen.append(cancel)
        assert cancel is not None
        cancel.cancel()
        raise Cancelled("cancelled")

    monkeypatch.setattr(tech_module, "_metadata", cancelling)
    tech.wire_rc_backend.identity_value = "magic:test-v2"
    with pytest.raises(Cancelled):
        tech.begin_run(token)
    assert seen == [token]


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_tool_needing_site_backend_picks_up_a_moved_magic_id(tmp_path, monkeypatch):
    import longhaul.tech as tech_module

    class ToolSite(SiteWireRCBackend):
        requires_tools = True

    monkeypatch.setattr(tech_module, "magic_identity", lambda cancel=None: "magic-OLD")
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=ToolSite(),
                     transient_backend=FixedTransientBackend())
    assert tech.magic_id == "magic-OLD"
    before = tech.revision
    monkeypatch.setattr(tech_module, "magic_identity", lambda cancel=None: "magic-NEW")
    tech.begin_run()
    assert tech.magic_id == "magic-NEW"
    assert tech.revision != before


def test_load_tech_reads_metadata_inside_its_own_explicit_run(tmp_path, monkeypatch):
    import threading

    import longhaul.tech as tech_module
    from longhaul.run_dir import RunPaths, current_run_paths

    original = tech_module._metadata
    seen = {}
    both_inside = threading.Barrier(2, timeout=10)

    def spying(cfg, *args, **kwargs):
        name = threading.current_thread().name
        seen[name] = current_run_paths()
        both_inside.wait()  # the two loads overlap here
        return original(cfg, *args, **kwargs)

    monkeypatch.setattr(tech_module, "_metadata", spying)
    runs = {name: RunPaths(root=tmp_path / name, run_id=name) for name in ("one", "two")}
    errors = []

    def load(name):
        try:
            load_tech(CONFIG, cache_dir=tmp_path / name / "cache",
                      wire_rc_backend=FakeWireRCBackend(),
                      transient_backend=FixedTransientBackend(), run=runs[name])
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    threads = [threading.Thread(target=load, args=(name,), name=name) for name in runs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors
    assert seen == runs


def test_the_magic_backend_extracts_into_the_runs_assets(pdk, tmp_path, monkeypatch):
    from longhaul import magic_cap
    from longhaul.wire_rc import MagicWireRCBackend

    seen = {}

    def recording(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop after the call")

    monkeypatch.setattr(magic_cap, "extract_cap_per_um", recording)
    backend = MagicWireRCBackend(tmp_path / "magicrc", "style", "id", tmp_path,
                                 assets_dir=tmp_path / "assets")
    with pytest.raises(RuntimeError, match="stop after the call"):
        backend._cap_per_um(pdk.cfg, pdk.cfg.layer, 0.2, 0.4, None, None, 1.0, 1.0,
                            pdk.stack, None)
    assert seen["assets_dir"] == tmp_path / "assets"

import dataclasses
import hashlib
import json
import types
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import config_with_libraries, demo_cell_library, route
from helpers import fake_tech as make_fake_tech

import longhaul
from longhaul import deck
from longhaul.cache import (
    _config_settings,
    append_jsonl,
    check_configured_files,
    default_cache_dir,
    file_closure,
    input_file_hashes,
    probe_key,
    publish_atomic,
    remove_stale_staging,
    run_settings,
)
from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.magic_cap import CapPerUm
from longhaul.model import wire_model

MODELS = Path(__file__).parents[1] / "src/longhaul/demo/ihp-sg13cmos5l/ngspice/models"


def hashes_of(paths):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


@pytest.fixture
def fake_tech(pdk, tmp_path):
    tech = make_fake_tech(pdk, tmp_path)
    tech.file_hashes = {"/a": "1"}
    return tech


def tech_with(pdk, tmp_path, **cfg_changes):
    """A fake Tech whose config has fields replaced; the wire model sees them too."""
    tech = make_fake_tech(pdk, tmp_path)
    tech.file_hashes = {"/a": "1"}
    tech.cfg = replace(pdk.cfg, **cfg_changes)
    return tech


def test_cache_home_is_isolated(tmp_path_factory):
    import os

    home = Path(os.environ["XDG_CACHE_HOME"])
    assert home.is_relative_to(tmp_path_factory.getbasetemp())


def test_closure_follows_model_includes():
    names = {p.name for p in file_closure([MODELS / "cornerMOSlv.lib"])}
    assert {"cornerMOSlv.lib", "sg13g2_moslv_mod.lib", "sg13g2_moslv_parm.lib"} <= names


def test_included_file_change_changes_hash(tmp_path):
    (tmp_path / "top.lib").write_text('.LIB tt\n.include "inner.lib"\n.ENDL tt\n')
    (tmp_path / "inner.lib").write_text("* a\n")
    a = hashes_of(file_closure([tmp_path / "top.lib"]))
    (tmp_path / "inner.lib").write_text("* b\n")
    assert hashes_of(file_closure([tmp_path / "top.lib"])) != a


def test_closure_parsing_rules(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / "top.lib").write_text(
        ".LIB tt\n"
        "  .INCLUDE sub/a.lib\n"
        "* .include commented.lib\n"
        '.inc "b.lib"\n'
        '.LIB "c.lib" sec\n'
        ".ENDL tt\n")
    (sub / "a.lib").write_text(".include d.lib\n")  # relative to sub/
    (sub / "d.lib").write_text("* d\n")
    for n in ("b.lib", "c.lib", "commented.lib"):
        (tmp_path / n).write_text("* x\n")
    names = [p.name for p in file_closure([tmp_path / "top.lib"])]
    assert sorted(names) == ["a.lib", "b.lib", "c.lib", "d.lib", "top.lib"]
    assert [str(p) for p in file_closure([tmp_path / "top.lib"])] == sorted(
        str(p) for p in file_closure([tmp_path / "top.lib"]))


def test_closure_one_arg_lib_is_section_and_missing_include_tolerated(tmp_path):
    (tmp_path / "top.lib").write_text(".LIB tt\n.include gone.lib\n.ENDL tt\n")
    got = file_closure([tmp_path / "top.lib"])
    assert [p.name for p in got] == ["gone.lib", "top.lib"]


def test_closure_cycle_terminates(tmp_path):
    (tmp_path / "a.lib").write_text(".include b.lib\n")
    (tmp_path / "b.lib").write_text(".include a.lib\n")
    assert [p.name for p in file_closure([tmp_path / "a.lib"])] == ["a.lib", "b.lib"]


def test_input_file_hashes_real_config(pdk):
    h = input_file_hashes(pdk.cfg)
    assert all(Path(k).is_absolute() for k in h)
    assert str(pdk.cfg.magic_tech.resolve()) in h
    assert any(k.endswith("sg13g2_moslv_parm.lib") for k in h)
    assert str(pdk.cfg.osdi[0].resolve()) in h


def test_input_file_hashes_missing_include_and_missing_config_file(pdk, tmp_path):
    inner = tmp_path / "top.lib"
    inner.write_text(".include gone.lib\n")
    cfg = replace(pdk.cfg, models=(replace(pdk.cfg.models[0], path=inner),), netlists=())
    h = input_file_hashes(cfg)
    assert h[str((tmp_path / "gone.lib").resolve())] == "missing"
    cfg = replace(pdk.cfg, lef_files=(tmp_path / "nope.lef",))
    with pytest.raises(ConfigError, match="nope.lef"):
        input_file_hashes(cfg)


def test_run_settings_record_model_corners_and_vths(pdk, fake_tech):
    (entry,) = _config_settings(fake_tech)["models"]
    assert entry["corners"] == [] and entry["vths"] == []


def test_probe_key_follows_the_resolved_model_sections(pdk, fake_tech, tmp_path):
    r = route(pdk)
    before = probe_key(fake_tech, r, 3)
    (m,) = fake_tech.cfg.models
    fake_tech.cfg = replace(fake_tech.cfg, models=(replace(m, section="MOS_{corner}"),))
    assert probe_key(fake_tech, r, 3) != before  # exact spelling reaches the key


def test_probe_key_tracks_inputs(pdk, fake_tech):
    r = route(pdk)
    assert probe_key(fake_tech, r, 3) == probe_key(fake_tech, r, 3)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, r, 4)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, replace(r, spacing_factor=2.0), 3)
    assert "max_tran" not in json.dumps(dataclasses.asdict(r))
    other = types.SimpleNamespace(**{**vars(fake_tech), "file_hashes": {"/a": "2"}})
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)
    other = types.SimpleNamespace(**{**vars(fake_tech), "ngspice_id": "ng2"})
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)
    other = tech_with(pdk, fake_tech.cache_dir, tran_step_ps=5.0, tran_step_auto=False)
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)


def test_probe_key_covers_the_resolved_geometry(pdk, fake_tech):
    r = route(pdk)
    stack = replace(pdk.stack, routing=tuple(
        replace(layer, pitch_x_um=0.96) if layer.name == r.layer else layer
        for layer in pdk.stack.routing))
    other = types.SimpleNamespace(**{**vars(fake_tech), "stack": stack})
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)  # ty: ignore[invalid-argument-type]


def _sides_route(pdk, sides):
    return route(pdk, sides=sides)


def test_active_and_lumped_keys_differ(pdk, fake_tech):
    from longhaul.sides import SideRoutes

    r = route(pdk)
    assert probe_key(fake_tech, r, 3) != probe_key(
        fake_tech, _sides_route(pdk, SideRoutes(active=True)), 3)


def test_inactive_keys_ignore_the_dialog_settings(pdk, fake_tech):
    from longhaul.sides import Aggressor, SideRoutes

    r = route(pdk)
    inactive = _sides_route(pdk, SideRoutes(False, 7.0, Aggressor("same", 30.0, 0.2)))
    assert probe_key(fake_tech, inactive, 3) == probe_key(fake_tech, r, 3)


def test_active_keys_follow_every_setting(pdk, fake_tech):
    from longhaul.sides import Aggressor, SideRoutes

    base = _sides_route(pdk, SideRoutes(active=True, period_ns=5.0))
    before = probe_key(fake_tech, base, 3)
    variants = [
        SideRoutes(active=True, period_ns=6.0),
        SideRoutes(active=True, left=Aggressor("same")),
        SideRoutes(active=True, right=Aggressor("same")),
        SideRoutes(active=True, left=Aggressor("opposite", phase_deg=45.0)),
        SideRoutes(active=True, right=Aggressor("opposite", stagger=0.25)),
    ]
    for sides in variants:
        assert probe_key(fake_tech, _sides_route(pdk, sides), 3) != before, sides


def test_ignored_fields_do_not_split_active_keys(pdk, fake_tech):
    from longhaul.sides import Aggressor, SideRoutes

    shield_phase = _sides_route(pdk, SideRoutes(
        active=True, left=Aggressor("shield", phase_deg=90.0, stagger=0.3)))
    shield_plain = _sides_route(pdk, SideRoutes(active=True, left=Aggressor("shield")))
    assert probe_key(fake_tech, shield_phase, 3) == probe_key(fake_tech, shield_plain, 3)
    static_phase = _sides_route(pdk, SideRoutes(
        active=True, right=Aggressor("static0", phase_deg=90.0)))
    static_plain = _sides_route(pdk, SideRoutes(active=True, right=Aggressor("static0")))
    assert probe_key(fake_tech, static_phase, 3) == probe_key(fake_tech, static_plain, 3)


def test_probe_key_tracks_the_max_transition_limit(pdk, fake_tech):
    # The first stage starts from the limit, so a probe answers one limit only.
    r = route(pdk)
    assert probe_key(fake_tech, r, 3, max_tran_ns=0.2) != probe_key(
        fake_tech, r, 3, max_tran_ns=0.3)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, r, 3, max_tran_ns=0.2)


# Config-only inputs that change the deck; each must change the probe key.
CONFIG_ONLY = {
    "end_load_drive": lambda c: {"end_load_drive": 8},
    "end_load_family": lambda c: {"end_load_family": "inv"},
    "tc1_ppm_per_k": lambda c: {
        "tc1_ppm_per_k": {**c.tc1_ppm_per_k, "Metal4": 2 * c.tc1_ppm_per_k["Metal4"]}},
    "tc_reference_c": lambda c: {"tc_reference_c": 0.0},
    "model_section": lambda c: {
        "models": tuple(replace(m, section=m.section + "_x") for m in c.models)},
    "magic_layers": lambda c: {"magic_layers": {**c.magic_layers, "Metal4": "metal5"}},
    "magic_vias": lambda c: {"magic_vias": {**c.magic_vias, "Via1": "via4"}},
    "polarity_policy": lambda c: {"polarity_policy": "even"},
    "restore_drive": lambda c: {"restore_drive": 4},
    "restore_fanout": lambda c: {"restore_fanout": 5},
    "reduce_algorithm": lambda c: {"reduce_algorithm": "ticer"},
    "reduce_short_body_to_rail": lambda c: {"reduce_short_body_to_rail": False},
    "tran_step_scale": lambda c: {"tran_step_scale": 0.5},
}


@pytest.mark.parametrize("name", sorted(CONFIG_ONLY))
def test_probe_key_tracks_config_only_input(pdk, tmp_path, name):
    r = route(pdk)
    base = probe_key(tech_with(pdk, tmp_path), r, 3)
    changed = tech_with(pdk, tmp_path, **CONFIG_ONLY[name](pdk.cfg))
    assert probe_key(changed, r, 3) != base


def test_probe_key_tracks_extracted_cap(pdk, tmp_path):
    # A Magic tech file change reaches the simulation only through the extracted cap.
    r = route(pdk)
    base = probe_key(tech_with(pdk, tmp_path), r, 3)
    other = make_fake_tech(pdk, tmp_path, cap_fn=lambda g: CapPerUm(510.0, 40.0, 0.0, 0.0))
    other.file_hashes = {"/a": "1"}
    assert probe_key(other, r, 3) != base


def test_probe_key_ignores_limit_search_bound_and_stop_time(pdk, tmp_path, monkeypatch):
    r = route(pdk)
    base = probe_key(tech_with(pdk, tmp_path), r, 3)
    assert probe_key(tech_with(pdk, tmp_path, default_max_tran_ns=1.5), r, 3) == base
    assert probe_key(tech_with(pdk, tmp_path, max_stages=7), r, 3) == base
    monkeypatch.setattr(deck, "initial_tstop", lambda *a, **k: 123e-9)
    assert probe_key(tech_with(pdk, tmp_path), r, 3) == base


def test_probe_key_accepts_a_precomputed_wire(pdk, fake_tech):
    r = route(pdk)
    wire = wire_model(*pdk.model_args, r, lambda g: CapPerUm(510.0, 40.0, 0.0, 0.0))
    assert probe_key(fake_tech, r, 3, wire) != probe_key(fake_tech, r, 3)


def test_probe_key_follows_the_included_netlist(pdk, fake_tech, tmp_path):
    # The deck text names the file but not its content, so the content hash of
    # every included netlist is part of the key.
    net = tmp_path / "cell.spice"
    net.write_text("* a\n")
    k1 = probe_key(fake_tech, route(pdk), 2, netlists={"sg13cmos5l_buf_4": net})
    net.write_text("* b\n")
    k2 = probe_key(fake_tech, route(pdk), 2, netlists={"sg13cmos5l_buf_4": net})
    assert k1 != k2
    assert k1 != probe_key(fake_tech, route(pdk), 2)


def test_run_settings_is_the_key_payload_without_route_and_n(pdk, fake_tech):
    s = run_settings(fake_tech)
    assert "route" not in s and "n_stages" not in s and "file_hashes" not in s
    assert s["config"] == str(pdk.cfg.path.resolve())
    assert len(s["files_sha256"]) == 64
    assert s["ngspice_id"] == "ngspice-test" and s["version"] == longhaul.__version__
    assert s["end_load"] == {"family": "buf", "drive": 4}
    assert s["tran_step_auto"] is True and s["tran_step_ps"] is None
    assert s["polarity"] == {"policy": "auto", "family": "inv", "drive": 2, "fanout": 3}
    assert "netlist_source" not in s and s["reduce"]["algorithm"] == "lump"
    json.dumps(s)
    other = make_fake_tech(pdk, fake_tech.cache_dir)
    other.file_hashes = {"/a": "2"}
    assert run_settings(other)["files_sha256"] != s["files_sha256"]


def test_concurrent_publish_leaves_one_complete_dir(tmp_path):
    def worker(i):
        s = tmp_path / f".staging-{i}"
        s.mkdir()
        (s / "result.json").write_text(json.dumps({"i": i}))
        return publish_atomic(s, tmp_path / "KEY")
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(worker, range(8)))
    assert results.count(True) == 1
    assert json.loads((tmp_path / "KEY/result.json").read_text())["i"] in range(8)
    assert not list(tmp_path.glob(".staging-*"))


def test_publish_requires_sibling(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "x").mkdir()
    s = tmp_path / "a" / "stage"
    s.mkdir()
    with pytest.raises(ValueError):
        publish_atomic(s, tmp_path / "x" / "KEY")


def test_append_jsonl_lines_intact(tmp_path):
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(
            lambda i: append_jsonl(tmp_path / "s.jsonl", {"i": i, "pad": "x" * 5000}),
            range(64)))
    lines = (tmp_path / "s.jsonl").read_text().splitlines()
    assert sorted(json.loads(l)["i"] for l in lines) == list(range(64))


def test_append_jsonl_creates_parents_and_one_line(tmp_path):
    p = tmp_path / "a" / "b" / "s.jsonl"
    append_jsonl(p, {"z": 1, "a": "x\ny"})
    assert p.read_text() == '{"a":"x\\ny","z":1}\n'
    assert len(p.read_text().splitlines()) == 1


def test_remove_stale_staging(tmp_path):
    import os
    import time

    probes = tmp_path / "probes"
    old, new, kept = probes / ".staging-a-1", probes / ".staging-b-2", probes / "KEY"
    for d in (old, new, kept):
        d.mkdir(parents=True)
        (d / "rise.log").write_text("x")
    two_hours_ago = time.time() - 7200
    for d in (old, kept):
        os.utime(d, (two_hours_ago, two_hours_ago))
    remove_stale_staging(probes)
    assert sorted(p.name for p in probes.iterdir()) == [".staging-b-2", "KEY"]
    remove_stale_staging(tmp_path / "missing")


@pytest.mark.parametrize("xdg", [None, "", "relative/cache"])
def test_default_cache_dir_falls_back_to_home(tmp_path, monkeypatch, xdg):
    monkeypatch.setenv("HOME", str(tmp_path))
    if xdg is None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_CACHE_HOME", xdg)
    assert default_cache_dir() == (tmp_path / ".cache/longhaul").resolve()


def test_default_cache_dir_uses_absolute_xdg_resolved(tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "x" / ".." / "y"))
    got = default_cache_dir()
    assert got == (tmp_path / "y/longhaul").resolve() and got.is_absolute()


# --- Task 4: one technology revision per logical run --------------------------


def test_technology_revision_is_stable_and_tracks_every_input(pdk, tmp_path):
    from longhaul.cache import technology_revision

    tech = tech_with(pdk, tmp_path)
    base = technology_revision(tech)
    assert base == technology_revision(tech) and len(base) == 64
    assert technology_revision(
        types.SimpleNamespace(**{**vars(tech), "file_hashes": {"/a": "2"}})) != base
    assert technology_revision(
        types.SimpleNamespace(**{**vars(tech), "magic_id": "magic-2"})) != base
    assert technology_revision(
        types.SimpleNamespace(**{**vars(tech), "ngspice_id": "ng-2"})) != base
    assert technology_revision(
        tech_with(pdk, tmp_path, tran_step_scale=0.5)) != base


def test_changed_inputs_names_a_transitive_include(pdk, tmp_path):
    from longhaul.cache import changed_inputs, input_file_hashes

    models = tmp_path / "models"
    models.mkdir()
    (models / "top.lib").write_text('.LIB mos_ss\n.include "inner.lib"\n.ENDL mos_ss\n')
    inner = models / "inner.lib"
    inner.write_text("* one\n")
    cfg = replace(pdk.cfg, models=(replace(pdk.cfg.models[0], path=models / "top.lib"),))
    tech = types.SimpleNamespace(cfg=cfg, file_hashes=input_file_hashes(cfg))
    assert changed_inputs(tech) == ()
    inner.write_text("* two\n")
    assert changed_inputs(tech) == (str(inner.resolve()),)
    # A file that appears inside the closure is a change as well.
    inner.write_text("* one\n")
    assert changed_inputs(tech) == ()
    (models / "top.lib").write_text(
        '.LIB mos_ss\n.include "inner.lib"\n.include "extra.lib"\n.ENDL mos_ss\n')
    (models / "extra.lib").write_text("* extra\n")
    assert changed_inputs(tech) == (str((models / "extra.lib").resolve()),
                                    str((models / "top.lib").resolve()))


def test_probe_key_and_run_settings_carry_the_technology_revision(pdk, fake_tech):
    r = route(pdk)
    base = probe_key(fake_tech, r, 3)
    other = types.SimpleNamespace(**{**vars(fake_tech), "revision": "rev-2"})
    assert probe_key(other, r, 3) != base
    assert run_settings(other)["technology_revision"] == "rev-2"
    # A stand-in that declares no revision is still usable.
    assert run_settings(fake_tech)["technology_revision"] is None


def test_a_missing_configured_file_names_its_config_key(pdk, tmp_path):
    from longhaul.cache import check_configured_files

    cfg = replace(pdk.cfg, osdi=(tmp_path / "no_such.osdi",))
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        check_configured_files(cfg)
    cfg = replace(pdk.cfg, magicrc=tmp_path / "no_such.magicrc")
    with pytest.raises(ConfigError, match=r"rc\.magicrc"):
        check_configured_files(cfg)


def test_prebuilt_sources_and_their_includes_are_input_files(pdk, tmp_path):
    prebuilt = tmp_path / "prebuilt"
    prebuilt.mkdir()
    src = prebuilt / "sg13cmos5l_buf_4.spice"
    src.write_text('.subckt sg13cmos5l_buf_4 X A VDD VSS\n.include inner.lib\n'
                   '.lib shared.lib tt\n.ends\n')
    inner = prebuilt / "inner.lib"
    inner.write_text("* one\n")
    shared = prebuilt / "shared.lib"
    shared.write_text("* one\n")
    cfg = replace(pdk.cfg, lpe_prebuilt=(prebuilt,))

    frozen = input_file_hashes(cfg)
    for path in (src, inner, shared):
        assert frozen[str(path.resolve())]

    inner.write_text("* two\n")
    assert input_file_hashes(cfg)[str(inner.resolve())] != frozen[str(inner.resolve())]
    shared.write_text("* two\n")
    assert input_file_hashes(cfg)[str(shared.resolve())] != frozen[str(shared.resolve())]
    src.write_text(src.read_text() + "* changed\n")
    assert input_file_hashes(cfg)[str(src.resolve())] != frozen[str(src.resolve())]


def test_prebuilt_symlink_follows_relative_includes_beside_the_link(pdk, tmp_path):
    prebuilt = tmp_path / "prebuilt"
    prebuilt.mkdir()
    source = tmp_path / "cell.spice"
    source.write_text(".include child.inc\n")
    link = prebuilt / "cell.spice"
    link.symlink_to(source)
    child = prebuilt / "child.inc"
    child.write_text("* included beside the link\n")
    cfg = replace(pdk.cfg, lpe_prebuilt=(prebuilt,))

    frozen = input_file_hashes(cfg)
    assert str(child) in frozen
    assert str(tmp_path / "child.inc") not in frozen
    child.write_text("* dependency changed\n")
    assert input_file_hashes(cfg)[str(child)] != frozen[str(child)]


def test_prebuilt_directory_order_moves_the_revision_and_fingerprint(pdk, tmp_path):
    from longhaul.cache import run_fingerprint, technology_revision

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "cell.spice").write_text("* one\n")
    (second / "cell.spice").write_text("* one\n")
    tech = make_fake_tech(pdk, tmp_path)

    def identity(cfg):
        tech.cfg = cfg
        tech.file_hashes = input_file_hashes(cfg)
        tech.revision = technology_revision(tech)
        return tech.revision, run_settings(tech), run_fingerprint(tech)

    before = identity(replace(pdk.cfg, lpe_prebuilt=(first, second)))
    after = identity(replace(pdk.cfg, lpe_prebuilt=(second, first)))
    assert before[0] != after[0]
    assert before[2] != after[2]
    # The files themselves are the same set; only their declared precedence moved.
    assert before[1]["files_sha256"] == after[1]["files_sha256"]


def test_extraction_assets_are_part_of_the_input_revision(pdk, tmp_path):
    from dataclasses import replace

    from longhaul.cache import input_file_hashes

    gds = tmp_path / "layout.gds"
    reducer = tmp_path / "reduce"
    magicrc = tmp_path / "magicrc"
    supporting_rules = tmp_path / "support.tcl"
    for asset in (gds, reducer, magicrc, supporting_rules):
        asset.write_bytes(b"original")
    cfg = replace(pdk.cfg, lpe_gds=gds, reduce_binary=reducer, magicrc=magicrc)
    frozen = input_file_hashes(cfg)
    for asset in (gds, reducer, supporting_rules):
        asset.write_bytes(b"replacement")
        assert input_file_hashes(cfg)[str(asset)] != frozen[str(asset)]


def test_run_settings_record_the_prebuilt_libraries(pdk, fake_tech):
    assert _config_settings(fake_tech)["lpe_prebuilt_libraries"] == []


def test_a_missing_prebuilt_library_names_its_config_key(tmp_path):
    cfg = load_config(config_with_libraries(tmp_path, [str(tmp_path / "absent.dspf")]))
    with pytest.raises(ConfigError, match=r"spice\.lpe\.prebuilt_libraries"):
        check_configured_files(cfg)


def test_input_file_hashes_cover_libraries_and_their_includes(tmp_path):
    lib = demo_cell_library(tmp_path, include=True)
    hashes = input_file_hashes(load_config(config_with_libraries(tmp_path, [str(lib)])))
    assert str(lib.resolve()) in hashes and str((tmp_path / "extra.inc").resolve()) in hashes


def test_the_simulator_reaches_the_probe_key_and_the_revision(pdk, fake_tech, tmp_path):
    from longhaul.cache import technology_revision
    from longhaul.spectre import SpectreTransientBackend

    def spectre_tech(identity):
        tech = make_fake_tech(pdk, tmp_path)
        tech.file_hashes = {"/a": "1"}
        tech.transient_backend = SpectreTransientBackend(identity)
        tech.cfg = replace(tech.cfg, osdi=())
        tech.ngspice_id = ""
        return tech

    r = route(pdk)
    sp1 = spectre_tech("v1")
    sp2 = spectre_tech("v2")
    assert probe_key(sp1, r, 3) != probe_key(fake_tech, r, 3)
    assert technology_revision(sp1) != technology_revision(fake_tech)  # ngspice
    assert probe_key(sp2, r, 3) != probe_key(sp1, r, 3)


def test_includes_are_stat_cached_and_invalidate_on_edit(tmp_path):
    from longhaul import cache as cache_module

    (tmp_path / "top.lib").write_text('.LIB tt\n.include "sub.lib"\n.ENDL tt\n')
    (tmp_path / "sub.lib").write_text("* v1\n")
    cache_module._file_includes.cache_clear()
    cache_module._file_digest.cache_clear()
    first = file_closure([tmp_path / "top.lib"])
    hits_before = cache_module._file_includes.cache_info().hits
    second = file_closure([tmp_path / "top.lib"])
    assert first == second
    # The unchanged files were answered from the stat cache, not re-read.
    assert cache_module._file_includes.cache_info().hits > hits_before
    assert cache_module._file_includes.cache_info().maxsize == 8192
    assert cache_module._file_digest.cache_info().maxsize == 8192
    # An edit changes the stamp, so the new include is seen at once.
    (tmp_path / "top.lib").write_text('.LIB tt\n.include "other.lib"\n.ENDL tt\n')
    (tmp_path / "other.lib").write_text("* x\n")
    names = {p.name for p in file_closure([tmp_path / "top.lib"])}
    assert names == {"top.lib", "other.lib"}


def test_includes_never_cache_an_unstatable_file(tmp_path, monkeypatch):
    from longhaul import cache as cache_module

    top = tmp_path / "top.lib"
    top.write_text('.LIB tt\n.include "sub.lib"\n.ENDL tt\n')
    (tmp_path / "sub.lib").write_text("* x\n")
    cache_module._file_includes.cache_clear()

    def no_stat(path):
        raise OSError("gone")

    # A failed stat must not poison the cache under a None stamp: the file
    # is read uncached this once, and a later missing file still raises.
    monkeypatch.setattr(cache_module, "_stamp", no_stat)
    assert [p.name for p in cache_module._includes(top)] == ["sub.lib"]
    monkeypatch.undo()
    top.unlink()
    with pytest.raises(OSError):
        cache_module._includes(top)

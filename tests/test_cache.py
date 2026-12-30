import copy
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
    deck_digest,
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

    from longhaul.cache import default_cache_dir

    root = Path(os.environ["LONGHAUL_ROOT"])
    assert root.is_relative_to(tmp_path_factory.getbasetemp())
    assert default_cache_dir().is_relative_to(tmp_path_factory.getbasetemp())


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


def test_closure_follows_includes_inside_subckts_and_quoted_names(tmp_path):
    (tmp_path / "a b.sp").write_text("* a\n")
    (tmp_path / "c.inc").write_text("* c\n")
    (tmp_path / "d.lib").write_text("* d\n")
    top = tmp_path / "top.sp"
    top.write_text(
        "Title\n"
        '.include "a b.sp"\n'
        ".subckt Foo x\n"
        ".inc 'c.inc'\n"
        ".lib d.lib tt\n"
        ".ends\n")
    assert {p.name for p in file_closure([top])} == {
        "top.sp", "a b.sp", "c.inc", "d.lib"}


def test_closure_reads_a_latin1_model_file(tmp_path):
    inner = tmp_path / "inner.inc"
    inner.write_text("* inner\n")
    top = tmp_path / "latin.spice"
    top.write_bytes(b"* corner at 125 \xb0C\n.include inner.inc\n")
    assert {p.name for p in file_closure([top])} == {"latin.spice", "inner.inc"}


def test_a_lib_section_header_is_not_a_file_reference(tmp_path):
    (tmp_path / "real.sp").write_text("* real\n")
    top = tmp_path / "top.lib"
    top.write_text(".lib tt\n.lib real.sp tt\n")
    assert {p.name for p in file_closure([top])} == {"top.lib", "real.sp"}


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


def test_digests_name_their_algorithm(pdk):
    from longhaul.liberty import find_libraries

    h = input_file_hashes(pdk.cfg)
    assert h
    for path, digest in h.items():
        assert digest == "missing" or digest.startswith(("blake3:", "sha256:")), (
            path, digest)
    for path, _vth in find_libraries(pdk.cfg):
        assert h[str(path.resolve())].startswith("blake3:")
    for path in pdk.cfg.lef_files:
        assert h[str(path.resolve())].startswith("blake3:")
    assert h[str(pdk.cfg.netlists[0].resolve())].startswith("blake3:")
    assert h[str(pdk.cfg.models[0].path.resolve())].startswith("blake3:")
    assert h[str(pdk.cfg.osdi[0].resolve())].startswith("sha256:")
    assert h[str(pdk.cfg.magic_tech.resolve())].startswith("sha256:")


def test_an_edited_include_changes_the_revision(pdk, tmp_path):
    from longhaul.cache import technology_revision

    models = tmp_path / "models"
    models.mkdir()
    (models / "top.lib").write_text('.LIB mos_ss\n.include "inner.lib"\n.ENDL mos_ss\n')
    inner = models / "inner.lib"
    inner.write_text("* one\n")
    cfg = replace(pdk.cfg, models=(replace(pdk.cfg.models[0], path=models / "top.lib"),))
    tech = make_fake_tech(pdk, tmp_path)
    tech.cfg = cfg
    tech.file_hashes = input_file_hashes(cfg)
    before = technology_revision(tech)
    inner.write_text("* two\n")
    tech.file_hashes = input_file_hashes(cfg)
    assert technology_revision(tech) != before


def test_run_settings_record_model_corners_and_vths(pdk, fake_tech):
    (entry,) = _config_settings(fake_tech)["models"]
    assert entry["corners"] == [] and entry["vths"] == []


def _with_deck_text(tech, edit):
    base = tech.transient_backend

    def build_deck(*args, **kwargs):
        built = base.build_deck(*args, **kwargs)
        return replace(built, text=edit(built.text))

    backend = types.SimpleNamespace(identity=base.identity, build_deck=build_deck)
    return types.SimpleNamespace(**{**vars(tech), "transient_backend": backend})


def test_a_comment_edit_keeps_the_key(pdk, fake_tech):
    r = route(pdk)
    base = probe_key(fake_tech, r, 2)

    def comment_edit(text):
        lines = text.splitlines()
        out = ["* reworded title", "* added comment", "", "  * indented comment"]
        out.extend(line for line in lines[1:]
                   if line.strip() and not line.lstrip().startswith("*"))
        out.append("")
        return "\n".join(out) + "\n"

    edited = _with_deck_text(fake_tech, comment_edit)
    assert probe_key(edited, r, 2) == base


def test_a_non_comment_edit_changes_the_key(pdk, fake_tech):
    r = route(pdk)
    base = probe_key(fake_tech, r, 2)

    def value_edit(text):
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("VDD vdd 0 "):
                lines[i] = line.rsplit(" ", 1)[0] + " 1.09"
                break
        return "\n".join(lines) + "\n"

    edited = _with_deck_text(fake_tech, value_edit)
    assert probe_key(edited, r, 2) != base


def test_deck_digest_keeps_dollar_substitutions():
    a = "* title\ntran\nmeas tran q_route integ i(vsense) from=100p to=$&t_settle\n"
    b = "* title\ntran\nmeas tran q_route integ i(vsense) from=100p to=$&t_other\n"
    assert deck_digest(a) != deck_digest(b)


def test_uncommented_decks_are_unchanged(pdk, fake_tech):
    from longhaul.model import end_spec
    from longhaul.sides import SideRoutes
    from longhaul.spectre import build_spectre_deck

    root = Path(__file__).parents[1]

    def portable(text):
        return text.replace(str(root), "<ROOT>").replace(str(Path.home()), "<HOME>")

    def uncommented(text):
        return "\n".join(line for line in text.splitlines()
                         if line.strip() and not line.lstrip().startswith("*"))

    r = route(pdk)
    wire = fake_tech.wire(r)
    end = end_spec(pdk.cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive), end.cell]
    netlists = {c.name: pdk.cfg.netlists[0] for c in cells if c is not None}
    lumped = deck.build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 2, "rise",
                             end=end, netlists=netlists, drive_ohms=1000.0)
    sides = SideRoutes(20.0, mode="opposite", stagger=0.25)
    active_route = replace(r, sides=sides)
    active_wire = fake_tech.wire(active_route)
    active_end = end_spec(pdk.cfg, pdk.catalog, active_route)
    active_cells = [pdk.catalog.get(active_route.vth, active_route.family,
                                    active_route.drive), active_end.cell]
    active_netlists = {c.name: pdk.cfg.netlists[0]
                       for c in active_cells if c is not None}
    active = deck.build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, active_route,
                             active_wire, 2, "cycle", end=active_end,
                             netlists=active_netlists, max_tran_ns=0.5, drive_ohms=1000.0)
    spectre = build_spectre_deck(replace(pdk.cfg, osdi=()), pdk.pvt, pdk.th,
                                 pdk.catalog, r, wire, 2, "rise", end=end,
                                 netlists=netlists, max_tran_ns=0.5, drive_ohms=1000.0)
    expected = {
        "cycle": (514, "fa7d6f7156ed34955b20e6295fff8bcb23b5d4c8566d8c38180a6d37a2df2899"),
        "active": (516, "d208722842fde6a183492f8f847c3a83e73f480bc1cac6ac0f349cf603a199ac"),
        "spectre": (469, "2bf21c3ebd482bd8cd71ee1ad36c5f505b748f9c0556fa75a20171dec794f254"),
    }
    for name, built in (("cycle", lumped), ("active", active), ("spectre", spectre)):
        text = uncommented(portable(built.text))
        lines = text.splitlines()
        count, digest = expected[name]
        assert len(lines) == count
        assert hashlib.sha256(text.encode()).hexdigest() == digest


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
    # The global file snapshot and tool id are not part of the key; the
    # simulator identity is, and the tran step reaches the deck text.
    other = types.SimpleNamespace(**{**vars(fake_tech), "file_hashes": {"/a": "2"}})
    assert probe_key(other, r, 3) == probe_key(fake_tech, r, 3)
    other = types.SimpleNamespace(**{**vars(fake_tech), "ngspice_id": "ng2"})
    assert probe_key(other, r, 3) == probe_key(fake_tech, r, 3)
    other = tech_with(pdk, fake_tech.cache_dir, tran_step_ps=5.0, tran_step_auto=False)
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)


def test_probe_key_ignores_geometry_the_decks_do_not_read(pdk, fake_tech):
    r = route(pdk)
    stack = replace(pdk.stack, routing=tuple(
        replace(layer, pitch_x_um=0.96) if layer.name == r.layer else layer
        for layer in pdk.stack.routing))
    other = types.SimpleNamespace(**{**vars(fake_tech), "stack": stack})
    assert probe_key(other, r, 3) == probe_key(fake_tech, r, 3)  # ty: ignore[invalid-argument-type]


def _sides_route(pdk, sides):
    return route(pdk, sides=sides)


def test_keys_follow_every_side_setting(pdk, fake_tech):
    from longhaul.sides import SideRoutes

    base = _sides_route(pdk, SideRoutes(period_ns=5.0))
    before = probe_key(fake_tech, base, 3)
    variants = [
        SideRoutes(period_ns=6.0),
        SideRoutes(period_ns=5.0, mode="same"),
        SideRoutes(period_ns=5.0, mode="static0"),
        SideRoutes(period_ns=5.0, mode="opposite", phase_deg=45.0),
        SideRoutes(period_ns=5.0, mode="opposite", stagger=0.25),
        SideRoutes(period_ns=5.0, timing="aligned"),
    ]
    for sides in variants:
        assert probe_key(fake_tech, _sides_route(pdk, sides), 3) != before, sides
    shielded = route(pdk, shielded=True)
    assert probe_key(fake_tech, shielded, 3) != before
    # The shielded route's propagation period still reaches the cycle windows.
    assert probe_key(fake_tech, replace(shielded, sides=SideRoutes(period_ns=6.0)), 3) \
        != probe_key(fake_tech, shielded, 3)


def test_ignored_fields_do_not_split_keys(pdk, fake_tech):
    from longhaul.sides import SideRoutes

    # A shielded bus ignores all neighbor-switching fields; only period matters.
    shield_phase = route(pdk, shielded=True,
                         sides=SideRoutes(period_ns=5.0, mode="same",
                                          phase_deg=90.0, stagger=0.3))
    shield_plain = route(pdk, shielded=True, sides=SideRoutes(period_ns=5.0))
    assert probe_key(fake_tech, shield_phase, 3) == probe_key(fake_tech, shield_plain, 3)
    static_phase = _sides_route(pdk, SideRoutes(
        period_ns=5.0, mode="static0", phase_deg=90.0))
    static_plain = _sides_route(pdk, SideRoutes(period_ns=5.0, mode="static0"))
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


def test_probe_key_ignores_limit_search_bound_and_stop_time(pdk, tmp_path):
    r = route(pdk)
    base = probe_key(tech_with(pdk, tmp_path), r, 3)
    assert probe_key(tech_with(pdk, tmp_path, default_max_tran_ns=1.5), r, 3) == base
    assert probe_key(tech_with(pdk, tmp_path, max_stages=7), r, 3) == base
    # The cycle deck's stop time is fixed by the period, so no stop-time
    # input exists for the key to split on.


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


def test_probe_key_does_not_embed_the_runs_alias_location(pdk, fake_tech, tmp_path):
    # The netlist name needs aliasing ($ is unsafe in a quoted include), so
    # each run's deck names that run's own assets tree. Two runs sharing one
    # cache must still compute the same probe key for the same input.
    from longhaul.run_dir import RunPaths

    net = tmp_path / "cell$x.spice"
    net.write_text("* a\n")
    netlists = {"sg13cmos5l_buf_4": net}
    fake_tech.run = RunPaths(root=tmp_path / "umbrella-a", run_id="run-a")
    key_a = probe_key(fake_tech, route(pdk), 2, netlists=netlists, drive_ohms=1000.0)
    fake_tech.run = RunPaths(root=tmp_path / "umbrella-b", run_id="run-b")
    key_b = probe_key(fake_tech, route(pdk), 2, netlists=netlists, drive_ohms=1000.0)
    assert key_a == key_b


def test_probe_key_and_fingerprint_track_vdd_boost(pdk, fake_tech, tmp_path):
    from longhaul.cache import run_fingerprint
    from longhaul.config import Range

    r = route(pdk)
    base = probe_key(fake_tech, r, 3)
    assert probe_key(fake_tech, replace(r, vdd_boost_pct=6.0), 3) != base
    assert probe_key(fake_tech, replace(r, vdd_boost_pct=-5.0), 3) != base
    # The config slider range is a run identity (like supply_pin_ohms): it
    # moves the fingerprint, recorded beside the probe identity.
    before = run_fingerprint(fake_tech)
    fake_tech.cfg = replace(fake_tech.cfg,
                            vdd_boost_pct=Range(5.0, -10.0, 20.0, 1.0))
    assert run_fingerprint(fake_tech) != before


def test_run_fingerprint_tracks_the_stimulus_ramp_and_limit_range(pdk, fake_tech):
    from longhaul.cache import run_fingerprint

    base = run_fingerprint(fake_tech)
    fake_tech.cfg = replace(fake_tech.cfg, stimulus_ramp_ns=0.05)
    changed_stimulus = run_fingerprint(fake_tech)
    assert changed_stimulus != base
    fake_tech.cfg = replace(fake_tech.cfg, stimulus_ramp_ns=pdk.cfg.stimulus_ramp_ns,
                            max_tran_range_ns=(0.02, 1.5))
    assert run_fingerprint(fake_tech) != base


def test_run_settings_is_the_key_payload_without_route_and_n(pdk, fake_tech):
    s = run_settings(fake_tech)
    assert "route" not in s and "n_stages" not in s and "file_hashes" not in s
    assert s["config"] == str(pdk.cfg.path.resolve())
    assert len(s["files_sha256"]) == 64
    assert s["ngspice_id"] == "ngspice-test" and s["version"] == longhaul.__version__
    assert s["end_load"] == {"family": "buf", "drive": 4}
    assert s["tran_step_auto"] is True and s["tran_step_ps"] is None
    assert s["polarity"] == {"policy": "auto", "family": "inv", "drive": 2, "fanout": 3}
    assert "netlist_source" not in s and s["reduce"]["algorithm"] == "ideal-cell"
    json.dumps(s)
    other = make_fake_tech(pdk, fake_tech.cache_dir)
    other.file_hashes = {"/a": "2"}
    assert run_settings(other)["files_sha256"] != s["files_sha256"]


def test_run_settings_record_effective_device_merge_options(fake_tech):
    before = run_settings(fake_tech)["reduce"]
    assert before["merge_devices"] is True and before["merge_key_params"] == []
    fake_tech.cfg = dataclasses.replace(
        fake_tech.cfg, reduce_merge_devices=False, reduce_merge_key_params=("w",),
        reduce_merge_bucket=3, reduce_merge_sort_param="sa")
    after = run_settings(fake_tech)["reduce"]
    assert (after["merge_devices"], after["merge_key_params"],
            after["merge_bucket"], after["merge_sort_param"]) == (False, ["w"], 3, "sa")


def test_run_settings_record_rc_backend_and_options(pdk, fake_tech):
    import datetime

    from longhaul.cache import technology_revision

    changed = copy.copy(fake_tech)
    changed.cfg = replace(
        fake_tech.cfg, rc_backend="helpers:site_wire_backend",
        rc_options={"data": "site.csv", "limits": {"max": 2},
                    "when": datetime.date(2026, 1, 1)})
    s = run_settings(changed)
    assert s["rc_backend"] == "helpers:site_wire_backend"
    assert s["wire_rc_backend_identity"] == fake_tech.wire_rc_backend.identity
    assert s["rc_options"] == {"data": "site.csv", "limits": {"max": 2},
                                "when": "2026-01-01"}
    json.dumps(s)
    assert technology_revision(changed) != technology_revision(fake_tech)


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


def test_default_cache_dir_ignores_xdg_and_home(tmp_path, monkeypatch):
    from longhaul.run_dir import current_run_paths, reset_run_paths

    umbrella = tmp_path / "umbrella"
    monkeypatch.setenv("LONGHAUL_ROOT", str(umbrella))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    reset_run_paths()
    try:
        got = default_cache_dir()
        paths = current_run_paths()
    finally:
        reset_run_paths()
    assert paths.root == umbrella.resolve()
    assert got == paths.cache_dir.resolve()
    assert got.parent.parent.parent == umbrella.resolve()
    assert not got.is_relative_to((tmp_path / "xdg").resolve())
    assert not got.is_relative_to((tmp_path / "home").resolve())


def test_default_cache_dir_is_the_current_runs_cache(tmp_path, monkeypatch):
    from longhaul.run_dir import create_run_paths, reset_run_paths

    umbrella = tmp_path / "umbrella"
    monkeypatch.setenv("LONGHAUL_ROOT", str(umbrella))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    reset_run_paths()
    try:
        paths = create_run_paths(umbrella)
        got = default_cache_dir()
    finally:
        reset_run_paths()
    assert got == paths.cache_dir.resolve()
    assert got == (umbrella / "runs" / paths.run_id / "cache").resolve()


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


def test_run_settings_carry_the_technology_revision_and_the_probe_key_does_not(
        pdk, fake_tech):
    r = route(pdk)
    base = probe_key(fake_tech, r, 3)
    other = types.SimpleNamespace(**{**vars(fake_tech), "revision": "rev-2"})
    assert probe_key(other, r, 3) == base
    assert run_settings(other)["technology_revision"] == "rev-2"
    # A stand-in that declares no revision is still usable.
    assert run_settings(fake_tech)["technology_revision"] is None


def test_backend_input_files_are_checked_and_hashed(pdk, tmp_path):
    from helpers import SiteWireRCBackend

    from longhaul.cache import configured_file_keys

    data = tmp_path / "site.csv"
    data.write_text("1.0\n")

    class Backend(SiteWireRCBackend):
        def input_files(self):
            return [(pdk.cfg.magicrc, "rc.magicrc"), (data, "rc.options.data"),
                    (data, "dup.key")]

    backend = Backend()
    keys = configured_file_keys(pdk.cfg, wire_rc_backend=backend)
    assert [key for path, key in keys if path == pdk.cfg.magicrc] == ["rc.magicrc"]
    assert [key for path, key in keys if Path(path) == data] == ["rc.options.data"]
    hashes = input_file_hashes(pdk.cfg, wire_rc_backend=backend)
    assert hashes[str(data.resolve())].startswith("sha256:")
    data.write_text("22.0\n")
    assert input_file_hashes(pdk.cfg, wire_rc_backend=backend)[
        str(data.resolve())] != hashes[str(data.resolve())]
    data.unlink()
    with pytest.raises(ConfigError, match=r"rc\.options\.data"):
        check_configured_files(pdk.cfg, wire_rc_backend=backend)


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
    from longhaul import spice_read

    (tmp_path / "top.lib").write_text('.LIB tt\n.include "sub.lib"\n.ENDL tt\n')
    (tmp_path / "sub.lib").write_text("* v1\n")
    spice_read._parse_cached.cache_clear()
    cache_module._file_digest.cache_clear()
    first = file_closure([tmp_path / "top.lib"])
    hits_before = spice_read._parse_cached.cache_info().hits
    second = file_closure([tmp_path / "top.lib"])
    assert first == second
    # The unchanged files were answered from the stat cache, not re-read.
    assert spice_read._parse_cached.cache_info().hits > hits_before
    assert spice_read._parse_cached.cache_info().maxsize == 4096
    assert cache_module._file_digest.cache_info().maxsize == 8192
    # An edit changes the stamp, so the new include is seen at once.
    (tmp_path / "top.lib").write_text('.LIB tt\n.include "other.lib"\n.ENDL tt\n')
    (tmp_path / "other.lib").write_text("* x\n")
    names = {p.name for p in file_closure([tmp_path / "top.lib"])}
    assert names == {"top.lib", "other.lib"}


def test_includes_never_cache_an_unstatable_file(tmp_path, monkeypatch):
    from longhaul import cache as cache_module
    from longhaul import spice_read

    top = tmp_path / "top.lib"
    top.write_text('.LIB tt\n.include "sub.lib"\n.ENDL tt\n')
    (tmp_path / "sub.lib").write_text("* x\n")
    spice_read._parse_cached.cache_clear()

    def no_stat(path):
        raise OSError("gone")

    # A failed stat must not poison the cache under a None stamp: it raises
    # this once and is not cached; a later missing file is listed unread.
    monkeypatch.setattr(cache_module, "_stamp", no_stat)
    with pytest.raises(OSError):
        file_closure([top])
    monkeypatch.undo()
    top.unlink()
    assert file_closure([top]) == [top]


# --- probe key parts ----------------------------------------------------------


def _tech_copy(tech, **changes):
    copy = types.SimpleNamespace(**{**vars(tech), **changes})
    if "catalog" in changes or "cfg" in changes:
        def _cells_for(route, end):
            cells = [copy.catalog.get(route.vth, route.family, route.drive)]
            predriver_cell = copy.catalog.resolve_predriver(
                getattr(route, "predriver", "") or copy.cfg.predriver,
                route.vth,
                copy.cfg.end_load_family,
                copy.cfg.end_load_drive,
            )
            if predriver_cell.name not in {c.name for c in cells}:
                cells.append(predriver_cell)
            if end.cell is not None and end.cell.name not in {c.name for c in cells}:
                cells.append(end.cell)
            if getattr(route, "decap_count", 0) > 0 and getattr(copy.catalog, "decaps", None):
                decap = copy.catalog.resolve_decap(getattr(route, "decap_cell", ""))
                if decap is not None and decap.name not in {c.name for c in cells}:
                    cells.append(decap)
            return tuple(dict.fromkeys(cells))

        copy.cells_for = _cells_for
    return copy


def test_the_key_is_the_digest_of_its_parts(pdk, fake_tech):
    from longhaul.cache import PROBE_KEY_VERSION, _digest, probe_key_parts

    r = route(pdk)
    parts = probe_key_parts(fake_tech, r, 3)
    assert probe_key(fake_tech, r, 3) == _digest(parts)
    assert set(parts) == {"key_version", "longhaul", "simulator", "decks", "files", "post"}
    assert parts["key_version"] == PROBE_KEY_VERSION
    assert parts["longhaul"] == longhaul.__version__
    assert parts["simulator"] == fake_tech.transient_backend.identity
    assert set(parts["decks"]) == {"cycle"}
    assert set(parts["decks"]["cycle"]) == {
        "sha256", "derate", "names", "optional", "tran_step_ps", "measures", "waveform"}
    assert set(parts["post"]) >= {
        "route", "n_stages", "max_tran_ns", "pvt", "th", "wire", "end", "cells"}
    assert isinstance(parts["files"], dict)


def test_a_change_outside_the_simulation_keeps_the_key(pdk, fake_tech, tmp_path):
    import os

    from longhaul.cache import probe_key_parts
    from longhaul.catalog import Catalog

    r = route(pdk)
    base = probe_key(fake_tech, r, 3)

    # A Liberty cell the route does not use changes; the route cell does not.
    cells = dict(pdk.catalog.cells)
    unused = next(key for key in cells if key != (r.vth, r.family, r.drive))
    cells[unused] = replace(cells[unused], input_cap_f=cells[unused].input_cap_f * 1.5)
    other = _tech_copy(fake_tech, catalog=Catalog(cells, list(pdk.catalog.warnings)))
    assert probe_key(other, r, 3) == base

    # A file the decks do not reach changes.
    unused_model = tmp_path / "unreached.lib"
    unused_model.write_text("* one\n")
    assert probe_key(fake_tech, r, 3) == base
    unused_model.write_text("* one\n* two\n")
    assert probe_key(fake_tech, r, 3) == base

    # An included file's mtime moves without its content changing.
    net = tmp_path / "cell.spice"
    net.write_text("* same\n")
    from longhaul.model import end_spec

    end = end_spec(fake_tech.cfg, fake_tech.catalog, r)
    netlists = {cell.name: net for cell in fake_tech.cells_for(r, end)}
    parts = probe_key_parts(fake_tech, r, 3, netlists=netlists, drive_ohms=1000.0)
    included_key = next(p for p in parts["files"] if p.endswith("cell.spice"))
    assert included_key.startswith("$LONGHAUL_CACHE/")
    included = Path(included_key.replace(
        "$LONGHAUL_CACHE", str(Path(fake_tech.cache_dir).resolve()), 1))
    before = probe_key(fake_tech, r, 3, netlists=netlists, drive_ohms=1000.0)
    stamp = included.stat()
    os.utime(included, (stamp.st_atime + 100, stamp.st_mtime + 100))
    assert probe_key(fake_tech, r, 3, netlists=netlists, drive_ohms=1000.0) == before


def test_a_change_inside_the_simulation_changes_the_key(pdk, fake_tech, tmp_path):
    from helpers import FixedTransientBackend

    r = route(pdk)

    # An included netlist's content.
    net = tmp_path / "cell.spice"
    net.write_text("* a\n")
    from longhaul.model import end_spec

    end = end_spec(fake_tech.cfg, fake_tech.catalog, r)
    netlists = {cell.name: net for cell in fake_tech.cells_for(r, end)}
    k1 = probe_key(fake_tech, r, 3, netlists=netlists, drive_ohms=1000.0)
    net.write_text("* b\n")
    assert probe_key(fake_tech, r, 3, netlists=netlists, drive_ohms=1000.0) != k1

    # A file reached only through a `.lib` closure.
    top = tmp_path / "top.lib"
    inner = tmp_path / "inner.lib"
    top.write_text('.LIB tt\n.include "inner.lib"\n.ENDL tt\n')
    inner.write_text("* one\n")
    (model,) = fake_tech.cfg.models
    fake_tech.cfg = replace(fake_tech.cfg, models=(replace(model, path=top),))
    k1 = probe_key(fake_tech, r, 3)
    inner.write_text("* two\n")
    assert probe_key(fake_tech, r, 3) != k1

    # An OSDI binary's bytes.
    osdi = tmp_path / "fake.osdi"
    osdi.write_bytes(b"one")
    fake_tech.cfg = replace(fake_tech.cfg, osdi=(osdi,))
    k1 = probe_key(fake_tech, r, 3)
    osdi.write_bytes(b"two")
    assert probe_key(fake_tech, r, 3) != k1

    # The simulator identity string.
    fake_tech.cfg = replace(fake_tech.cfg, osdi=pdk.cfg.osdi)
    backend = FixedTransientBackend()
    backend.__dict__["identity_value"] = "ngspice:other"
    other = _tech_copy(fake_tech, transient_backend=backend)
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)


def test_a_post_processing_input_changes_the_key(pdk, fake_tech):
    from longhaul.catalog import Catalog
    from longhaul.model import end_spec
    from longhaul.variation import CellVariation, SigmaTable

    r = route(pdk)
    base = probe_key(fake_tech, r, 3)
    assert probe_key(fake_tech, r, 4) != base
    assert probe_key(fake_tech, replace(r, spacing_factor=2.0), 3) != base
    assert probe_key(fake_tech, r, 3, max_tran_ns=0.2) != base
    assert probe_key(
        _tech_copy(fake_tech, pvt=replace(fake_tech.pvt, voltage=1.2)), r, 3) != base
    assert probe_key(
        _tech_copy(fake_tech, th=replace(
            fake_tech.th, time_unit_s=fake_tech.th.time_unit_s * 2)), r, 3) != base
    end = end_spec(fake_tech.cfg, fake_tech.catalog, r)
    assert probe_key(fake_tech, r, 3, end=replace(end, fanout=2)) != base
    wire = fake_tech.wire(r)
    assert probe_key(
        fake_tech, r, 3, wire=replace(wire, r_ohm_per_um=wire.r_ohm_per_um * 2)) != base

    cells = dict(pdk.catalog.cells)
    key = (r.vth, r.family, r.drive)
    cells[key] = replace(cells[key], input_cap_f=cells[key].input_cap_f * 2)
    assert probe_key(_tech_copy(fake_tech, catalog=Catalog(cells, [])), r, 3) != base

    early = CellVariation(rise_early=SigmaTable((1e-10,), (1e-15,), (1e-11,)),
                          rise_late=None, fall_early=None, fall_late=None)
    cells[key] = replace(pdk.catalog.cells[key], variation=early)
    v1 = probe_key(_tech_copy(fake_tech, catalog=Catalog(cells, [])), r, 3)
    assert v1 != base
    later = CellVariation(rise_early=SigmaTable((1e-10,), (1e-15,), (2e-11,)),
                          rise_late=None, fall_early=None, fall_late=None)
    cells[key] = replace(pdk.catalog.cells[key], variation=later)
    assert probe_key(_tech_copy(fake_tech, catalog=Catalog(cells, [])), r, 3) != v1


def test_a_spectre_measure_threshold_changes_the_key_with_the_text_unchanged(pdk, fake_tech):
    from longhaul.cache import probe_key_parts
    from longhaul.spectre import SpectreTransientBackend

    r = route(pdk)
    backend = SpectreTransientBackend("spectre-test")
    tech = _tech_copy(fake_tech, cfg=replace(fake_tech.cfg, osdi=()),
                      transient_backend=backend)

    class _Edited:
        identity = backend.identity

        def build_deck(self, *args, **kwargs):
            deck = backend.build_deck(*args, **kwargs)
            measures = list(deck.measures)
            for i, measure in enumerate(measures):
                if measure.kind == "when" and measure.targ is not None:
                    measures[i] = replace(
                        measure, targ=replace(measure.targ, level=measure.targ.level + 0.01))
                    break
            else:
                raise AssertionError("no when measure in the spectre deck")
            return replace(deck, measures=tuple(measures))

    edited = _tech_copy(tech, transient_backend=_Edited())
    base_parts = probe_key_parts(tech, r, 3)
    edited_parts = probe_key_parts(edited, r, 3)
    assert edited_parts["decks"]["cycle"]["sha256"] == base_parts["decks"]["cycle"]["sha256"]
    assert edited_parts["decks"]["cycle"]["measures"] != base_parts["decks"]["cycle"]["measures"]
    assert probe_key(edited, r, 3) != probe_key(tech, r, 3)


def test_a_route_toggled_away_and_back_keeps_its_key(pdk, fake_tech):
    from longhaul.model import RcMemo

    r = route(pdk)
    one = replace(r, via_cuts=1)
    two = replace(r, via_cuts=2)
    first = probe_key(fake_tech, one, 3)
    other = probe_key(fake_tech, two, 3)
    assert other != first
    assert probe_key(fake_tech, one, 3) == first
    # A cold RC memo gives the same keys again.
    fake_tech.rc_memo = RcMemo()
    assert probe_key(fake_tech, one, 3) == first
    assert probe_key(fake_tech, two, 3) == other
    assert probe_key(fake_tech, one, 3) == first


def test_the_key_is_the_same_in_two_processes(tmp_path):
    import os
    import subprocess
    import sys

    root = Path(__file__).parents[1]
    script = f"""
import sys, tempfile
from pathlib import Path
root = Path({str(root)!r})
sys.path.insert(0, str(root / "tests"))
from conftest import Pdk
from helpers import fake_tech, route
from longhaul.cache import probe_key
from longhaul.catalog import build_catalog
from longhaul.config import load_config
from longhaul.liberty import load_libraries
from longhaul.magic_rules import read_magic_rules
from longhaul.techlef import read_tech_lef
cfg = load_config(root / "src/longhaul/demo/demo.toml")
libs, pvt, th = load_libraries(cfg)
pdk = Pdk(cfg, pvt, th, build_catalog(cfg, libs), read_tech_lef(cfg.lef_files[0]),
          read_magic_rules(cfg.magic_tech, cfg.magic_style))
tech = fake_tech(pdk, Path(tempfile.mkdtemp()))
print(probe_key(tech, route(pdk), 3))
"""
    keys = []
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        done = subprocess.run([sys.executable, "-c", script], capture_output=True,
                              text=True, cwd=root, env=env, check=True)
        keys.append(done.stdout.strip())
    assert keys[0] == keys[1] and len(keys[0]) == 64


def test_a_cell_digest_is_independent_of_set_order_and_refuses_opaque_values():
    from longhaul.cache import _jsonable

    assert _jsonable(frozenset({"b", "a", "c"})) == ["a", "b", "c"]
    with pytest.raises(TypeError, match="cannot key a cell field"):
        _jsonable(object.__new__(type("Opaque", (), {"__slots__": ()})))


# --- Issue #54: load-time metadata and the IR window reach the revision -------


@pytest.mark.parametrize("field,value", [
    ("liberty_skip_kinds", ("ccsn", "ocv_sigma")),
    ("cell_regex", r"^sg13cmos5l_inv_.*$"),
    ("rail_pins", {"VNW": "power"}),
    ("lef_ignore_layers", ("TopMetal1",)),
    ("ir_window_start_pct", 25.0),
    ("ir_window_end_pct", 90.0),
])
def test_a_load_time_field_moves_revision_settings_and_fingerprint(
        pdk, tmp_path, field, value):
    from longhaul.cache import run_fingerprint, technology_revision

    tech = make_fake_tech(pdk, tmp_path)

    def identity(cfg):
        tech.cfg = cfg
        tech.revision = technology_revision(tech)
        return tech.revision, run_settings(tech), run_fingerprint(tech)

    before = identity(pdk.cfg)
    after = identity(replace(pdk.cfg, **{field: value}))
    assert before[0] != after[0]
    assert before[1] != after[1]
    assert before[2] != after[2]


@pytest.mark.usefixtures("fake_tool_identities")
def test_skipping_ocv_sigma_on_a_live_tech_reloads_the_catalog(tmp_path):
    from longhaul.cache import _cell_digest
    from longhaul.tech import load_tech

    config = Path(longhaul.__file__).parent / "demo" / "demo-variation.toml"
    tech = load_tech(config, cache_dir=tmp_path / "cache")
    assert any(cell.variation is not None for cell in tech.catalog.cells.values())
    name = next(iter(tech.catalog.cells))
    stale = _cell_digest(tech.catalog.cells[name], tech.revision)
    before = tech.revision

    skip = tuple(sorted({*tech.cfg.liberty_skip_kinds, "ocv_sigma"}))
    tech.cfg = replace(tech.cfg, liberty_skip_kinds=skip, variation_sigma=0.0)
    assert tech.begin_run() != before
    assert all(cell.variation is None for cell in tech.catalog.cells.values())
    assert _cell_digest(tech.catalog.cells[name], tech.revision) != stale


def test_deck_fingerprint_filters_lib_sections_tracks_pre_osdi_and_aliases_cache(tmp_path):
    """_deck_digest_and_files uses spice_tools.fingerprint_manifest:
    unselected .lib sections are excluded, pre_osdi inside .control is tracked
    with BLAKE3, and cache_dir prefixes rewrite to $LONGHAUL_CACHE."""
    from longhaul.cache import _deck_digest_and_files

    used = tmp_path / "used_ss.inc"
    used.write_text("* ss\n")
    unused = tmp_path / "unused_ff.inc"
    unused.write_text("* ff\n")
    lib = tmp_path / "models.lib"
    lib.write_text(
        ".lib ss\n"
        ".include used_ss.inc\n"
        ".endl ss\n"
        ".lib ff\n"
        ".include unused_ff.inc\n"
        ".endl ff\n"
    )
    osdi = tmp_path / "dev.osdi"
    osdi.write_bytes(b"osdi-v1")
    cache_a = tmp_path / "cache-a"
    cache_b = tmp_path / "cache-b"
    for cache_dir in (cache_a, cache_b):
        cache_dir.mkdir()
        (cache_dir / "cell.spice").write_text(".subckt inv a y\n.ends\n")

    def make_deck(cache_dir: Path):
        text = (
            "* title\n"
            ".control\n"
            f"pre_osdi {osdi}\n"
            ".endc\n"
            f".lib {lib} ss\n"
            f".include {cache_dir / 'cell.spice'}\n"
            ".end\n"
        )
        return types.SimpleNamespace(
            text=text,
            includes=(cache_dir / "cell.spice",),
            models=(types.SimpleNamespace(path=lib, section="ss"),),
        )

    tech_a = types.SimpleNamespace(cache_dir=cache_a, cfg=types.SimpleNamespace(simulator="ngspice"))
    tech_b = types.SimpleNamespace(cache_dir=cache_b, cfg=types.SimpleNamespace(simulator="ngspice"))

    digest_a, files_a = _deck_digest_and_files(tech_a, make_deck(cache_a))
    digest_b, files_b = _deck_digest_and_files(tech_b, make_deck(cache_b))
    assert digest_a == digest_b
    assert files_a == files_b
    assert "$LONGHAUL_CACHE/cell.spice" in files_a
    assert str(used.resolve()) in files_a
    assert str(unused.resolve()) not in files_a
    assert files_a[str(osdi.resolve())].startswith("blake3:")

    # Editing an unused section's include must not change the deck inputs.
    unused.write_text("* ff changed\n")
    assert _deck_digest_and_files(tech_a, make_deck(cache_a)) == (digest_a, files_a)

    # Editing pre_osdi or the selected section's include must change them.
    osdi.write_bytes(b"osdi-v2")
    _, files_after_osdi = _deck_digest_and_files(tech_a, make_deck(cache_a))
    assert files_after_osdi[str(osdi.resolve())] != files_a[str(osdi.resolve())]


def test_deck_fingerprint_preserves_symlink_parent_for_relative_includes(tmp_path):
    """A relative include inside a symlinked .lib resolves beside the symlink."""
    from longhaul.cache import _deck_digest_and_files

    target_dir = tmp_path / "target"
    link_dir = tmp_path / "link"
    target_dir.mkdir()
    link_dir.mkdir()
    real_lib = target_dir / "models.lib"
    real_lib.write_text(".lib tt\n.include sibling.inc\n.endl tt\n")
    link_lib = link_dir / "models.lib"
    link_lib.symlink_to(real_lib)
    sibling = link_dir / "sibling.inc"
    sibling.write_text("* beside symlink\n")

    deck = types.SimpleNamespace(
        text=f"* title\n.lib {link_lib} tt\n.end\n",
        includes=(),
        models=(types.SimpleNamespace(path=link_lib, section="tt"),),
    )
    tech = types.SimpleNamespace(cache_dir=None, cfg=types.SimpleNamespace(simulator="ngspice"))
    _, files = _deck_digest_and_files(tech, deck)
    assert str(sibling.resolve()) in files
    assert str(real_lib.resolve()) in files

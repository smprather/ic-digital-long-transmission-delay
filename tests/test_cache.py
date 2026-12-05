import dataclasses
import hashlib
import json
import types
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from helpers import route
from longhaul.cache import (
    append_jsonl,
    file_closure,
    input_file_hashes,
    probe_key,
    publish_atomic,
)
from longhaul.errors import ConfigError

MODELS = Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.tech/ngspice/models").expanduser()


def hashes_of(paths):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


@pytest.fixture
def fake_tech(pdk):
    return types.SimpleNamespace(
        cfg=pdk.cfg, pvt=pdk.pvt, file_hashes={"/a": "1"}, ngspice_id="ng1", magic_id="mg1")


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


def test_probe_key_ignores_limit_and_tracks_inputs(pdk, fake_tech):
    r = route(pdk)
    assert probe_key(fake_tech, r, 3) == probe_key(fake_tech, r, 3)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, r, 4)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, replace(r, spacing_factor=2.0), 3)
    assert "max_tran" not in json.dumps(dataclasses.asdict(r))
    other = types.SimpleNamespace(**{**vars(fake_tech), "file_hashes": {"/a": "2"}})
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)
    other = types.SimpleNamespace(**{**vars(fake_tech), "ngspice_id": "ng2"})
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)
    cfg = replace(pdk.cfg, tran_step_ps=pdk.cfg.tran_step_ps * 2)
    other = types.SimpleNamespace(**{**vars(fake_tech), "cfg": cfg})
    assert probe_key(other, r, 3) != probe_key(fake_tech, r, 3)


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

import os
from pathlib import Path

import pytest

from longhaul.errors import ConfigError
from longhaul.techlef import read_tech_lef

TECH_LEF = (Path(__file__).parents[1] / "src/longhaul/demo/ihp-sg13cmos5l/lef" /
            "sg13cmos5l_tech.lef")
STACK = read_tech_lef(TECH_LEF)


def test_order_and_cuts():
    assert STACK.names() == ("Metal1", "Metal2", "Metal3", "Metal4", "TopMetal1")
    assert STACK.cuts == ("Via1", "Via2", "Via3", "TopVia1")
    assert STACK.top() == "TopMetal1"
    assert STACK.vias_between("Metal1", "Metal4") == ("Via1", "Via2", "Via3")
    assert STACK.vias_between("Metal4", "Metal1") == ("Via1", "Via2", "Via3")
    assert STACK.vias_between("Metal1", "TopMetal1") == ("Via1", "Via2", "Via3", "TopVia1")
    assert STACK.vias_between("Metal1", "Metal1") == ()


@pytest.mark.parametrize(
    "layer,w,s",
    [
        ("Metal4", 0.20, 0.21),
        ("Metal4", 0.39, 0.24),
        ("Metal4", 10.0, 0.60),
        ("Metal1", 0.16, 0.18),
        ("Metal1", 0.30, 0.22),
        ("TopMetal1", 1.64, 1.64),
    ],
)
def test_min_spacing_long_run(layer, w, s):
    assert STACK.layer(layer).min_spacing(w) == pytest.approx(s)


def test_widths_and_min_cuts():
    assert STACK.layer("Metal4").min_width_um == pytest.approx(0.20)
    assert STACK.layer("TopMetal1").min_width_um == pytest.approx(1.64)
    assert STACK.layer("Metal4").min_cuts(1.39) == 1
    assert STACK.layer("Metal4").min_cuts(1.40) == 1
    assert STACK.layer("Metal4").min_cuts(1.41) == 2
    assert STACK.layer("TopMetal1").min_cuts(5.0) == 1


def test_short_run_column():
    assert STACK.layer("Metal4").min_spacing(10.0, 0.5) == pytest.approx(0.21)
    assert STACK.layer("Metal4").min_spacing(10.0, 1.0) == pytest.approx(0.24)


def test_unknown_layer_raises_keyerror():
    with pytest.raises(KeyError, match="Metal9"):
        STACK.layer("Metal9")
    with pytest.raises(KeyError, match="Metal9"):
        STACK.index("Metal9")


def _write_lef(tmp_path, body):
    lef = tmp_path / "t.lef"
    lef.write_text(body)
    return lef


def test_no_spacing_raises_valueerror(tmp_path):
    lef = _write_lef(
        tmp_path,
        "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\nEND M1\n",
    )
    layer = read_tech_lef(lef).layer("M1")
    assert layer.min_width_um == pytest.approx(0.5)
    with pytest.raises(ValueError, match="M1"):
        layer.min_spacing(0.5)


def test_plain_spacing_and_cut_between_layers(tmp_path):
    lef = _write_lef(
        tmp_path,
        "LAYER Cont\n  TYPE CUT ;\nEND Cont\n"
        "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M1\n"
        "LAYER V1\n  TYPE CUT ;\nEND V1\n"
        "LAYER M2\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M2\n",
    )
    stack = read_tech_lef(lef)
    assert stack.cuts == ("V1",)
    assert stack.layer("M2").min_spacing(0.5) == pytest.approx(0.7)


def test_cut_resistance_comes_from_the_tech_lef():
    stack = read_tech_lef(TECH_LEF)
    assert {c: stack.cut_ohm(c) for c in stack.cuts} == {
        "Via1": 20.0, "Via2": 20.0, "Via3": 20.0, "TopVia1": 4.0}


def test_cut_size_uses_the_smallest_cutclass(tmp_path):
    lef = _write_lef(
        tmp_path,
        "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M1\n"
        "LAYER V1\n  TYPE CUT ;\n  WIDTH 0.2 ;\n"
        '  PROPERTY LEF58_CUTCLASS "CUTCLASS V1_b WIDTH 0.15 LENGTH 0.15 CUTS 1 ; '
        'CUTCLASS V1_a WIDTH 0.1 LENGTH 0.3 CUTS 1 ; '
        'CUTCLASS V1_sq WIDTH 0.12 ;" ;\n'
        "END V1\n"
        "LAYER M2\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M2\n",
    )
    stack = read_tech_lef(lef)
    # Areas: V1_b 0.0225, V1_a 0.03, V1_sq 0.0144 (no LENGTH: square).
    assert stack.cut_size("V1") == (pytest.approx(0.12), pytest.approx(0.12))
    assert stack.cut_size("Nope") is None


def test_cut_size_falls_back_to_the_square_width(tmp_path):
    lef = _write_lef(
        tmp_path,
        "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M1\n"
        "LAYER V1\n  TYPE CUT ;\n  WIDTH 0.2 ;\nEND V1\n"
        "LAYER M2\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M2\n",
    )
    assert read_tech_lef(lef).cut_size("V1") == (
        pytest.approx(0.2), pytest.approx(0.2))


def test_cut_sizes_from_the_demo_lef():
    assert STACK.cut_size("Via2") == (pytest.approx(0.19), pytest.approx(0.19))
    assert STACK.cut_size("TopVia1") == (pytest.approx(0.42), pytest.approx(0.42))
    assert STACK.cut_size("Via1") is None  # no CUTCLASS and no WIDTH in the LEF
    assert STACK.cut_size("Nope") is None


_AUX_LEF = (
    "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M1\n"
    "LAYER V1\n  TYPE CUT ;\n  WIDTH 0.2 ;\nEND V1\n"
    "LAYER M2\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M2\n"
    "LAYER AUX\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND AUX\n")


def test_ignore_layers_drops_an_auxiliary_routing_layer(tmp_path):
    lef = _write_lef(tmp_path, _AUX_LEF)
    with pytest.raises(ValueError, match=r"expected one cut layer between M2 and AUX"
                                         r".*if AUX is not a signal layer, "
                                         r"list it under \[lef\] ignore_layers"):
        read_tech_lef(lef)
    stack = read_tech_lef(lef, ignore_layers=("AUX",))
    assert stack.names() == ("M1", "M2")
    assert stack.cuts == ("V1",)


def test_an_unknown_ignore_layer_is_refused(tmp_path):
    lef = _write_lef(tmp_path, _AUX_LEF)
    with pytest.raises(ConfigError, match=r"ignore_layers.*Nope"):
        read_tech_lef(lef, ignore_layers=("Nope",))


def test_missing_cut_between_routing_layers_raises(tmp_path):
    lef = _write_lef(
        tmp_path,
        "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\nEND M1\n"
        "LAYER M2\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\nEND M2\n",
    )
    with pytest.raises(ValueError, match="M1.*M2"):
        read_tech_lef(lef)


@pytest.mark.usefixtures("fake_tool_identities")
def test_one_lef_parse_gives_the_same_stack(tmp_path, monkeypatch):
    from dataclasses import fields

    import lef_tools
    from conftest import DEMO_CONFIG

    from longhaul.config import load_config
    from longhaul.lef_read import parse_lef_files
    from longhaul.tech import load_tech
    from longhaul.techlef import layer_stack

    cfg = load_config(DEMO_CONFIG)
    from_all = layer_stack(lef_tools.parse_lef(list(cfg.lef_files)))
    from_first = read_tech_lef(cfg.lef_files[0])
    assert from_all.names() == from_first.names()
    assert from_all.cuts == from_first.cuts
    assert from_all.cut_ohms == from_first.cut_ohms
    assert len(from_all.routing) == len(from_first.routing)
    for mine, theirs in zip(from_all.routing, from_first.routing, strict=True):
        for f in fields(mine):
            if f.compare:
                assert getattr(mine, f.name) == getattr(theirs, f.name), f.name
    assert from_all == from_first

    calls = []
    real = lef_tools.parse_lef

    def counting(paths, *, macros=None):
        calls.append(list(paths))
        return real(paths, macros=macros)

    monkeypatch.setattr(lef_tools, "parse_lef", counting)
    parse_lef_files.cache_clear()
    load_tech(DEMO_CONFIG, cache_dir=tmp_path / "c")
    assert len(calls) == 1


def test_lef_files_parse_once_and_again_when_touched(tmp_path, monkeypatch):
    import lef_tools

    from longhaul.lef_read import lef_digests, parse_lef_files

    path = _write_lef(
        tmp_path,
        "LAYER M1\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.2 ;\nEND M1\n")
    parse_lef_files.cache_clear()
    calls = []
    real = lef_tools.parse_lef

    def counting(paths, *, macros=None):
        calls.append(list(paths))
        return real(paths, macros=macros)

    monkeypatch.setattr(lef_tools, "parse_lef", counting)
    first = parse_lef_files([path])
    second = parse_lef_files([path])
    assert first is second
    assert len(calls) == 1
    digests = lef_digests([path])
    assert set(digests) == {path.resolve()}
    assert digests[path.resolve()].startswith("blake3:")
    assert len(calls) == 1
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    parse_lef_files([path])
    assert len(calls) == 2
    parse_lef_files([path])
    assert len(calls) == 2

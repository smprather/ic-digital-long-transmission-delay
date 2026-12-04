from pathlib import Path

import pytest

from longhaul.techlef import RoutingLayer, read_tech_lef

TECH_LEF = Path(
    "~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef"
).expanduser()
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
    assert STACK.layer("Metal4").min_cuts(1.40) == 2
    assert STACK.layer("TopMetal1").min_cuts(5.0) == 1


def test_short_run_column():
    assert STACK.layer("Metal4").min_spacing(10.0, 0.5) == pytest.approx(0.21)
    assert STACK.layer("Metal4").min_spacing(10.0, 1.0) == pytest.approx(0.24)


def test_unknown_layer_raises_keyerror():
    with pytest.raises(KeyError, match="Metal9"):
        STACK.layer("Metal9")
    with pytest.raises(KeyError, match="Metal9"):
        STACK.index("Metal9")


def test_no_spacing_raises_valueerror():
    layer = RoutingLayer("MetalX", 0.1, None, None, ())
    with pytest.raises(ValueError, match="MetalX"):
        layer.min_spacing(0.1)


def test_keywords_inside_table_not_top_level(tmp_path):
    lef = tmp_path / "t.lef"
    lef.write_text(
        "LAYER Cont\n  TYPE CUT ;\nEND Cont\n"
        "LAYER M1\n  TYPE ROUTING ;\n  SPACINGTABLE\n  PARALLELRUNLENGTH 0 1\n"
        "  WIDTH 0 0.1 0.2 ;\n  WIDTH 0.3 ;\nEND M1\n"
        "LAYER V1\n  TYPE CUT ;\nEND V1\n"
        "LAYER M2\n  TYPE ROUTING ;\n  WIDTH 0.5 ;\n  SPACING 0.7 ;\nEND M2\n"
    )
    stack = read_tech_lef(lef)
    assert stack.cuts == ("V1",)
    m1 = stack.layer("M1")
    assert m1.spacing_um is None
    assert stack.layer("M2").min_spacing(0.5) == pytest.approx(0.7)

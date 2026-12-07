from pathlib import Path

import pytest

from longhaul.errors import ConfigError
from longhaul.magic_rules import read_magic_rules

TECH = (Path(__file__).parents[1] / "src/longhaul/demo/ihp-sg13cmos5l/magic" /
        "ihp-sg13cmos5l-extract.tech")
R = read_magic_rules(TECH, "ngspice")


@pytest.mark.parametrize("variant,layer,value", [("", "metal3", 88), ("hrhc", "metal3", 103),
    ("hrlc", "metal4", 103), ("lrhc", "metal3", 73), ("lrlc", "metal1", 85), ("hrhc", "metal5", 21)])
def test_sheet(variant, layer, value):
    assert R.sheet(variant, layer) == value


@pytest.mark.parametrize("variant,via,value", [("", "via1", 9000), ("hrhc", "via1", 20000),
    ("lrhc", "via3", 5000), ("hrhc", "via4", 4000), ("lrlc", "via4", 1000)])
def test_contact(variant, via, value):
    assert R.contact(variant, via) == value


def test_unknown_raises_naming_both():
    with pytest.raises(ConfigError, match="'nope'.*'metal9'"):
        R.sheet("nope", "metal9")
    with pytest.raises(ConfigError, match="'hrhc'.*'via9'"):
        R.contact("hrhc", "via9")


def test_unknown_style():
    with pytest.raises(ConfigError, match="nostyle"):
        read_magic_rules(TECH, "nostyle")


def test_later_wins_skip_nonnumeric_star_and_tabs(tmp_path):
    f = tmp_path / "x.tech"
    f.write_text(
        "extract\n style ngspice variants (),(lvs),(a)\n"
        "variants (),(a)\n resist (allm1)/metal1\t5 # c\n resist blocktypes None\n"
        " resist (x)/metal2 oops\n contact via1 7\n"
        "variants *\n resist (allm1)/metal1 6\n"
        " style other variants (z)\nvariants (z)\n resist (q)/metal1 99\nend\n")
    r = read_magic_rules(f, "ngspice")
    assert r.sheet("", "metal1") == 6 and r.sheet("lvs", "metal1") == 6
    assert r.contact("a", "via1") == 7
    with pytest.raises(ConfigError):
        r.sheet("a", "metal2")
    with pytest.raises(ConfigError):
        r.sheet("z", "metal1")

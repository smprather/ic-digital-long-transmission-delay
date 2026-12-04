import json

import pytest

from conftest import CONFIG
from longhaul.cli import main


@pytest.mark.slow
def test_check_lists_catalog(capsys):
    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert "PVT: SS 1.08 V 125.0 C" in out and "std buf 4 sg13cmos5l_buf_4" in out and "TopMetal1" in out


def test_unknown_set_key(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "bogus=1"]) == 2
    assert "length_um" in capsys.readouterr().err


def test_bad_set_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=abc"]) == 2
    assert "length_um" in capsys.readouterr().err
    assert main(["solve", "--config", str(CONFIG), "--set", "end_load=maybe"]) == 2


@pytest.mark.slow
def test_bad_route_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=-5"]) == 2
    assert capsys.readouterr().err.startswith("error:")


@pytest.mark.slow
def test_solve_json(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "met"

import liberty_tools
import pytest

from conftest import CONFIG
from helpers import config_with, config_with_source_regex, write_synthetic_lib
from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.liberty import Pvt, load_libraries


def test_synthetic_lib_parses(tmp_path):
    p = write_synthetic_lib(tmp_path, "x_slow_1p08V_125C")
    doc = liberty_tools.parse_file(p)
    assert doc.library_name == "x_slow_1p08V_125C"
    assert doc.nom_voltage == 1.08
    assert doc.get("slew_upper_threshold_pct_rise") == "80"


def test_reference_config_finds_one_ss_library():
    libs, pvt, th = load_libraries(load_config(CONFIG))
    assert [l.path.name for l in libs] == ["sg13cmos5l_stdcell_slow_1p08V_125C.lib"]
    assert pvt == Pvt("SS", 1.08, 125.0)
    assert (th.slew_lower_rise, th.slew_upper_rise, th.slew_derate) == (20.0, 80.0, 1.0)
    assert (th.input_rise, th.output_fall, th.time_unit_s) == (50.0, 50.0, 1e-9)


def test_mixed_voltage_rejected_naming_both(tmp_path):
    cfg = config_with_source_regex(tmp_path, r"_slow_.*\.lib$")
    with pytest.raises(ConfigError) as e:
        load_libraries(cfg)
    assert "slow_1p08V_125C" in str(e.value) and "slow_1p35V_125C" in str(e.value)


def test_no_match_rejected(tmp_path):
    cfg = config_with_source_regex(tmp_path, r"nothing_matches_this$")
    with pytest.raises(ConfigError):
        load_libraries(cfg)


def test_threshold_disagreement_rejected(tmp_path):
    write_synthetic_lib(tmp_path, "a_slow_1p08V_125C")
    write_synthetic_lib(
        tmp_path, "b_slow_1p08V_125C", slew_upper_threshold_pct_rise=90)
    cfg = config_with(
        tmp_path, search_paths=[tmp_path], source_regex=r"\.lib$")
    with pytest.raises(ConfigError, match="slew_upper_rise") as e:
        load_libraries(cfg)
    assert "a_slow" in str(e.value) and "b_slow" in str(e.value)


def test_name_vs_nom_mismatch_rejected(tmp_path):
    libdir = tmp_path / "libs"
    libdir.mkdir()
    write_synthetic_lib(libdir, "a_slow_1p08V_125C", nom_voltage=1.2)
    cfg = config_with(tmp_path, search_paths=[libdir], source_regex=r"\.lib$")
    with pytest.raises(ConfigError, match="nom_voltage") as e:
        load_libraries(cfg)
    assert "a_slow_1p08V_125C" in str(e.value)

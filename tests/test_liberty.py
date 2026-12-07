import liberty_tools
import pytest
from conftest import CONFIG
from helpers import config_with, config_with_source_regex, write_synthetic_lib

from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.liberty import LoadedLibrary, Pvt, library_units, load_libraries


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
    from helpers import config_with, write_synthetic_lib

    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "cell_slow_1p08V_125C")
    write_synthetic_lib(libs, "cell_slow_1p35V_125C", nom_voltage=1.35)
    cfg = config_with(tmp_path, search_paths=[libs], source_regex=r"_slow_.*\.lib$")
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


def _two_libs_config(tmp_path, **second):
    write_synthetic_lib(tmp_path, "a_slow_1p08V_125C")
    write_synthetic_lib(tmp_path, "b_slow_1p08V_125C", **second)
    return config_with(tmp_path, search_paths=[tmp_path], source_regex=r"\.lib$")


def test_time_unit_disagreement_rejected(tmp_path):
    cfg = _two_libs_config(tmp_path, time_unit="1ps")
    with pytest.raises(ConfigError, match="time_unit_s") as e:
        load_libraries(cfg)
    assert str(tmp_path / "a_slow_1p08V_125C.lib") in str(e.value)
    assert str(tmp_path / "b_slow_1p08V_125C.lib") in str(e.value)


def test_slew_derate_disagreement_rejected(tmp_path):
    cfg = _two_libs_config(tmp_path, slew_derate_from_library=0.5)
    with pytest.raises(ConfigError, match="slew_derate"):
        load_libraries(cfg)


def test_omitted_derate_defaults_to_one(tmp_path):
    write_synthetic_lib(tmp_path, "a_slow_1p08V_125C")
    write_synthetic_lib(tmp_path, "b_slow_1p08V_125C", slew_derate_from_library=1.0)
    cfg = config_with(tmp_path, search_paths=[tmp_path], source_regex=r"\.lib$")
    _, _, th = load_libraries(cfg)
    assert th.slew_derate == 1.0


def _units(path):
    return library_units(LoadedLibrary(path, "std", liberty_tools.parse_file(path)))


def test_library_units(tmp_path):
    ff = write_synthetic_lib(tmp_path, "a_slow_1p08V_125C", time_unit="1ps",
                             capacitive_load_unit="ff")
    assert _units(ff) == (1e-12, 1e-15)
    pf = write_synthetic_lib(tmp_path, "b_slow_1p08V_125C", capacitive_load_unit="pf")
    assert _units(pf) == (1e-9, 1e-12)


@pytest.mark.parametrize("unit", [None, "nf"])
def test_library_units_missing_or_unknown_cap_unit(tmp_path, unit):
    path = write_synthetic_lib(tmp_path, "a_slow_1p08V_125C", capacitive_load_unit=unit)
    with pytest.raises(ConfigError, match="capacitive_load_unit"):
        _units(path)

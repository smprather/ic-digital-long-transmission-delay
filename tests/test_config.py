import pytest

from conftest import CONFIG
from longhaul.config import Range, load_config
from longhaul.errors import ConfigError


def test_loads_reference_config():
    cfg = load_config(CONFIG)
    assert cfg.default_length_um == 5000.0
    assert cfg.max_pi_segment_um == 50.0
    assert cfg.via_cut_choices == (1, 2) and cfg.via_cuts_default == 1
    assert cfg.cap_multiplier == Range(1.1, 1.0, 2.0, 0.05)
    assert cfg.width_factor.step == 0.5 and cfg.spacing_factor.step == 0.5
    assert cfg.supply_pin_ohms.step == 10.0 and cfg.max_tran_step_ns == 0.05
    assert cfg.rc_corner == "hrhc" and cfg.magic_style == "ngspice"
    assert cfg.max_stages == 64 and cfg.tran_step_ps == 10.0
    assert cfg.default_family == "buf" and cfg.default_drive == 4
    assert cfg.tc1_ppm_per_k["Metal4"] == 3500
    assert cfg.magic_layers["TopMetal1"] == "metal5"
    assert cfg.models[0].section == "mos_{corner}"
    assert all(p.is_absolute() for p in cfg.netlists + cfg.osdi + cfg.lef_files)
    assert "~" not in str(cfg.magicrc)


def test_missing_key_names_it(tmp_path):
    text = CONFIG.read_text().replace("max_stages = 64\n", "")
    bad = tmp_path / "bad.toml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"solve\.max_stages"):
        load_config(bad)


def test_wrong_type_names_it(tmp_path):
    text = CONFIG.read_text().replace("max_stages = 64", 'max_stages = "many"')
    bad = tmp_path / "bad.toml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"solve\.max_stages"):
        load_config(bad)


def _edited(tmp_path, old, new):
    text = CONFIG.read_text()
    assert old in text
    bad = tmp_path / "bad.toml"
    bad.write_text(text.replace(old, new, 1))
    return bad


@pytest.mark.parametrize("old, new, key", [
    ("step = 0.5", "step = 0", r"wire\.width_factor\.step"),
    ("step = 0.5", "step = 0.4", r"wire\.width_factor"),
    ("step = 0.05", "step = -0.05", r"wire\.cap_multiplier\.step"),
    ("max = 10.0", "max = 1.0", r"wire\.width_factor"),
    ("default = 1.1", "default = 1.12", r"wire\.cap_multiplier"),
])
def test_bad_step_names_key(tmp_path, old, new, key):
    with pytest.raises(ConfigError, match=key):
        load_config(_edited(tmp_path, old, new))


def test_missing_max_tran_step_raises(tmp_path):
    bad = _edited(tmp_path, "max_tran_step_ns = 0.05\n", "")
    with pytest.raises(ConfigError, match=r"solve\.max_tran_step_ns"):
        load_config(bad)


@pytest.mark.parametrize("line,value,key", [
    ("max_stages = 64", "0", r"solve\.max_stages"),
    ("max_pi_segment_um = 50.0", "0.0", r"path\.max_pi_segment_um"),
    ("max_pi_segment_um = 50.0", "-5.0", r"path\.max_pi_segment_um"),
    ("max_pi_segment_um = 50.0", "nan", r"path\.max_pi_segment_um"),
    ("max_pi_segment_um = 50.0", "inf", r"path\.max_pi_segment_um"),
    ("tran_step_ps = 10.0", "0.0", r"solve\.tran_step_ps"),
    ("tran_step_ps = 10.0", "inf", r"solve\.tran_step_ps"),
])
def test_out_of_range_value_names_key(tmp_path, line, value, key):
    text = CONFIG.read_text()
    assert line in text
    bad = tmp_path / "bad.toml"
    bad.write_text(text.replace(line, f"{line.split(' = ')[0]} = {value}"))
    with pytest.raises(ConfigError, match=key):
        load_config(bad)

import re
import tomllib
from pathlib import Path

import pytest
from conftest import CONFIG, REFERENCE_CONFIG
from helpers import (
    _config_copy,
    _demo_text,
    config_with_key,
    config_with_libraries,
    config_with_tran_step,
    demo_cell_library,
)

import longhaul
from longhaul.config import LsfSettings, Range, load_config
from longhaul.errors import ConfigError


def test_loads_reference_config():
    cfg = load_config(REFERENCE_CONFIG)
    assert cfg.default_length_um == 5000.0
    assert cfg.mesh == "auto"
    assert cfg.mesh_rc_fraction.default == 0.01 and cfg.mesh_rc_fraction.layers == {}
    assert cfg.tran_step_divisor.default == 20.0 and cfg.tran_step_divisor.layers == {}
    assert cfg.length_step_um == 100.0
    assert cfg.via_cut_choices == (1, 2, 4) and cfg.via_cuts_default == 1
    assert cfg.below_scale == Range(1.0, 0.0, 2.0, 0.05)
    assert cfg.above_scale == Range(1.0, 0.0, 2.0, 0.05)
    assert cfg.width_factor.step == 0.5 and cfg.spacing_factor.step == 0.5
    assert cfg.supply_pin_ohms.step == 10.0 and cfg.max_tran_step_ns == 0.05
    assert cfg.stimulus_ramp_ns == 0.03
    assert cfg.max_tran_range_ns == (0.01, 2.0)
    assert cfg.rc_corner == "hrhc" and cfg.magic_style == "ngspice"
    assert cfg.max_stages == 64
    assert cfg.default_family == "buf" and cfg.default_drive == 4
    assert cfg.tc1_ppm_per_k["Metal4"] == 3500
    assert cfg.magic_layers["TopMetal1"] == "metal5"
    assert cfg.models[0].section == "mos_{corner}"
    assert all(p.is_absolute() for p in cfg.netlists + cfg.osdi + cfg.lef_files)
    assert "~" not in str(cfg.magicrc)


def _config_with_ignore_layers(tmp_path, value_line):
    return _config_copy(
        tmp_path, r"^(\[lef\].*?^files = \[.*?\]\n)", value_line + "\n",
        re.MULTILINE | re.DOTALL)


def test_lef_ignore_layers_parsed_and_defaulted(tmp_path):
    assert load_config(CONFIG).lef_ignore_layers == ()
    path = _config_with_ignore_layers(tmp_path, 'ignore_layers = ["AUX", "PAD"]')
    assert load_config(path).lef_ignore_layers == ("AUX", "PAD")


def test_lef_ignore_layers_must_be_strings(tmp_path):
    path = _config_with_ignore_layers(tmp_path, "ignore_layers = [1]")
    with pytest.raises(ConfigError, match="lef.ignore_layers"):
        load_config(path)


def _config_with_rc_options(tmp_path, table_text):
    copy = tmp_path / "config_copy.toml"
    copy.write_text(_demo_text() + table_text)
    return copy


def test_rc_options_default_empty_and_backend_still_magic(tmp_path):
    assert load_config(CONFIG).rc_options == {}
    path = _config_with_rc_options(tmp_path, "\n[rc.options]\ndata = \"data.txt\"\n")
    cfg = load_config(path)
    assert cfg.rc_backend == "magic"  # [rc] with only options still means Magic
    assert cfg.rc_options["data"] == "data.txt"


def test_rc_options_keep_their_toml_values(tmp_path):
    path = _config_with_rc_options(tmp_path, (
        "\n[rc.options]\n"
        'data = "data.txt"\n'
        "count = 3\n"
        "scale = 1.5\n"
        "enabled = true\n"
        'choices = ["a", "b"]\n'
        "\n[rc.options.limits]\n"
        "max_v = 2\n"))
    cfg = load_config(path)
    assert cfg.rc_options["data"] == "data.txt"
    assert cfg.rc_options["count"] == 3
    assert cfg.rc_options["scale"] == pytest.approx(1.5)
    assert cfg.rc_options["enabled"] is True
    assert cfg.rc_options["choices"] == ["a", "b"]
    assert cfg.rc_options["limits"] == {"max_v": 2}
    import operator
    from typing import Any

    options: Any = cfg.rc_options
    with pytest.raises(TypeError):
        operator.setitem(options, "new", 1)


def test_rc_options_must_be_a_table(tmp_path):
    path = _config_copy(tmp_path, r"^(\[rc\]\n)", "options = 3\n")
    with pytest.raises(ConfigError, match="rc.options"):
        load_config(path)


def test_config_dir_and_resolve_path():
    cfg = load_config(CONFIG)
    assert cfg.config_dir == cfg.path.parent
    assert cfg.resolve_path("data.txt") == cfg.config_dir / "data.txt"
    assert cfg.resolve_path(Path("sub/data.txt")) == cfg.config_dir / "sub/data.txt"
    assert cfg.resolve_path("/abs/data.txt") == Path("/abs/data.txt")
    assert cfg.resolve_path("~/data.txt") == Path.home() / "data.txt"


_VDD_BOOST_SECTION = r"\[supply\.vdd_boost_pct\]\n(?:[^\[]*\n)?"


def test_vdd_boost_pct_defaults_when_the_table_is_omitted(tmp_path):
    path = _config_copy(tmp_path, _VDD_BOOST_SECTION, "")
    assert load_config(path).vdd_boost_pct == Range(0.0, -10.0, 20.0, 1.0)


def test_vdd_boost_pct_reads_the_configured_range(tmp_path):
    path = _config_copy(tmp_path, _VDD_BOOST_SECTION, """[supply.vdd_boost_pct]
default = 6.0
min = -5.0
max = 15.0
step = 0.5
""")
    assert load_config(path).vdd_boost_pct == Range(6.0, -5.0, 15.0, 0.5)


@pytest.mark.parametrize("minimum", [-100.0, -150.0])
def test_vdd_boost_pct_min_must_stay_above_minus_100(tmp_path, minimum):
    # At -100% the applied supply would be 0 V (and negative below it).
    path = _config_copy(tmp_path, _VDD_BOOST_SECTION, f"""[supply.vdd_boost_pct]
default = 0.0
min = {minimum}
max = 20.0
step = 1.0
""")
    with pytest.raises(ConfigError, match=r"supply\.vdd_boost_pct.*above -100"):
        load_config(path)


def test_shield_tap_defaults_to_50_um(tmp_path):
    path = _config_copy(tmp_path, r"\[side_routes\]\n(?:#[^\n]*\n)?shield_tap_um = 50\.0\n", "")
    assert load_config(path).shield_tap_um == 50.0


def test_shield_tap_reads_the_configured_value(tmp_path):
    from helpers import config_with_key

    assert load_config(config_with_key(
        tmp_path, "side_routes.shield_tap_um", 25.0)).shield_tap_um == 25.0


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf")])
def test_shield_tap_must_be_positive(tmp_path, value):
    from helpers import config_with_key

    with pytest.raises(ConfigError, match="side_routes.shield_tap_um"):
        load_config(config_with_key(tmp_path, "side_routes.shield_tap_um", value))


def test_reference_config_addendum_values():
    cfg = load_config(REFERENCE_CONFIG)
    assert (cfg.polarity_policy, cfg.restore_family, cfg.restore_drive, cfg.restore_fanout) == (
        "auto", "inv", 2, 3)
    assert cfg.lpe_gds.name == "sg13cmos5l_stdcell.gds" and cfg.lpe_gds.is_absolute()
    assert (cfg.reduce_algorithm, cfg.reduce_tau, cfg.reduce_max_fill) == ("ideal-cell", 1e-14, 6)
    assert cfg.reduce_r_threshold == 0.0 and cfg.reduce_short_body_to_rail is True
    # Relative to the config file, so it lands on the shipping binary.
    assert cfg.reduce_binary.name == "spice-subckt-rc-reduce"
    assert cfg.reduce_binary.is_absolute()
    assert cfg.reduce_binary == (
        REFERENCE_CONFIG.parent.parent / "src/longhaul/demo/bin/spice-subckt-rc-reduce").resolve()
    assert cfg.tran_step_auto is True and cfg.tran_step_ps is None
    assert cfg.tran_step_scale == 1.0


def test_the_reducer_binary_can_be_overridden_by_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("LONGHAUL_REDUCER", str(tmp_path / "my-reducer"))
    assert load_config(CONFIG).reduce_binary == (tmp_path / "my-reducer").resolve()
    # An empty value means unset: the shipped default stays.
    monkeypatch.setenv("LONGHAUL_REDUCER", "  ")
    assert load_config(CONFIG).reduce_binary.name == "spice-subckt-rc-reduce"


def test_reducer_merge_options_parse(tmp_path):
    source = CONFIG.read_text().replace(
        'algorithm = "ideal-cell"', 'algorithm = "ideal-cell"\nmerge_devices = false\n'
        'merge_key_params = ["W", "L"]\nmerge_bucket = 2\nmerge_sort_param = "SA"')
    path = tmp_path / "merge.toml"
    path.write_text(source)
    cfg = load_config(path)
    assert cfg.reduce_merge_options() == dict(
        merge_devices=False, merge_key_params=("l", "w"), merge_bucket=2, merge_sort_param="sa")


@pytest.mark.parametrize(("line", "key"), [
    ("merge_bucket = -1", "merge_bucket"),
    ('merge_key_params = [""]', "merge_key_params"),
    ('merge_key_params = ["W", "w"]', "merge_key_params"),
    ('merge_key_params = ["M"]', "merge_key_params"),
    ('merge_sort_param = "sa"', "merge_sort_param"),
])
def test_reducer_rejects_invalid_merge_options(tmp_path, line, key):
    path = tmp_path / "merge.toml"
    path.write_text(CONFIG.read_text().replace('algorithm = "ideal-cell"', f'algorithm = "ideal-cell"\n{line}'))
    with pytest.raises(ConfigError, match=f"spice.lpe.reduce.{key}"):
        load_config(path)
def test_reduce_binary_key_is_refused(tmp_path):
    text = CONFIG.read_text().replace(
        "short_body_to_rail = true\n",
        'short_body_to_rail = true\nbinary = "bin/spice-subckt-rc-reduce"\n',
        1,
    )
    bad = tmp_path / "with_binary.toml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"spice\.lpe\.reduce\.binary was removed.*LONGHAUL_REDUCER"):
        load_config(bad)


def test_prebuilt_netlist_directories_are_optional(tmp_path):
    assert load_config(REFERENCE_CONFIG).lpe_prebuilt == ()
    text = REFERENCE_CONFIG.read_text().replace(
        "[spice.lpe]\n",
        '[spice.lpe]\nprebuilt = ["../lpe"]\n', 1)
    path = tmp_path / "config.toml"
    path.write_text(text)
    # A relative path resolves against the config file's directory.
    assert load_config(path).lpe_prebuilt == (
        (tmp_path.parent / "lpe").resolve(),)


def test_numeric_tran_step(tmp_path):
    cfg = load_config(config_with_tran_step(tmp_path, 5.0))
    assert cfg.tran_step_auto is False and cfg.tran_step_ps == 5.0


def _config_with_width_range(text, body):
    """A copy of the demo config whose width-factor table is `body`."""
    return re.sub(r"(?ms)^\[wire\.width_factor\].*?(?=^\[)",
                  f"[wire.width_factor]\n{body}\n\n", text)


def test_width_range_keeps_its_decimal_endpoints_and_default(tmp_path):
    path = tmp_path / "width.toml"
    path.write_text(_config_with_width_range(
        CONFIG.read_text(),
        "default = 1.15\nmin = 1.05\nmax = 2.05\nstep = 0.1"))
    cfg = load_config(path)
    assert cfg.width_factor == Range(1.15, 1.05, 2.05, 0.1)


def test_a_scalar_solve_table_is_refused_by_key(tmp_path):
    text = "solve = 7\n" + re.sub(r"(?ms)^\[solve\].*?(?=^\[)", "",
                                  CONFIG.read_text())
    path = tmp_path / "scalar-solve.toml"
    path.write_text(text)
    with pytest.raises(ConfigError, match="solve"):
        load_config(path)


def test_a_zero_width_range_is_refused_by_key(tmp_path):
    path = tmp_path / "zero-width.toml"
    path.write_text(_config_with_width_range(
        CONFIG.read_text(),
        "default = 0.0\nmin = 0.0\nmax = 10.0\nstep = 0.5"))
    with pytest.raises(ConfigError, match=r"wire\.width_factor"):
        load_config(path)


@pytest.mark.parametrize("value", ["fast", 0, -1.0, "10p"])
def test_bad_tran_step(value, tmp_path):
    with pytest.raises(ConfigError, match=r"solve\.tran_step"):
        load_config(config_with_tran_step(tmp_path, value))


@pytest.mark.parametrize("key,value", [
    ("polarity.policy", "sometimes"),
    ("polarity.restore_fanout", 0),
    ("polarity.restore_drive", 0),
    ("spice.lpe.reduce.algorithm", "gp"),
    ("spice.lpe.reduce.tau", 0.0),
    ("spice.lpe.reduce.max_fill", -1),
    ("spice.lpe.reduce.r_threshold", -1.0),
    ("solve.tran_step_scale", 0.0),
    ("solve.default_max_tran_ns", 0.0),
    ("solve.default_max_tran_ns", float("nan")),
])
def test_new_keys_rejected_naming_them(key, value, tmp_path):
    with pytest.raises(ConfigError, match=re.escape(key)):
        load_config(config_with_key(tmp_path, key, value))


def test_old_tran_step_key_is_gone(tmp_path):
    text = CONFIG.read_text().replace('tran_step = "auto"\n', "tran_step_ps = 10.0\n")
    assert 'tran_step = "auto"' not in text
    bad = tmp_path / "bad.toml"
    bad.write_text(text)
    # A 0.2.0 config gets told what the key became, not only that it is missing.
    with pytest.raises(ConfigError, match=r"solve\.tran_step_ps was renamed solve\.tran_step"):
        load_config(bad)


def test_netlist_source_key_was_removed(tmp_path):
    text = CONFIG.read_text().replace("[spice]\n", '[spice]\nnetlist_source = "schematic"\n', 1)
    bad = tmp_path / "bad.toml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"spice\.netlist_source was removed in 0\.4\.0"):
        load_config(bad)


def test_version_is_2026_12_14():
    # 2026.12.14 (CalVer YYYY.M.N): the version is part of every probe key, so
    # records from 2026.12.13 miss and are simulated again.
    assert longhaul.__version__ == "2026.12.14"
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == longhaul.__version__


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
    ("step = 0.05", "step = -0.05", r"wire\.below_scale\.step"),
    ("max = 10.0", "max = 1.0", r"wire\.width_factor"),
    ("below_scale]\ndefault = 1.0", "below_scale]\ndefault = 1.12",
     r"wire\.below_scale"),
])
def test_bad_step_names_key(tmp_path, old, new, key):
    with pytest.raises(ConfigError, match=key):
        load_config(_edited(tmp_path, old, new))


def test_max_pi_segment_um_was_replaced(tmp_path):
    bad = _edited(tmp_path, 'mesh = "auto"',
                  'mesh = "auto"\nmax_pi_segment_um = 50.0')
    with pytest.raises(ConfigError, match=r"path\.max_pi_segment_um was replaced "
                                          r"by path\.mesh"):
        load_config(bad)


def test_missing_max_tran_step_raises(tmp_path):
    bad = _edited(tmp_path, "max_tran_step_ns = 0.05\n", "")
    with pytest.raises(ConfigError, match=r"solve\.max_tran_step_ns"):
        load_config(bad)


def test_stimulus_ramp_parses_a_positive_float(tmp_path):
    cfg = load_config(config_with_key(tmp_path, "solve.stimulus_ramp_ns", 0.05))
    assert cfg.stimulus_ramp_ns == 0.05


@pytest.mark.parametrize("value", [0.0, -0.01, float("nan"), float("inf"), True])
def test_bad_stimulus_ramp_names_its_key(tmp_path, value):
    with pytest.raises(ConfigError, match=r"solve\.stimulus_ramp_ns"):
        load_config(config_with_key(tmp_path, "solve.stimulus_ramp_ns", value))


def test_max_tran_range_parses_two_positive_floats(tmp_path):
    cfg = load_config(config_with_key(tmp_path, "solve.max_tran_range_ns", [0.02, 1.5]))
    assert cfg.max_tran_range_ns == (0.02, 1.5)


@pytest.mark.parametrize("value", [
    [0.01], [0.01, 2.0, 3.0], [0.0, 2.0], [0.01, 0.0],
    [2.0, 0.01], [0.5, 0.5], [0.01, "2.0"], [True, 2.0],
    [0.01, float("nan")], [0.01, float("inf")], 0.5,
])
def test_bad_max_tran_range_names_its_key(tmp_path, value):
    with pytest.raises(ConfigError, match=r"solve\.max_tran_range_ns"):
        load_config(config_with_key(tmp_path, "solve.max_tran_range_ns", value))


@pytest.mark.parametrize("line,value,key", [
    ("max_stages = 64", "0", r"solve\.max_stages"),
    ('mesh = "auto"', "0", r"path\.mesh"),
    ('mesh = "auto"', "-1", r"path\.mesh"),
    ('mesh = "auto"', "true", r"path\.mesh"),
    ('mesh = "auto"', '"auto2"', r"path\.mesh"),
    ('mesh = "auto"', "inf", r"path\.mesh"),
    ("length_step_um = 100.0", "0.0", r"path\.length_step_um"),
    ("tran_step_divisor = 20.0", "1.0", r"solve\.tran_step_divisor"),
    ("tran_step_divisor = 20.0", "0.5", r"solve\.tran_step_divisor"),
    ("tran_step_divisor = 20.0", "true", r"solve\.tran_step_divisor"),
    ("mesh_rc_fraction = 0.01", "0.0", r"path\.mesh_rc_fraction"),
    ("mesh_rc_fraction = 0.01", "1.0", r"path\.mesh_rc_fraction"),
    ("mesh_rc_fraction = 0.01", "1.5", r"path\.mesh_rc_fraction"),
    ("mesh_rc_fraction = 0.01", "true", r"path\.mesh_rc_fraction"),
    ('tran_step = "auto"', "0.0", r"solve\.tran_step"),
    ('tran_step = "auto"', "inf", r"solve\.tran_step"),
    ('tran_step = "auto"', '"auto2"', r"solve\.tran_step"),
    ("tran_step_scale = 1.0", "inf", r"solve\.tran_step_scale"),
])
def test_out_of_range_value_names_key(tmp_path, line, value, key):
    text = CONFIG.read_text()
    assert line in text
    bad = tmp_path / "bad.toml"
    bad.write_text(text.replace(line, f"{line.split(' = ')[0]} = {value}"))
    with pytest.raises(ConfigError, match=key):
        load_config(bad)


def test_per_layer_step_divisor_and_mesh_fraction_parse_and_resolve(tmp_path):
    text = CONFIG.read_text()
    text = text.replace("tran_step_divisor = 20.0\n", "", 1)
    text = text.replace("mesh_rc_fraction = 0.01\n", "", 1)
    text += (
        "\n[solve.tran_step_divisor]\n"
        "default = 20.0\n"
        "Metal1 = 40\n"
        "TopMetal1 = 10\n"
        "\n[path.mesh_rc_fraction]\n"
        "default = 0.01\n"
        "Metal1 = 0.02\n")
    path = tmp_path / "layers.toml"
    path.write_text(text)
    cfg = load_config(path)
    assert cfg.tran_step_divisor.default == 20.0
    assert cfg.tran_step_divisor.layers == {"Metal1": 40.0, "TopMetal1": 10.0}
    assert cfg.tran_step_divisor.for_layer("Metal1") == 40.0
    assert cfg.tran_step_divisor.for_layer("Metal4") == 20.0
    assert cfg.mesh_rc_fraction.default == 0.01
    assert cfg.mesh_rc_fraction.layers == {"Metal1": 0.02}
    assert cfg.mesh_rc_fraction.for_layer("Metal1") == 0.02
    assert cfg.mesh_rc_fraction.for_layer("Metal4") == 0.01


def test_per_layer_table_requires_default_and_valid_numbers(tmp_path):
    text = CONFIG.read_text().replace("tran_step_divisor = 20.0\n", "", 1)
    text += "\n[solve.tran_step_divisor]\nMetal1 = 40\n"
    bad = tmp_path / "nodefault.toml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"solve\.tran_step_divisor table"):
        load_config(bad)
    text = CONFIG.read_text().replace("mesh_rc_fraction = 0.01\n", "", 1)
    text += "\n[path.mesh_rc_fraction]\ndefault = 0.01\nMetal1 = 2\n"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"path\.mesh_rc_fraction\.Metal1"):
        load_config(bad)


def test_unknown_layer_names_are_refused_with_a_check_hint(tmp_path, pdk):
    from longhaul.tech import _check_layer_names

    text = CONFIG.read_text().replace("tran_step_divisor = 20.0\n", "", 1) + (
        "\n[solve.tran_step_divisor]\ndefault = 20.0\nMetl1 = 40\n")
    path = tmp_path / "badlayer.toml"
    path.write_text(text)
    cfg = load_config(path)
    with pytest.raises(ConfigError, match=r"Metl1.*longhaul check --config"):
        _check_layer_names(cfg, pdk.stack)


# --- Task 4: asset paths follow the config file, not the launch directory -----

# Config key -> (pattern that matches its line, TOML key, regex flags).
_ASSET_KEYS = {
    "search_paths": (r"^search_paths = \[.*?\]$", "search_paths", re.M | re.S),
    "magic_tech": (r"^magic_tech = .*$", "magic_tech", re.M),
    "magicrc": (r"^magicrc = .*$", "magicrc", re.M),
    "lef_files": (r"^files = \[.*?\]$", "files", re.M | re.S),
    "netlists": (r"^netlists = \[.*?\]$", "netlists", re.M | re.S),
    "osdi": (r"^osdi = \[.*?\]$", "osdi", re.M | re.S),
    "gds": (r"^gds = .*$", "gds", re.M),
    "model": (r'^path = "~/pdk[^"]*cornerMOSlv\.lib"$', "path", re.M),
}


def config_with_assets(directory: Path, **assets) -> Path:
    """A copy of the reference config in `directory` with asset keys rewritten.

    Each value is the TOML literal for that key, e.g. `'["rel/a.lef"]'`.
    """
    text = REFERENCE_CONFIG.read_text()
    for name, literal in assets.items():
        pattern, key, flags = _ASSET_KEYS[name]
        text, n = re.subn(pattern, lambda m, k=key, v=literal: f"{k} = {v}",
                          text, count=1, flags=flags)
        assert n == 1, name
    directory.mkdir(parents=True, exist_ok=True)
    copy = directory / "assets.toml"
    copy.write_text(text)
    return copy


def _every_asset(cfg):
    return (*cfg.liberty_search_paths, *cfg.lef_files, *cfg.netlists, *cfg.osdi,
            cfg.magic_tech, cfg.magicrc, cfg.lpe_gds,
            *(m.path for m in cfg.models))


def test_every_asset_path_is_absolute(tmp_path):
    cfg = load_config(config_with_assets(
        tmp_path, search_paths='["rel/lib"]', magic_tech='"rel/tech.tech"',
        magicrc='"rel/rc"', lef_files='["rel/a.lef", "rel/b.lef"]',
        netlists='["rel/n.spice"]', osdi='["rel/o.osdi"]', gds='"rel/c.gds"',
        model='"rel/m.lib"'))
    assert all(p.is_absolute() for p in _every_asset(cfg))


def test_relative_assets_resolve_against_the_config_directory(tmp_path, monkeypatch):
    conf = tmp_path / "conf dir"
    config = config_with_assets(
        conf, search_paths='["assets/lib"]', magic_tech='"assets/magic/t.tech"',
        magicrc='"assets/magic/rc"', lef_files='["assets/lef/a.lef"]',
        netlists='["assets/spice/n.spice"]', osdi='["assets/osdi/o.osdi"]',
        gds='"assets/gds/c.gds"', model='"assets/models/m.lib"')
    # A launch directory that holds a decoy with the same relative layout.
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "assets").mkdir(parents=True)
    monkeypatch.chdir(elsewhere)
    cfg = load_config(config)
    assert cfg.liberty_search_paths == ((conf / "assets/lib").resolve(),)
    assert cfg.lef_files == ((conf / "assets/lef/a.lef").resolve(),)
    assert cfg.netlists == ((conf / "assets/spice/n.spice").resolve(),)
    assert cfg.osdi == ((conf / "assets/osdi/o.osdi").resolve(),)
    assert cfg.magic_tech == (conf / "assets/magic/t.tech").resolve()
    assert cfg.magicrc == (conf / "assets/magic/rc").resolve()
    assert cfg.lpe_gds == (conf / "assets/gds/c.gds").resolve()
    assert cfg.models[0].path == (conf / "assets/models/m.lib").resolve()


def test_asset_paths_expand_environment_variables_and_home(tmp_path, monkeypatch):
    monkeypatch.setenv("LONGHAUL_TEST_ASSETS", str(tmp_path / "env assets"))
    cfg = load_config(config_with_assets(
        tmp_path, lef_files='["$LONGHAUL_TEST_ASSETS/a.lef"]',
        osdi='["~/osdi/x.osdi"]'))
    assert cfg.lef_files == ((tmp_path / "env assets/a.lef").resolve(),)
    assert cfg.osdi == ((Path.home() / "osdi/x.osdi").resolve(),)


def test_the_config_path_is_absolute(tmp_path, monkeypatch):
    config = config_with_assets(tmp_path)
    monkeypatch.chdir(tmp_path)
    cfg = load_config(Path("assets.toml"))
    assert cfg.path.is_absolute() and cfg.path == config.resolve()


# --- Task 5: table types and numeric domains before anything runs -------------


def _spice_as_a_number(tmp_path):
    """The reference config with `spice = 3` at the top level and no [spice] tables."""
    text = re.sub(r"^\[+spice[^\]]*\]+\n", "", CONFIG.read_text(), flags=re.M)
    bad = tmp_path / "bad.toml"
    bad.write_text("spice = 3\n" + text)
    return bad


def test_a_table_that_is_not_a_table_names_it(tmp_path):
    with pytest.raises(ConfigError, match=r"spice must be a table"):
        load_config(_spice_as_a_number(tmp_path))


@pytest.mark.parametrize("value", [200.0, 100.0, 0.0, -5.0, float("inf"), float("nan")])
def test_swing_threshold_must_lie_strictly_between_0_and_100(value, tmp_path):
    with pytest.raises(ConfigError, match=r"measure\.delay_target_swing_pct"):
        load_config(config_with_key(tmp_path, "measure.delay_target_swing_pct", value))


@pytest.mark.parametrize("key,value", [
    ("path.default_length_um", 0.0),
    ("path.default_length_um", float("nan")),
    ("cells.default_drive", 0),
    ("wire.via_cuts.default", 3),
    ("rc.tc_reference_c", float("inf")),
])
def test_an_out_of_domain_value_names_its_key(key, value, tmp_path):
    with pytest.raises(ConfigError, match=re.escape(key)):
        load_config(config_with_key(tmp_path, key, value))


def test_pull_ohms_key_is_refused(tmp_path):
    from helpers import _demo_text

    path = tmp_path / "c.toml"
    path.write_text(_demo_text() + "\n[experimental]\npull_ohms = 1.0\n")
    with pytest.raises(ConfigError, match="^experimental\\.pull_ohms was removed "
                                          "in 0\\.10\\.0: side routes are always "
                                          "simulated; delete \\[experimental\\]$"):
        load_config(path)


# --- optional LSF execution settings -----------------------------------------


def _lsf_body(**changes) -> str:
    values = {
        "enabled": "true", "queue": '"example-batch"', "project": '"example-project"',
        "max_jobs": "50", "memory_mb": "1024",
        "timeout_s": "900",
    }
    values.update({k: str(v) for k, v in changes.items()})
    return "\n".join(f"{k} = {v}" for k, v in values.items())


def _config_with_lsf(tmp_path, body: str) -> Path:
    """A copy of the demo config with an [execution.lsf] table appended."""
    path = tmp_path / "lsf.toml"
    path.write_text(CONFIG.read_text() + f"\n[execution.lsf]\n{body}\n")
    return path


@pytest.mark.parametrize(("key", "value"), [
    ("wire.spacing_factor.min", 0.0),
    ("wire.below_scale.min", -1.0),
    ("wire.above_scale.min", -1.0),
    ("wire.via_cuts.choices", [0, 1, 2, 3]),
    ("cells.regex", "["),
    ("liberty.pvt_regex", "no_named_capture"),
])
def test_config_rejects_invalid_ranges_and_regexes_at_load(tmp_path, key, value):
    with pytest.raises(ConfigError, match=re.escape(key)):
        load_config(config_with_key(tmp_path, key, value))


def test_lsf_execution_settings_are_optional():
    assert load_config(CONFIG).execution_lsf is None


def test_lsf_execution_settings_parse(tmp_path, monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getfqdn", lambda: "submit-host.example.test")
    lsf = load_config(_config_with_lsf(tmp_path, _lsf_body())).execution_lsf
    assert lsf is not None
    assert lsf.enabled is True
    assert lsf.queue == "example-batch" and lsf.project == "example-project"
    assert (lsf.max_jobs, lsf.memory_mb, lsf.timeout_s) == (50, 1024, 900.0)
    # The tuning knobs keep their documented defaults.
    assert (lsf.slots, lsf.memory_limit_mb) == (2, None)
    assert (lsf.poll_interval_s, lsf.grace_s, lsf.env) == (5.0, 60.0, ())
    assert lsf.pilot_idle_min == 10.0
    assert lsf.pilot_host == "submit-host.example.test"
    assert lsf.pilot_port == 0
    assert lsf.pilot_pending_limit_min == 0.0


def test_lsf_optional_settings_parse(tmp_path):
    lsf = load_config(_config_with_lsf(tmp_path, _lsf_body(
        slots=4, memory_limit_mb=2048, poll_interval_s=2.5, grace_s=0,
        env='["SPICE_LIB_DIR", "LD_LIBRARY_PATH"]', pilot_idle_min=0))).execution_lsf
    assert lsf is not None
    assert (lsf.slots, lsf.memory_limit_mb) == (4, 2048)
    assert (lsf.poll_interval_s, lsf.grace_s) == (2.5, 0.0)
    assert lsf.env == ("SPICE_LIB_DIR", "LD_LIBRARY_PATH")
    assert lsf.pilot_idle_min == 0.0

    custom = load_config(_config_with_lsf(tmp_path, _lsf_body(
        pilot_idle_min=2.5))).execution_lsf
    assert custom is not None and custom.pilot_idle_min == 2.5

    tcp = load_config(_config_with_lsf(tmp_path, _lsf_body(
        pilot_host='"submit.example.com"', pilot_port="4567",
        pilot_pending_limit_min="12.5"))).execution_lsf
    assert tcp is not None
    assert tcp.pilot_host == "submit.example.com"
    assert tcp.pilot_port == 4567
    assert tcp.pilot_pending_limit_min == 12.5


def test_lsf_select_and_staging_defaults(tmp_path):
    lsf = load_config(_config_with_lsf(tmp_path, _lsf_body())).execution_lsf
    assert lsf is not None
    assert lsf.select is None and lsf.stage_inputs is True


def test_lsf_select_parses(tmp_path):
    body = _lsf_body(select='"type==X86_64"')
    lsf = load_config(_config_with_lsf(tmp_path, body)).execution_lsf
    assert lsf is not None and lsf.select == "type==X86_64"


def test_select_refuses_a_wrapped_value(tmp_path):
    body = _lsf_body(select=chr(39) + "select[type==X86_64]" + chr(39))
    with pytest.raises(ConfigError, match=r"execution\.lsf\.select"):
        load_config(_config_with_lsf(tmp_path, body))


def test_stage_inputs_must_be_a_bool(tmp_path):
    body = _lsf_body(stage_inputs='"yes"')
    with pytest.raises(ConfigError, match=r"execution\.lsf\.stage_inputs"):
        load_config(_config_with_lsf(tmp_path, body))


def test_a_disabled_lsf_table_still_parses(tmp_path):
    lsf = load_config(_config_with_lsf(tmp_path, _lsf_body(enabled="false"))).execution_lsf
    assert lsf is not None and lsf.enabled is False


def test_lsf_project_is_optional(tmp_path):
    body = "\n".join(line for line in _lsf_body().splitlines()
                     if not line.startswith("project = "))
    assert load_config(_config_with_lsf(tmp_path, body)).execution_lsf.project is None


@pytest.mark.parametrize("changes, key", [
    ({"queue": '""'}, r"execution\.lsf\.queue"),
    ({"max_jobs": "0"}, r"execution\.lsf\.max_jobs"),
    ({"max_jobs": "1.5"}, r"execution\.lsf\.max_jobs"),
    ({"memory_mb": "0"}, r"execution\.lsf\.memory_mb"),
    ({"timeout_s": "0"}, r"execution\.lsf\.timeout_s"),
    ({"timeout_s": "nan"}, r"execution\.lsf\.timeout_s"),
    ({"slots": "0"}, r"execution\.lsf\.slots"),
    ({"memory_limit_mb": "0"}, r"execution\.lsf\.memory_limit_mb"),
    ({"poll_interval_s": "0"}, r"execution\.lsf\.poll_interval_s"),
    ({"grace_s": "-1"}, r"execution\.lsf\.grace_s"),
    ({"pilot_idle_min": "-1"}, r"execution\.lsf\.pilot_idle_min"),
    ({"pilot_idle_min": "nan"}, r"execution\.lsf\.pilot_idle_min"),
    ({"pilot_idle_min": "inf"}, r"execution\.lsf\.pilot_idle_min"),
    ({"pilot_host": '""'}, r"execution\.lsf\.pilot_host"),
    ({"pilot_host": '123'}, r"execution\.lsf\.pilot_host"),
    ({"pilot_port": "-1"}, r"execution\.lsf\.pilot_port"),
    ({"pilot_port": "70000"}, r"execution\.lsf\.pilot_port"),
    ({"pilot_port": '"80"'}, r"execution\.lsf\.pilot_port"),
    ({"pilot_pending_limit_min": "-1"}, r"execution\.lsf\.pilot_pending_limit_min"),
    ({"pilot_pending_limit_min": "nan"}, r"execution\.lsf\.pilot_pending_limit_min"),
    ({"pilot_pending_limit_min": "inf"}, r"execution\.lsf\.pilot_pending_limit_min"),
    ({"env": '["not-a-name"]'}, r"execution\.lsf\.env"),
    ({"env": "[7]"}, r"execution\.lsf\.env"),
])
def test_bad_lsf_setting_names_its_key(tmp_path, changes, key):
    with pytest.raises(ConfigError, match=key):
        load_config(_config_with_lsf(tmp_path, _lsf_body(**changes)))


def test_lsf_missing_key_names_it(tmp_path):
    body = "\n".join(line for line in _lsf_body().splitlines()
                     if not line.startswith("queue = "))
    with pytest.raises(ConfigError, match=r"execution\.lsf\.queue"):
        load_config(_config_with_lsf(tmp_path, body))


def test_lsf_work_dir_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match=r"execution\.lsf\.work_dir was removed"):
        load_config(_config_with_lsf(tmp_path, _lsf_body(work_dir='"./shared-study-work"')))


def test_lsf_settings_do_not_enter_the_probe_identity(pdk, tmp_path):
    from dataclasses import replace

    from helpers import fake_tech

    from longhaul.cache import run_settings

    tech = fake_tech(pdk, tmp_path)
    before = run_settings(tech)
    tech.cfg = replace(tech.cfg, execution_lsf=LsfSettings(
        enabled=True, queue="q", project=None, max_jobs=1,
        memory_mb=1, timeout_s=1.0, pilot_idle_min=0.0))
    assert run_settings(tech) == before


# --- asset aliases under the run umbrella ------------------------------------


def test_asset_alias_links_under_the_current_run_assets(tmp_path, monkeypatch):
    import tempfile

    from longhaul.config import UNSAFE_IN_A_TOKEN, asset_alias
    from longhaul.run_dir import current_run_paths, reset_run_paths

    spaced_dir = tmp_path / "with space"
    spaced_dir.mkdir()
    asset = spaced_dir / "model.lib"
    asset.write_text("* model\n")
    monkeypatch.setenv("LONGHAUL_ROOT", str(tmp_path / "umbrella"))
    reset_run_paths()
    try:
        got = asset_alias(asset, UNSAFE_IN_A_TOKEN)
        assets = current_run_paths().assets_dir
    finally:
        reset_run_paths()

    assert got.is_relative_to(assets.resolve())
    assert not got.is_relative_to(
        (Path(tempfile.gettempdir()) / "longhaul-assets").resolve())
    assert got.resolve() == asset.resolve()
    assert got.read_text() == "* model\n"


def test_asset_alias_falls_back_to_tmp_only_when_the_base_is_unsafe(tmp_path):
    import os
    import tempfile

    from longhaul.config import (
        UNSAFE_IN_A_TOKEN,
        asset_alias,
        is_local_asset_fallback,
    )

    spaced_dir = tmp_path / "with space"
    spaced_dir.mkdir()
    asset = spaced_dir / "model.lib"
    asset.write_text("* model\n")
    unsafe_base = tmp_path / "base with space"

    got = asset_alias(asset, UNSAFE_IN_A_TOKEN, assets_dir=unsafe_base)
    again = asset_alias(asset, UNSAFE_IN_A_TOKEN, assets_dir=unsafe_base)

    # Per-user, per-process private fallback: under the temp directory with
    # the uid in its name, never the shared fixed `longhaul-assets` root two
    # users (or two processes) would collide in.
    fallback_root = got.parent.parent
    assert got.is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert fallback_root.name.startswith(f"longhaul-assets-{os.getuid()}-")
    assert fallback_root.name != "longhaul-assets"
    assert again == got  # memoized per process: the same fallback root
    assert is_local_asset_fallback(got)
    assert got.resolve() == asset.resolve()


def test_dealias_maps_two_runs_aliases_back_to_the_one_source(tmp_path):
    from longhaul.config import (
        UNSAFE_IN_A_TOKEN,
        asset_alias,
        dealias_path,
        dealias_text,
        is_local_asset_fallback,
    )

    spaced_dir = tmp_path / "with space"
    spaced_dir.mkdir()
    asset = spaced_dir / "model.lib"
    asset.write_text("* model\n")
    run_a = tmp_path / "umbrella" / "runs" / "run-a" / "assets"
    run_b = tmp_path / "umbrella" / "runs" / "run-b" / "assets"

    alias_a = asset_alias(asset, UNSAFE_IN_A_TOKEN, assets_dir=run_a)
    alias_b = asset_alias(asset, UNSAFE_IN_A_TOKEN, assets_dir=run_b)

    assert alias_a != alias_b  # per-run alias trees stay isolated on disk
    assert dealias_path(alias_a) == asset.resolve()
    assert dealias_path(alias_b) == asset.resolve()
    text_a = f".lib {alias_a} Corner_SS\n"
    text_b = f".lib {alias_b} Corner_SS\n"
    assert dealias_text(text_a) == dealias_text(text_b) == f".lib {asset.resolve()} Corner_SS\n"
    # A plain (non-alias) symlink is not rewritten: only created aliases are.
    plain_link = tmp_path / "plain.lib"
    plain_link.symlink_to(asset)
    assert dealias_path(plain_link) == plain_link
    assert not is_local_asset_fallback(alias_a)


def test_dealias_handles_a_hashed_alias_filename(tmp_path):
    from longhaul.config import (
        UNSAFE_IN_A_TOKEN,
        asset_alias,
        dealias_path,
        dealias_text,
    )

    spaced_dir = tmp_path / "with space"
    spaced_dir.mkdir()
    asset = spaced_dir / "my model.lib"
    asset.write_text("* model\n")

    alias = asset_alias(asset, UNSAFE_IN_A_TOKEN, assets_dir=tmp_path / "assets")

    assert alias.name != asset.name  # the space in the name was hashed away
    assert dealias_path(alias) == asset.resolve()
    assert dealias_text(f".lib {alias} S\n") == f".lib {asset.resolve()} S\n"


def test_asset_alias_leaves_a_safe_path_alone(tmp_path):
    from longhaul.config import UNSAFE_IN_A_TOKEN, asset_alias

    asset = tmp_path / "model.lib"
    asset.write_text("* model\n")
    assert asset_alias(asset, UNSAFE_IN_A_TOKEN,
                       assets_dir=tmp_path / "base with space") == asset


# --- the variation multiplier ------------------------------------------------


def test_removed_scan_start_key_still_loads_once_with_a_warning(tmp_path, caplog):
    import logging

    path = tmp_path / "s.toml"
    path.write_text(CONFIG.read_text().replace(
        "[solve]\n", '[solve]\nscan_start = "one"\n', 1))
    with caplog.at_level(logging.WARNING, logger="longhaul.config"):
        cfg = load_config(path)
    assert not hasattr(cfg, "scan_start")
    warnings = [r.getMessage() for r in caplog.records
                if "solve.scan_start is no longer used" in r.getMessage()]
    assert len(warnings) == 1


def test_probe_window_defaults_to_2():
    assert load_config(CONFIG).probe_window == 2


def test_probe_window_reads_an_integer(tmp_path):
    path = tmp_path / "s.toml"
    path.write_text(CONFIG.read_text().replace("probe_window = 2", "probe_window = 4", 1))
    assert load_config(path).probe_window == 4


@pytest.mark.parametrize("value", ["0", "-1", "2.5", '"2"'])
def test_probe_window_rejects_zero_and_non_integers(tmp_path, value):
    path = tmp_path / "s.toml"
    path.write_text(CONFIG.read_text().replace(
        "probe_window = 2", f"probe_window = {value}", 1))
    with pytest.raises(ConfigError, match=r"solve\.probe_window"):
        load_config(path)


def test_variation_sigma_defaults_to_three():
    assert load_config(CONFIG).variation_sigma == 3.0


def _with_variation_sigma(tmp_path, value):
    path = tmp_path / "v.toml"
    path.write_text(CONFIG.read_text().replace("sigma = 3.0", f"sigma = {value!r}", 1))
    return path


@pytest.mark.parametrize("value, expected", [(1.5, 1.5), (0, 0.0)])
def test_variation_sigma_parses(tmp_path, value, expected):
    assert load_config(_with_variation_sigma(tmp_path, value)).variation_sigma == expected


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_bad_variation_sigma_names_its_key(tmp_path, value):
    with pytest.raises(ConfigError, match=r"variation\.sigma"):
        load_config(_with_variation_sigma(tmp_path, value))


def test_variation_sigma_max_defaults_and_bounds_the_slider(tmp_path):
    assert load_config(CONFIG).variation_sigma_max == 6.0
    # An explicit max below sigma is refused by name.
    path = tmp_path / "v.toml"
    path.write_text(CONFIG.read_text().replace("sigma_max = 6.0", "sigma_max = 2.0", 1))
    with pytest.raises(ConfigError, match=r"variation\.sigma_max"):
        load_config(path)
    # A sigma above the default max raises the max with it when omitted.
    path.write_text(CONFIG.read_text().replace("sigma = 3.0\nsigma_max = 6.0", "sigma = 8.0", 1))
    cfg = load_config(path)
    assert cfg.variation_sigma == 8.0
    assert cfg.variation_sigma_max == 8.0


def test_variation_sigma_does_not_enter_the_probe_identity(pdk, tmp_path):
    from dataclasses import replace

    from helpers import fake_tech

    from longhaul.cache import run_settings

    tech = fake_tech(pdk, tmp_path)
    before = run_settings(tech)
    tech.cfg = replace(tech.cfg, variation_sigma=1.0)
    assert run_settings(tech) == before


def _with_rail_pins(tmp_path, mapping):
    body = "".join(f'{pin} = "{role}"\n' for pin, role in mapping.items())
    path = tmp_path / "rail_pins.toml"
    path.write_text(_demo_text() + f"\n[cells.rail_pins]\n{body}")
    return path


def test_rail_pins_default_to_empty():
    assert load_config(CONFIG).rail_pins == {}


def test_rail_pins_map_auxiliary_pins_to_rails(tmp_path):
    cfg = load_config(_with_rail_pins(tmp_path, {"VNW": "power", "VPW": "ground"}))
    assert cfg.rail_pins == {"VNW": "power", "VPW": "ground"}


def test_a_rail_pin_role_must_be_power_or_ground(tmp_path):
    with pytest.raises(ConfigError, match=r"cells\.rail_pins\.VNW must be one of power, ground"):
        load_config(_with_rail_pins(tmp_path, {"VNW": "bias"}))


def test_rail_pins_must_be_a_table(tmp_path):
    with pytest.raises(ConfigError, match=r"cells\.rail_pins must be a table"):
        load_config(_config_copy(tmp_path, r"^(default_drive = 4\n)", 'rail_pins = "VNW"\n'))


def _with_models(tmp_path, entries: str) -> Path:
    text, n = re.subn(r"^\[\[spice\.models\]\]\npath = .*\nsection = .*\n",
                      lambda m: entries, _demo_text(), count=1, flags=re.MULTILINE)
    assert n == 1
    path = tmp_path / "models.toml"
    path.write_text(text)
    return path


def test_a_model_entry_without_keys_applies_everywhere():
    (m,) = load_config(CONFIG).models
    assert (m.corners, m.vths) == ((), ())


def test_model_entries_take_a_corner_and_vth_string_or_list(tmp_path):
    cfg = load_config(_with_models(tmp_path,
        '[[spice.models]]\npath = "/m/a.lib"\nsection = "Corner_SS"\ncorner = "SS"\n'
        '[[spice.models]]\npath = "/m/b.lib"\nsection = "Dev"\nvth = ["lvt", "svt"]\n'))
    assert [(m.section, m.corners, m.vths) for m in cfg.models] == [
        ("Corner_SS", ("SS",), ()), ("Dev", (), ("lvt", "svt"))]


def test_an_empty_model_key_list_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.models\[0\]\.vth"):
        load_config(_with_models(tmp_path,
            '[[spice.models]]\npath = "/m/a.lib"\nsection = "x"\nvth = []\n'))


def test_an_unknown_model_entry_key_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.models\[0\].*vt.*corner, path, section, vth"):
        load_config(_with_models(tmp_path,
            '[[spice.models]]\npath = "/m/a.lib"\nsection = "x"\nvt = "lvt"\n'))


def test_prebuilt_libraries_default_to_none():
    assert load_config(CONFIG).lpe_prebuilt_libraries == ()


def test_prebuilt_libraries_resolve_beside_the_config(tmp_path):
    lib = demo_cell_library(tmp_path)
    cfg = load_config(config_with_libraries(tmp_path, ["cells.dspf"]))  # relative
    assert cfg.lpe_prebuilt_libraries == (lib.resolve(),)


def test_simulator_defaults_to_ngspice(tmp_path):
    assert load_config(CONFIG).simulator == "ngspice"
    absent = _config_copy(tmp_path, r'^simulator = "ngspice"\n', "", re.MULTILINE)
    assert load_config(absent).simulator == "ngspice"


def test_an_unknown_simulator_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.simulator must be one of ngspice, spectre"):
        load_config(config_with_key(tmp_path, "spice.simulator", "hspice"))


def _config_without(tmp_path, key):
    text = _demo_text()
    if key in ("magic_layers", "magic_vias", "tc1_ppm_per_k"):
        text, n = re.subn(rf"^\[rc\.{key}\].*?(?=^\[|\Z)", "", text, count=1,
                          flags=re.MULTILINE | re.DOTALL)
    else:
        text, n = re.subn(rf"^{key} = .*\n", "", text, count=1, flags=re.MULTILINE)
    assert n == 1, key
    path = tmp_path / "without.toml"
    path.write_text(text)
    return path


@pytest.mark.parametrize("key", ["magicrc", "magic_tech", "magic_style", "corner",
                                 "tc_reference_c", "magic_layers", "magic_vias",
                                 "tc1_ppm_per_k"])
def test_the_magic_backend_requires_each_magic_key(tmp_path, key):
    with pytest.raises(ConfigError, match=rf"rc\.{key}"):
        load_config(_config_without(tmp_path, key))


def test_an_rc_backend_that_is_neither_form_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"rc\.backend.*magic.*module:callable"):
        load_config(config_with_key(tmp_path, "rc.backend", "analytical"))


def _config_with_ir_window(tmp_path, start=None, end=None, *, drop_table=False):
    import re

    from helpers import _demo_text

    lines = _demo_text().splitlines()
    if drop_table:
        kept, skipping = [], False
        for line in lines:
            if line.strip() == "[measure.ir_drop]":
                skipping = True
                continue
            if skipping and line.startswith("["):
                skipping = False
            if not skipping:
                kept.append(line)
        lines = kept
    text = "\n".join(lines) + "\n"
    if start is not None:
        text = re.sub(r"(?m)^window_start_pct = .*$",
                      f"window_start_pct = {start}", text)
    if end is not None:
        text = re.sub(r"(?m)^window_end_pct = .*$", f"window_end_pct = {end}", text)
    path = tmp_path / "ir_window.toml"
    path.write_text(text)
    return path


def test_ir_window_defaults_and_validation(tmp_path):
    from longhaul.config import load_config
    from longhaul.errors import ConfigError

    cfg = load_config(_config_with_ir_window(tmp_path, drop_table=True))
    assert (cfg.ir_window_start_pct, cfg.ir_window_end_pct) == (10.0, 75.0)
    for start, end in ((75.0, 75.0), (-1.0, 75.0), (10.0, 101.0), (80.0, 20.0)):
        with pytest.raises(ConfigError, match="measure.ir_drop"):
            load_config(_config_with_ir_window(tmp_path, start, end))


def _config_with_execution(tmp_path, body: str, lsf_body: str | None = None) -> Path:
    path = tmp_path / "execution.toml"
    base = CONFIG.read_text().replace(
        "[execution]\nabort_on_failure = false\n", "", 1)
    text = base + f"\n[execution]\n{body}\n"
    if lsf_body is not None:
        text += f"\n[execution.lsf]\n{lsf_body}\n"
    path.write_text(text)
    return path


def test_abort_on_failure_defaults_off():
    assert load_config(CONFIG).abort_on_failure is False


def test_abort_on_failure_is_read_from_execution(tmp_path):
    alone = load_config(_config_with_execution(tmp_path, "abort_on_failure = true"))
    assert alone.abort_on_failure is True
    both = load_config(_config_with_execution(
        tmp_path, "abort_on_failure = true", _lsf_body()))
    assert both.abort_on_failure is True and both.execution_lsf is not None


def test_abort_on_failure_must_be_a_bool(tmp_path):
    with pytest.raises(ConfigError, match=r"execution\.abort_on_failure"):
        load_config(_config_with_execution(tmp_path, 'abort_on_failure = "yes"'))


def test_prompt_before_overwrite_was_removed(tmp_path):
    text = CONFIG.read_text().replace(
        "[liberty]", "[config]\nprompt_before_overwrite = true\n\n[liberty]", 1)
    path = tmp_path / "config_copy.toml"
    path.write_text(text)
    with pytest.raises(
            ConfigError,
            match=r"config\.prompt_before_overwrite was removed in 0\.10\.0: "
                  r"runs never write the config; run longhaul check --update "
                  r"to add new options"):
        load_config(path)


def _config_with_liberty_workers(tmp_path, line):
    text = CONFIG.read_text().replace("workers = 0", line, 1)
    path = tmp_path / "config_copy.toml"
    path.write_text(text)
    return path


def test_liberty_workers_defaults_to_automatic():
    assert load_config(CONFIG).liberty_workers == 0


def test_liberty_workers_is_read_from_config(tmp_path):
    path = _config_with_liberty_workers(tmp_path, "workers = 3")
    assert load_config(path).liberty_workers == 3


@pytest.mark.parametrize("line", ["workers = -1", 'workers = "auto"', "workers = 1.5"])
def test_liberty_workers_must_be_a_nonnegative_integer(tmp_path, line):
    path = _config_with_liberty_workers(tmp_path, line)
    with pytest.raises(ConfigError, match="liberty.workers"):
        load_config(path)


def test_liberty_index_dir_defaults_to_the_run_cache_and_resolves_paths(tmp_path):
    assert load_config(CONFIG).liberty_index_dir is None
    for line, want in [('index_dir = ""', None),
                       ('index_dir = "idx"', tmp_path / "idx"),
                       (f'index_dir = "{tmp_path}/abs"', tmp_path / "abs")]:
        path = tmp_path / "config_copy.toml"
        path.write_text(CONFIG.read_text().replace('index_dir = ""', line, 1))
        assert load_config(path).liberty_index_dir == want, line


def _config_with_skip_kinds(tmp_path, line):
    import re

    text = re.sub(r"skip_kinds = \[.*?\]\n", "", CONFIG.read_text(), count=1,
                  flags=re.DOTALL)
    text = text.replace("workers = 0", f"workers = 0\n{line}", 1)
    path = tmp_path / "config_copy.toml"
    path.write_text(text)
    return path


def test_liberty_skip_kinds_default_to_what_longhaul_never_reads():
    assert load_config(CONFIG).liberty_skip_kinds == (
        "ccsn", "output_current", "driver_waveform", "internal_power", "constraint",
        "ccst", "ccsp", "retaining", "receiver_capacitance", "electromigration",
        "dynamic_current", "cell_delay", "transition")


def test_liberty_skip_kinds_always_adds_cell_delay_and_transition(tmp_path):
    path = _config_with_skip_kinds(tmp_path, "skip_kinds = []")
    assert load_config(path).liberty_skip_kinds == ("cell_delay", "transition")


def test_ocv_sigma_is_read_by_default_even_with_variation_disabled(tmp_path):
    path = _config_with_skip_kinds(tmp_path, "skip_kinds = []")
    assert "ocv_sigma" not in load_config(path).liberty_skip_kinds
    path.write_text(path.read_text().replace("sigma = 3.0", "sigma = 0.0", 1))
    assert "ocv_sigma" not in load_config(path).liberty_skip_kinds


def test_an_explicit_ocv_sigma_skip_is_refused_with_a_positive_sigma(tmp_path):
    path = _config_with_skip_kinds(tmp_path, 'skip_kinds = ["ocv_sigma"]')
    with pytest.raises(ConfigError, match=r"liberty\.skip_kinds.*longhaul check"):
        load_config(path)
    text = path.read_text().replace("sigma = 3.0", "sigma = 0.0", 1)
    path.write_text(text)
    assert load_config(path).liberty_skip_kinds == (
        "ocv_sigma", "cell_delay", "transition")


def test_liberty_skip_kinds_accepts_exact_group_names(tmp_path):
    path = _config_with_skip_kinds(tmp_path, 'skip_kinds = ["rise_power", "ccsn"]')
    assert load_config(path).liberty_skip_kinds == (
        "rise_power", "ccsn", "cell_delay", "transition")


def test_liberty_skip_kinds_keeps_a_listed_transition_once(tmp_path):
    path = _config_with_skip_kinds(
        tmp_path, 'skip_kinds = ["ccsn", "cell_delay", "transition"]')
    assert load_config(path).liberty_skip_kinds == (
        "ccsn", "cell_delay", "transition")


def test_liberty_skip_kinds_refuses_unknown_kinds_with_upstreams_text(tmp_path):
    path = _config_with_skip_kinds(tmp_path, 'skip_kinds = ["bogus_kind"]')
    with pytest.raises(ConfigError, match='unknown skip kind "bogus_kind"'):
        load_config(path)


@pytest.mark.parametrize("line", ['skip_kinds = "ccsn"', "skip_kinds = [1]",
                                  "skip_kinds = [true]"])
def test_liberty_skip_kinds_must_be_a_list_of_strings(tmp_path, line):
    path = _config_with_skip_kinds(tmp_path, line)
    with pytest.raises(ConfigError, match="liberty.skip_kinds"):
        load_config(path)


def _config_with_spice_extra(tmp_path, extra: str):
    import re

    text = CONFIG.read_text()
    text = re.sub(r"simulator_args = \[\]\n", "", text, count=1)
    text = re.sub(r"deck_lines = \[\]\n", "", text, count=1)
    text = re.sub(r"deck_timeout_min = .*\n", "", text, count=1)
    text = text.replace('simulator = "ngspice"', f'simulator = "ngspice"\n{extra}', 1)
    path = tmp_path / "config_spice_extra.toml"
    path.write_text(text)
    return path


def test_spice_simulator_args_and_deck_lines_default_empty(tmp_path):
    cfg = load_config(_config_with_spice_extra(tmp_path, ""))
    assert cfg.simulator_args == ()
    assert cfg.deck_lines == ()
    assert cfg.deck_timeout_min == 10.0


def test_spice_deck_timeout_min_parses_zero_and_positive(tmp_path):
    cfg = load_config(_config_with_spice_extra(tmp_path, "deck_timeout_min = 0\n"))
    assert cfg.deck_timeout_min == 0.0
    cfg = load_config(_config_with_spice_extra(tmp_path, "deck_timeout_min = 2.5\n"))
    assert cfg.deck_timeout_min == 2.5


@pytest.mark.parametrize("line", [
    "deck_timeout_min = -1",
    'deck_timeout_min = "10"',
    "deck_timeout_min = nan",
    "deck_timeout_min = inf",
    "deck_timeout_min = true",
])
def test_spice_deck_timeout_min_validation(tmp_path, line):
    with pytest.raises(ConfigError, match=r"spice\.deck_timeout_min"):
        load_config(_config_with_spice_extra(tmp_path, line))


def test_spice_simulator_args_and_deck_lines_parse(tmp_path):
    path = _config_with_spice_extra(
        tmp_path,
        'simulator_args = ["+aps", "+mt=4"]\n'
        'deck_lines = [".option reltol=1e-4", "simulator lang=spectre\\nmyopts options errpreset=conservative"]\n'
        'deck_timeout_min = 2.5\n',
    )
    cfg = load_config(path)
    assert cfg.simulator_args == ("+aps", "+mt=4")
    assert cfg.deck_lines == (
        ".option reltol=1e-4",
        "simulator lang=spectre",
        "myopts options errpreset=conservative",
    )
    assert cfg.deck_timeout_min == 2.5


@pytest.mark.parametrize("line", [
    'simulator_args = "+aps"',
    "simulator_args = [1]",
    'simulator_args = [""]',
])
def test_spice_simulator_args_validation(tmp_path, line):
    with pytest.raises(ConfigError, match=r"spice\.simulator_args"):
        load_config(_config_with_spice_extra(tmp_path, line))


@pytest.mark.parametrize("line", [
    'deck_lines = ".option reltol=1e-4"',
    "deck_lines = [42]",
])
def test_spice_deck_lines_validation(tmp_path, line):
    with pytest.raises(ConfigError, match=r"spice\.deck_lines"):
        load_config(_config_with_spice_extra(tmp_path, line))


def test_decap_settings_on_demo_config():
    cfg = load_config(CONFIG)
    assert cfg.decap_regex == r"^sg13cmos5l_decap_\d+$"
    assert cfg.decap_default_cell == "auto"
    assert cfg.decap_count_default == 0
    assert cfg.decap_count_max == 8
    assert cfg.decap_pin_ohms == Range(default=0.0, min=0.0, max=500.0, step=50.0)
    assert cfg.decap_neighbors_default is False


def test_decap_no_preference_and_absent_section(tmp_path):
    no_pref = CONFIG.read_text().replace(
        'default_cell = "auto"', 'default_cell = "no_preference"', 1).replace(
        "neighbors = false", "neighbors = true", 1)
    p1 = tmp_path / "nopref.toml"
    p1.write_text(no_pref)
    cfg1 = load_config(p1)
    assert cfg1.decap_default_cell == "auto"
    assert cfg1.decap_neighbors_default is True

    stripped = re.sub(
        r"^\[decap\].*?(?=^\[execution\])", "", CONFIG.read_text(),
        count=1, flags=re.MULTILINE | re.DOTALL)
    p2 = tmp_path / "nodecap.toml"
    p2.write_text(stripped)
    cfg2 = load_config(p2)
    assert cfg2.decap_regex == ""
    assert cfg2.decap_count_max == 0


def test_decap_validation_errors(tmp_path):
    bad_min = CONFIG.read_text().replace(
        "[decap.count]\ndefault = 0\nmin = 0",
        "[decap.count]\ndefault = 1\nmin = 1", 1)
    p1 = tmp_path / "bad_count_min.toml"
    p1.write_text(bad_min)
    with pytest.raises(ConfigError, match=r"decap\.count\.min"):
        load_config(p1)

    bad_r = CONFIG.read_text().replace(
        "[decap.pin_ohms]\ndefault = 0.0\nmin = 0.0\nmax = 500.0\nstep = 50.0",
        "[decap.pin_ohms]\ndefault = 0.0\nmin = -50.0\nmax = 500.0\nstep = 50.0", 1)
    p2 = tmp_path / "bad_pin_ohms.toml"
    p2.write_text(bad_r)
    with pytest.raises(ConfigError, match=r"decap\.pin_ohms\.min"):
        load_config(p2)


def test_decap_requires_regex_for_explicit_cell_or_nonzero_max(tmp_path):
    no_rx = re.sub(
        r"(^\[decap\][^\[]*?^regex\s*=\s*)[^\n]+",
        r'\g<1>""',
        CONFIG.read_text(),
        count=1,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert '\nregex = ""\n' in no_rx
    p1 = tmp_path / "bad_decap_cell.toml"
    p1.write_text(
        re.sub(
            r"(\[decap\.count\][^\[]*?max\s*=\s*)\d+", r"\g<1>0",
            no_rx.replace('\ndefault_cell = "auto"', '\ndefault_cell = "sg13cmos5l_decap_4"', 1),
            count=1,
            flags=re.DOTALL,
        )
    )
    with pytest.raises(ConfigError, match=r"decap\.default_cell.*requires decap\.regex"):
        load_config(p1)

    p2 = tmp_path / "bad_decap_max.toml"
    p2.write_text(no_rx)
    with pytest.raises(ConfigError, match=r"decap\.count\.max requires decap\.regex"):
        load_config(p2)


def _with_gui_section(tmp_path, body):
    path = tmp_path / "gui_config.toml"
    path.write_text(_demo_text() + body)
    return path


def test_gui_optimize_column_keys_parse_and_default(tmp_path):
    cfg = load_config(CONFIG)
    assert cfg.optimize_column_order == ()
    assert cfg.optimize_hidden_columns == ()
    path = _with_gui_section(tmp_path, (
        "\n[gui]\n"
        'optimize_column_order = ["delay_late_s", "family"]\n'
        'optimize_hidden_columns = ["sigma_early_s", "area_um2"]\n'
    ))
    loaded = load_config(path)
    assert loaded.optimize_column_order == ("delay_late_s", "family")
    assert loaded.optimize_hidden_columns == ("sigma_early_s", "area_um2")


def test_gui_optimize_column_keys_validation(tmp_path):
    order = _with_gui_section(tmp_path, '\n[gui]\noptimize_column_order = "family"\n')
    with pytest.raises(ConfigError, match=r"gui\.optimize_column_order"):
        load_config(order)
    hidden = tmp_path / "bad_hidden.toml"
    hidden.write_text(_demo_text() + '\n[gui]\noptimize_hidden_columns = [1]\n')
    with pytest.raises(ConfigError, match=r"gui\.optimize_hidden_columns"):
        load_config(hidden)
    table = tmp_path / "bad_gui.toml"
    table.write_text("gui = 3\n\n" + _demo_text())
    with pytest.raises(ConfigError, match=r"gui must be a table"):
        load_config(table)


def test_gui_unknown_optimize_column_ids_warn_once_and_are_dropped(tmp_path, caplog):
    import logging

    path = _with_gui_section(tmp_path, (
        "\n[gui]\n"
        'optimize_column_order = ["bogus", "family", "also_bad"]\n'
        'optimize_hidden_columns = ["sigma_early_s", "bogus"]\n'
    ))
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        cfg = load_config(path)
    assert cfg.optimize_column_order == ("family",)
    assert cfg.optimize_hidden_columns == ("sigma_early_s",)
    warnings = [record for record in caplog.records
                if record.levelno == logging.WARNING and record.name.startswith("longhaul")]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "bogus" in message and "also_bad" in message


def test_gui_column_layout_is_not_part_of_cache_identity(pdk, tmp_path):
    from dataclasses import replace

    from helpers import fake_tech, route

    from longhaul.cache import probe_key, run_settings, technology_revision

    tech = fake_tech(pdk, tmp_path)
    tech.file_hashes = {"/a": "1"}
    r = route(pdk)
    tech.cfg = replace(pdk.cfg, optimize_column_order=(),
                       optimize_hidden_columns=())
    baseline = (run_settings(tech), technology_revision(tech),
                probe_key(tech, r, 2))
    tech.cfg = replace(
        pdk.cfg,
        optimize_column_order=("vth", "delay_late_s", "family"),
        optimize_hidden_columns=("sigma_early_s", "area_um2"),
    )
    assert (run_settings(tech), technology_revision(tech),
            probe_key(tech, r, 2)) == baseline

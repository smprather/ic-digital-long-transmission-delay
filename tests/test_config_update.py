# tests/test_config_update.py
import re
import tomllib
from dataclasses import replace

import pytest
import tomlkit
from conftest import DEMO_CONFIG

from longhaul.config import load_config
from longhaul.config_update import (
    OPTIONS,
    apply_update,
    missing_options,
    updated_line,
    uses_defaults,
)


def _copy_demo(tmp_path, text=None):
    """A demo config copy whose relative assets resolve to the demo's own files."""
    demo_dir = DEMO_CONFIG.parent
    if text is None:
        text = DEMO_CONFIG.read_text()
    path = tmp_path / "demo.toml"
    path.write_text(text)
    for name in ("ihp-sg13cmos5l", "bin"):
        link = tmp_path / name
        if not link.exists():
            link.symlink_to(demo_dir / name, target_is_directory=True)
    return path


def _remove(text, dotted):
    """The config text with one dotted key deleted, formatting kept."""
    doc = tomlkit.parse(text)
    parts = dotted.split(".")
    node = doc
    for part in parts[:-1]:
        node = node[part]
    del node[parts[-1]]
    return tomlkit.dumps(doc)


def _is_subsequence(old_lines, new_lines):
    remaining = iter(new_lines)
    return all(any(line == candidate for candidate in remaining) for line in old_lines)


@pytest.mark.parametrize("option", OPTIONS, ids=lambda option: option.key)
def test_every_option_is_a_parser_default(option, tmp_path):
    without_text = _remove(DEMO_CONFIG.read_text(), option.key)
    without_dir = tmp_path / "without"
    without_dir.mkdir()
    without = _copy_demo(without_dir, without_text)
    path = _copy_demo(tmp_path, without_text)
    before = replace(load_config(without), path=path.resolve())
    missing = missing_options(path)
    assert [o.key for o in missing.options] == [option.key]
    assert missing.writable is True
    apply_update(path, missing.options)
    assert load_config(path) == before
    if option.key != "cells.boundary_regex":
        demo = load_config(DEMO_CONFIG)
        assert load_config(path) == replace(demo, path=path.resolve())


def test_the_demo_config_lacks_no_option():
    assert missing_options(DEMO_CONFIG).options == ()


def test_an_update_keeps_every_other_byte(tmp_path):
    doc = tomlkit.parse(DEMO_CONFIG.read_text())
    del doc["solve"]["probe_window"]
    old = tomlkit.dumps(doc)
    path = _copy_demo(tmp_path, old)
    missing = missing_options(path)
    assert [o.key for o in missing.options] == ["solve.probe_window"]
    apply_update(path, missing.options)
    new = path.read_text()
    data = tomllib.loads(new)
    assert data["solve"]["probe_window"] == 2
    assert _is_subsequence(old.splitlines(), new.splitlines())
    lines = new.splitlines()
    for option in missing.options:
        for comment_line in option.comment.split("\n"):
            assert f"# {comment_line}" in lines


def test_an_update_is_idempotent(tmp_path):
    path = _copy_demo(tmp_path, _remove(DEMO_CONFIG.read_text(), "solve.probe_window"))
    first = missing_options(path)
    apply_update(path, first.options)
    once = path.read_text()
    again = missing_options(path)
    assert again.options == ()
    apply_update(path, again.options)
    assert path.read_text() == once


def test_a_backup_is_kept(tmp_path):
    original = _remove(DEMO_CONFIG.read_text(), "solve.probe_window")
    path = _copy_demo(tmp_path, original)
    apply_update(path, missing_options(path).options)
    backup = path.with_name(path.name + ".bak")
    assert backup.read_text() == original
    assert path.read_text() != original


def test_a_read_only_file_reports_not_writable(tmp_path):
    original = _remove(DEMO_CONFIG.read_text(), "solve.probe_window")
    path = _copy_demo(tmp_path, original)
    path.chmod(0o444)
    try:
        missing = missing_options(path)
        assert missing.writable is False
        with pytest.raises(OSError):
            apply_update(path, missing.options)
        assert path.read_text() == original
        assert not path.with_name(path.name + ".bak").exists()
    finally:
        path.chmod(0o644)


def test_a_read_only_directory_falls_back_to_writing_in_place(tmp_path):
    directory = tmp_path / "cfgdir"
    directory.mkdir()
    demo_dir = DEMO_CONFIG.parent
    for name in ("ihp-sg13cmos5l", "bin"):
        (directory / name).symlink_to(demo_dir / name, target_is_directory=True)
    path = directory / "demo.toml"
    path.write_text(_remove(DEMO_CONFIG.read_text(), "solve.probe_window"))
    directory.chmod(0o555)
    try:
        missing = missing_options(path)
        assert missing.writable is True
        apply_update(path, missing.options)
        assert tomllib.loads(path.read_text())["solve"]["probe_window"] == 2
        assert load_config(path).probe_window == 2
    finally:
        directory.chmod(0o755)


def test_a_dotted_subtable_is_not_duplicated(tmp_path):
    text = DEMO_CONFIG.read_text()
    old_header = "[measure.ir_drop]\nwindow_start_pct = 10.0\nwindow_end_pct = 75.0\n"
    assert old_header in text
    dotted = text.replace(old_header, "").replace(
        "delay_target_swing_pct = 50.0\n",
        "delay_target_swing_pct = 50.0\nir_drop.x = 1\n", 1)
    path = _copy_demo(tmp_path, dotted)
    missing = missing_options(path)
    assert [o.key for o in missing.options] == [
        "measure.ir_drop.window_start_pct", "measure.ir_drop.window_end_pct"]
    apply_update(path, missing.options)
    new = path.read_text()
    data = tomllib.loads(new)
    assert data["measure"]["ir_drop"] == {
        "x": 1, "window_start_pct": 10.0, "window_end_pct": 75.0}
    loaded = load_config(path)
    assert (loaded.ir_window_start_pct, loaded.ir_window_end_pct) == (10.0, 75.0)


def test_feature_tables_are_never_added(tmp_path):
    path = _copy_demo(tmp_path, _remove(DEMO_CONFIG.read_text(), "solve.probe_window"))
    missing = missing_options(path)
    assert [o.key for o in missing.options] == ["solve.probe_window"]
    excluded = ("execution.lsf", "spice.lpe", "side_routes", "experimental", "variation")
    assert not any(o.key.startswith(excluded) for o in OPTIONS)
    apply_update(path, missing.options)
    new = path.read_text()
    assert "[execution.lsf]" not in new
    data = tomllib.loads(new)
    assert "lsf" not in data.get("execution", {})


def test_an_out_of_order_subtable_keeps_its_header(tmp_path):
    text = DEMO_CONFIG.read_text()
    block = "[measure.ir_drop]\nwindow_start_pct = 10.0\nwindow_end_pct = 75.0\n"
    assert block in text
    moved = text.replace(block, "")
    moved += "\n[measure.ir_drop]\nwindow_end_pct = 75.0\n"
    path = _copy_demo(tmp_path, moved)
    missing = missing_options(path)
    assert [o.key for o in missing.options] == ["measure.ir_drop.window_start_pct"]
    apply_update(path, missing.options)
    new = path.read_text()
    data = tomllib.loads(new)
    assert data["measure"]["ir_drop"] == {
        "window_end_pct": 75.0, "window_start_pct": 10.0}
    assert load_config(path).ir_window_start_pct == 10.0
    assert new.count("[measure.ir_drop]") == 1


def test_uses_defaults_and_updated_line_name_the_defaults(tmp_path):
    path = _copy_demo(tmp_path, _remove(DEMO_CONFIG.read_text(), "solve.probe_window"))
    missing = missing_options(path)
    text = uses_defaults(missing)
    assert str(path) in text and "was not updated" in text
    assert "this run uses `solve.probe_window = 2`" in text
    updated = updated_line(missing)
    assert "added 1 new option(s)" in updated
    assert f"{path.name}.bak" in updated


def test_the_removed_prompt_option_is_never_offered(tmp_path):
    path = _copy_demo(tmp_path)
    assert all(o.key != "config.prompt_before_overwrite" for o in OPTIONS)
    assert all(o.key != "config.prompt_before_overwrite"
               for o in missing_options(path).options)
    assert all(o.key != "solve.scan_start" for o in OPTIONS)


def test_check_update_deletes_the_removed_scan_start_line(tmp_path, capsys):
    from longhaul.config_update import (
        obsolete_options,
        report_config_cli,
        update_config_cli,
    )

    demo = DEMO_CONFIG.read_text()
    assert "scan_start" not in demo
    text = demo.replace("[solve]\n", '[solve]\nscan_start = "one"\n', 1)
    path = _copy_demo(tmp_path, text)
    assert obsolete_options(path) == (
        ("solve.scan_start", "the stage search has one algorithm"),)
    report_config_cli(path)
    err = capsys.readouterr().err
    assert "solve.scan_start is no longer used" in err
    assert f"longhaul check --config {path} --update" in err
    assert path.read_text() == text  # reporting never writes
    update_config_cli(path)
    out = capsys.readouterr().out
    assert "solve.scan_start" in out and "no-longer-used" in out
    assert "scan_start" not in path.read_text()
    assert load_config(path) == replace(load_config(DEMO_CONFIG), path=path.resolve())
    assert path.with_name(path.name + ".bak").read_text() == text
    assert obsolete_options(path) == ()


def test_a_run_reports_and_never_deletes_a_no_longer_used_key(tmp_path, capsys,
                                                              _no_config_update):
    from longhaul.config_update import obsolete_options

    text = DEMO_CONFIG.read_text().replace(
        "[solve]\n", '[solve]\nscan_start = "one"\n', 1)
    path = _copy_demo(tmp_path, text)
    _no_config_update.cli(path)
    err = capsys.readouterr().err
    assert "solve.scan_start" in err and "no longer used" in err
    assert f"longhaul check --config {path} --update" in err
    assert path.read_text() == text
    assert obsolete_options(path)


def test_an_added_key_goes_after_the_last_key_not_into_the_next_header_comment():
    from longhaul.config_update import _updated_text

    by_key = {option.key: option for option in OPTIONS}
    text = (
        "[solve]\n"
        "# The transient step.\n"
        "tran_step = \"auto\"\n"
        "tran_step_scale = 1.0\n"
        "\n"
        "# Introduces [measure].\n"
        "[measure]\n"
        "delay_target_swing_pct = 50.0\n"
        "\n"
        "[rc]\n"
        "magic_style = \"ngspice\"\n"
        "\n"
        "# Introduces the layer map.\n"
        "[rc.magic_layers]\n"
        "Metal1 = \"metal1\"\n")
    new = _updated_text(text, [by_key["solve.probe_window"],
                               by_key["rc.backend"]])

    def block(key: str, value: str) -> str:
        comment = "".join(f"# {line}\n" for line in by_key[key].comment.split("\n"))
        return f"\n{comment}{key.rsplit('.', 1)[1]} = {value}\n"

    assert new == (
        "[solve]\n"
        "# The transient step.\n"
        "tran_step = \"auto\"\n"
        "tran_step_scale = 1.0\n"
        + block("solve.probe_window", "2")
        + "\n"
        "# Introduces [measure].\n"
        "[measure]\n"
        "delay_target_swing_pct = 50.0\n"
        "\n"
        "[rc]\n"
        "magic_style = \"ngspice\"\n"
        + block("rc.backend", '"magic"')
        + "\n"
        "# Introduces the layer map.\n"
        "[rc.magic_layers]\n"
        "Metal1 = \"metal1\"\n")
    assert tomllib.loads(new)["rc"]["magic_layers"] == {"Metal1": "metal1"}


def test_gui_config_write_validates_and_preserves_a_symlink(tmp_path, monkeypatch):
    from longhaul.config_update import update_mesh

    config = _copy_demo(tmp_path)
    alias = tmp_path / "alias.toml"
    alias.symlink_to(config)

    def readonly_directory(*args, **kwargs):
        raise PermissionError("read-only directory")

    monkeypatch.setattr("longhaul.config_update.tempfile.mkstemp", readonly_directory)
    update_mesh(alias, 4.0)
    assert alias.is_symlink()
    assert load_config(config).mesh == 4.0


def test_default_writer_preserves_dotted_and_inline_tables():
    from longhaul.config_update import Option, _updated_text

    text = '[spice]\nlpe.prebuilt = ["cells"]\n[measure]\nir_drop = { window_start_pct = 10 }\n'
    updated = _updated_text(text, [
        Option("spice.lpe.reduce.test", True, "Nested reducer setting."),
        Option("measure.ir_drop.window_end_pct", 90, "Inline measurement setting."),
    ])
    parsed = tomllib.loads(updated)
    assert parsed["spice"]["lpe"] == {"prebuilt": ["cells"], "reduce": {"test": True}}
    assert parsed["measure"]["ir_drop"] == {"window_start_pct": 10, "window_end_pct": 90}


def test_update_reduce_settings_writes_and_validates_the_search_keys(tmp_path):
    from conftest import CONFIG

    from longhaul.config_update import update_reduce_settings
    from longhaul.errors import ConfigError

    demo_dir = CONFIG.parent
    (tmp_path / "ihp-sg13cmos5l").symlink_to(demo_dir / "ihp-sg13cmos5l")
    copy = tmp_path / "demo.toml"
    copy.write_text(CONFIG.read_text())

    update_reduce_settings(
        copy, algorithm="ideal-cell", tau=1e-14, max_fill=6, r_threshold=0.0,
        short_body_to_rail=True, stimulus_ramp_ns=0.04,
        max_tran_range_ns=(0.1, 1.5), deck_timeout_min=2.5)
    loaded = load_config(copy)
    assert (loaded.stimulus_ramp_ns, loaded.max_tran_range_ns) == (0.04, (0.1, 1.5))
    assert loaded.deck_timeout_min == 2.5
    assert "[solve]" in copy.read_text()

    before = copy.read_text()
    with pytest.raises(ConfigError, match=r"spice\.deck_timeout_min"):
        update_reduce_settings(
            copy, algorithm="ideal-cell", tau=1e-14, max_fill=6,
            r_threshold=0.0, short_body_to_rail=True, deck_timeout_min=-1.0)
    with pytest.raises(ConfigError, match=r"solve\.stimulus_ramp_ns"):
        update_reduce_settings(
            copy, algorithm="ideal-cell", tau=1e-14, max_fill=6,
            r_threshold=0.0, short_body_to_rail=True, stimulus_ramp_ns=0.0)
    with pytest.raises(ConfigError, match=r"solve\.max_tran_range_ns"):
        update_reduce_settings(
            copy, algorithm="ideal-cell", tau=1e-14, max_fill=6,
            r_threshold=0.0, short_body_to_rail=True, max_tran_range_ns=(2.0, 0.1))
    with pytest.raises(ConfigError, match=r"solve\.max_tran_range_ns"):
        update_reduce_settings(
            copy, algorithm="ideal-cell", tau=1e-14, max_fill=6,
            r_threshold=0.0, short_body_to_rail=True, max_tran_range_ns=())
    assert copy.read_text() == before


def test_update_reduce_settings_preserves_comments_and_validates(tmp_path):
    from conftest import CONFIG
    from longhaul.config_update import update_reduce_settings
    from longhaul.errors import ConfigError

    demo_dir = CONFIG.parent
    (tmp_path / "ihp-sg13cmos5l").symlink_to(demo_dir / "ihp-sg13cmos5l")
    copy = tmp_path / "demo.toml"
    copy.write_text(CONFIG.read_text())

    update_reduce_settings(
        copy,
        algorithm="ticer",
        tau=1e-13,
        max_fill=4,
        r_threshold=25.0,
        short_body_to_rail=False,
        merge_options={"merge_devices": False},
    )
    updated_text = copy.read_text()
    assert "# The vendored netlists are full-accuracy extractions" in updated_text
    assert copy.with_name("demo.toml.bak").read_text() == CONFIG.read_text()
    loaded = load_config(copy)
    assert loaded.reduce_algorithm == "ticer"
    assert loaded.reduce_tau == 1e-13
    assert loaded.reduce_max_fill == 4
    assert loaded.reduce_r_threshold == 25.0
    assert loaded.reduce_short_body_to_rail is False
    assert loaded.reduce_merge_devices is False

    before = copy.read_text()
    with pytest.raises(ConfigError, match="spice.lpe.reduce.tau"):
        update_reduce_settings(
            copy,
            algorithm="ticer",
            tau=-1.0,
            max_fill=4,
            r_threshold=0.0,
            short_body_to_rail=True,
        )
    assert copy.read_text() == before


def test_update_reduce_and_mesh_edge_cases(tmp_path):
    from conftest import CONFIG
    from longhaul.config_update import update_mesh, update_reduce_settings
    from longhaul.errors import ConfigError

    demo_dir = CONFIG.parent
    (tmp_path / "ihp-sg13cmos5l").symlink_to(demo_dir / "ihp-sg13cmos5l")

    # Creating a missing [spice.lpe.reduce] table and preserving trailing comments.
    copy = tmp_path / "demo.toml"
    raw = CONFIG.read_text()
    # Replace [spice.lpe.reduce] with a trailing comment before [[spice.models]].
    patched = re.sub(
        r"^\[spice\.lpe\.reduce\].*?(?=^\[\[spice\.models\]\])",
        "# Models follow.\n",
        raw,
        count=1,
        flags=re.MULTILINE | re.DOTALL,
    )
    copy.write_text(patched)
    update_reduce_settings(
        copy,
        algorithm="none",
        tau=1e-12,
        max_fill=8,
        r_threshold=0.0,
        short_body_to_rail=True,
    )
    assert "binary" not in tomllib.loads(copy.read_text())["spice"]["lpe"]["reduce"]

    # Trailing section comment stays directly above [wire], not above inserted keys.
    text_mesh = copy.read_text()
    text_mesh = re.sub(r"^mesh\s*=.*\n", "", text_mesh, flags=re.MULTILINE)
    text_mesh = text_mesh.replace("[wire]", "# Wire comment\n[wire]", 1)
    copy.write_text(text_mesh)
    update_mesh(copy, 5.0)
    after_mesh = copy.read_text()
    assert after_mesh.index("mesh = 5") < after_mesh.index("# Wire comment\n[wire]")

    # InlineTable ancestor ([spice.lpe] as inline table under [spice]) succeeds instead of ValueError.
    inline_cfg = tmp_path / "inline.toml"
    inline_text = re.sub(
        r"^\[spice\.lpe\].*?(?=^\[\[spice\.models\]\])",
        'lpe = { gds = "ihp-sg13cmos5l/lpe/cells.gds" }\n',
        raw,
        count=1,
        flags=re.MULTILINE | re.DOTALL,
    )
    inline_cfg.write_text(inline_text)
    assert tomllib.loads(inline_cfg.read_text())["spice"]["lpe"] == {"gds": "ihp-sg13cmos5l/lpe/cells.gds"}
    update_reduce_settings(
        inline_cfg, algorithm="none", tau=1e-12, max_fill=8,
        r_threshold=0.0, short_body_to_rail=True,
    )
    assert tomllib.loads(inline_cfg.read_text())["spice"]["lpe"]["reduce"]["algorithm"] == "none"

    # Scalar type validation on update_reduce_settings + malformed TOML -> ConfigError.
    with pytest.raises(ConfigError, match="max_fill"):
        update_reduce_settings(
            copy, algorithm="ticer", tau=1e-12, max_fill=True,
            r_threshold=0.0, short_body_to_rail=True)
    with pytest.raises(ConfigError, match="short_body_to_rail"):
        update_reduce_settings(
            copy, algorithm="ticer", tau=1e-12, max_fill=8,
            r_threshold=0.0, short_body_to_rail="false")  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="merge_devices"):
        update_reduce_settings(
            copy, algorithm="ticer", tau=1e-12, max_fill=8,
            r_threshold=0.0, short_body_to_rail=True,
            merge_options={"merge_devices": "false"})

    bad_toml = tmp_path / "broken.toml"
    bad_toml.write_text("not = [valid toml\n")
    with pytest.raises(ConfigError, match="cannot parse"):
        update_mesh(bad_toml, 4.0)
    with pytest.raises(ConfigError, match=r"path\.mesh"):
        update_mesh(copy, 0.0)


def test_pi_per_span_is_reported_and_check_update_migrates_it_to_mesh_auto(
        tmp_path, capsys):
    from helpers import _demo_text

    from longhaul.config_update import (
        obsolete_options,
        report_config_cli,
        update_config_cli,
    )

    text = _demo_text().replace('mesh = "auto"\n', "pi_per_span = 8\n", 1)
    # Also drop the new keys so check --update writes them in scalar form.
    text = text.replace("mesh_rc_fraction = 0.01\n", "", 1)
    text = text.replace("tran_step_divisor = 20.0\n", "", 1)
    path = _copy_demo(tmp_path, text)
    assert obsolete_options(path) == (
        ("path.pi_per_span", "the wire mesh is set by path.mesh"),)
    report_config_cli(path)
    err = capsys.readouterr().err
    assert "path.pi_per_span is no longer used" in err
    assert "path.mesh = \"auto\"" in err
    assert "path.mesh_rc_fraction = 0.01" in err
    assert "solve.tran_step_divisor = 20.0" in err
    assert f"longhaul check --config {path} --update" in err
    assert path.read_text() == text  # reporting never writes
    update_config_cli(path)
    out = capsys.readouterr().out
    assert "path.pi_per_span" in out and "no-longer-used" in out
    new = path.read_text()
    assert "pi_per_span" not in new
    data = tomllib.loads(new)
    assert data["path"]["mesh"] == "auto"
    assert data["path"]["mesh_rc_fraction"] == 0.01
    assert data["solve"]["tran_step_divisor"] == 20.0
    assert load_config(path) == replace(load_config(DEMO_CONFIG), path=path.resolve())
    assert path.with_name(path.name + ".bak").read_text() == text
    assert obsolete_options(path) == ()


def test_update_reduce_settings_writes_pilot_idle_min(tmp_path):
    from conftest import CONFIG
    from longhaul.config import LsfSettings
    from longhaul.config_update import update_reduce_settings

    demo_dir = CONFIG.parent
    (tmp_path / "ihp-sg13cmos5l").symlink_to(demo_dir / "ihp-sg13cmos5l")
    copy = tmp_path / "demo.toml"
    copy.write_text(CONFIG.read_text())
    update_reduce_settings(
        copy, algorithm="ideal-cell", tau=1e-14, max_fill=6, r_threshold=0.0,
        short_body_to_rail=True,
        execution_lsf=LsfSettings(
            enabled=True, queue="batch", project=None, max_jobs=4,
            memory_mb=256, timeout_s=60.0, pilot_idle_min=2.5))
    loaded = load_config(copy)
    assert loaded.execution_lsf is not None
    assert loaded.execution_lsf.pilot_idle_min == 2.5
    update_reduce_settings(
        copy, algorithm="ideal-cell", tau=1e-14, max_fill=6, r_threshold=0.0,
        short_body_to_rail=True,
        execution_lsf=LsfSettings(
            enabled=True, queue="batch", project=None, max_jobs=4,
            memory_mb=256, timeout_s=60.0, pilot_idle_min=0.0))
    loaded = load_config(copy)
    assert loaded.execution_lsf is not None
    assert loaded.execution_lsf.pilot_idle_min == 0.0


def test_update_reduce_settings_writes_pilot_tcp_keys(tmp_path):
    from conftest import CONFIG
    from longhaul.config import LsfSettings
    from longhaul.config_update import update_reduce_settings

    demo_dir = CONFIG.parent
    (tmp_path / "ihp-sg13cmos5l").symlink_to(demo_dir / "ihp-sg13cmos5l")
    copy = tmp_path / "demo.toml"
    copy.write_text(CONFIG.read_text())
    update_reduce_settings(
        copy, algorithm="ideal-cell", tau=1e-14, max_fill=6, r_threshold=0.0,
        short_body_to_rail=True,
        execution_lsf=LsfSettings(
            enabled=True, queue="batch", project=None, max_jobs=4,
            memory_mb=256, timeout_s=60.0, pilot_host="submit.example.com",
            pilot_port=4567, pilot_pending_limit_min=15.0))
    loaded = load_config(copy)
    assert loaded.execution_lsf is not None
    assert loaded.execution_lsf.pilot_host == "submit.example.com"
    assert loaded.execution_lsf.pilot_port == 4567
    assert loaded.execution_lsf.pilot_pending_limit_min == 15.0
    text = copy.read_text()
    assert "pilot_host" in text and "pilot_port" in text
    assert "pilot_pending_limit_min" in text


@pytest.mark.parametrize("existing, expected", [
    ((), "demo.toml.bak"),
    ((".bak",), "demo.toml.bak.1"),
    ((".bak", ".bak.1"), "demo.toml.bak.2"),
])
def test_config_backups_are_numbered_and_never_overwrite(
        tmp_path, capsys, existing, expected):
    from longhaul.config_update import update_config_cli

    original = _remove(DEMO_CONFIG.read_text(), "solve.probe_window")
    path = _copy_demo(tmp_path, original)
    kept = {}
    for suffix in existing:
        backup = path.with_name(path.name + suffix)
        backup.write_text(f"keep {suffix}\n", encoding="utf-8")
        kept[backup] = backup.read_text(encoding="utf-8")
    update_config_cli(path)
    written = path.with_name(expected)
    assert written.read_text(encoding="utf-8") == original
    for backup, text in kept.items():
        assert backup.read_text(encoding="utf-8") == text
    assert f"(backup {expected})" in capsys.readouterr().out


def _old_problem_text(*, sides: bool = False) -> str:
    text = (
        '[optimize]\nname = "old"\n'
        "# keep this comment\njobs = 2\n"
        "# old budget comment\nbudget_sims = 400\n"
        "# old optimize tol comment\ntol = 0.05\n"
        "# old optimize restarts comment\nrestarts = 3\n\n"
        "[objective]\ndelay = 1.0\n\n"
        "[lock]\nlength_um = 5000.0\nmax_tran_ns = 0.5\n\n"
        "[free]\ndrive = [4]\n\n"
        "[search]\nseed_max = 8\n"
        "# old search tol comment\ntol = 0.05\n"
        "# old search restarts comment\nrestarts = 3\n")
    if sides:
        text += (
            "\n[sides]\nperiod_ns = 5.0\n"
            'left = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
            'right = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n')
    return text


def test_check_update_drops_every_obsolete_study_key_with_comments(
        tmp_path, caplog):
    import logging

    from longhaul.config_update import check_study_file
    from longhaul.optimize_spec import load_problem

    path = tmp_path / "opt.toml"
    original = _old_problem_text()
    path.write_text(original, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        load_problem(path)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING]
    assert len(warnings) == 3
    assert all(w.endswith(f"; run longhaul check --update --opt {path} to remove it")
               for w in warnings)
    result = check_study_file(path, "optimize", update=True)
    assert result == (
        "dropped no-longer-used option(s): optimize.budget_sims, optimize.tol, "
        "optimize.restarts, search.tol, search.restarts (backup opt.toml.bak)")
    new = path.read_text(encoding="utf-8")
    assert path.with_name("opt.toml.bak").read_text(encoding="utf-8") == original
    assert "# keep this comment" in new and "jobs = 2" in new
    assert "seed_max = 8" in new
    for gone in ("budget_sims", "tol =", "restarts =", "# old budget comment",
                 "# old optimize tol comment", "# old optimize restarts comment",
                 "# old search tol comment", "# old search restarts comment"):
        assert gone not in new
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        load_problem(path)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("entry", [
    ("optimize", "budget_sims"),
    ("optimize", "tol"),
    ("optimize", "restarts"),
    ("search", "tol"),
    ("search", "restarts"),
], ids=lambda item: f"{item[0]}.{item[1]}")
def test_each_obsolete_study_key_is_removed_with_its_comment(tmp_path, entry):
    from longhaul.config_update import check_study_file

    table, leaf = entry
    base = (
        '[optimize]\nname = "old"\n# keep me\njobs = 2\n'
        "[objective]\ndelay = 1.0\n\n"
        "[lock]\nmax_tran_ns = 0.5\n\n"
        "[free]\n\n[search]\nseed_max = 8\n")
    if table == "optimize":
        text = base.replace("jobs = 2\n",
                            f"jobs = 2\n# remove me\n{leaf} = 1\n")
    else:
        text = base.replace("seed_max = 8\n",
                            f"seed_max = 8\n# remove me\n{leaf} = 1\n")
    path = tmp_path / "opt.toml"
    path.write_text(text, encoding="utf-8")
    result = check_study_file(path, "optimize", update=True)
    assert result is not None
    assert "dropped no-longer-used option(s): " + f"{table}.{leaf}" in result
    new = path.read_text(encoding="utf-8")
    assert "# keep me" in new and "jobs = 2" in new and "seed_max = 8" in new
    assert "# remove me" not in new and f"{leaf} =" not in new


def test_study_backups_are_numbered_and_the_message_names_the_written_file(
        tmp_path):
    from longhaul.config_update import check_study_file

    path = tmp_path / "opt.toml"
    original = _old_problem_text(sides=True)
    path.write_text(original, encoding="utf-8")
    for suffix, text in ((".bak", "hand kept\n"), (".bak.1", "older backup\n")):
        path.with_name(path.name + suffix).write_text(text, encoding="utf-8")
    result = check_study_file(path, "optimize", update=True)
    assert result is not None
    assert "rewrote old [sides] left/right form" in result
    assert "dropped no-longer-used option(s): " in result
    assert "(backup opt.toml.bak.2)" in result
    assert path.with_name("opt.toml.bak").read_text(encoding="utf-8") == "hand kept\n"
    assert path.with_name("opt.toml.bak.1").read_text(encoding="utf-8") == "older backup\n"
    assert path.with_name("opt.toml.bak.2").read_text(encoding="utf-8") == original


def test_study_backup_uses_dot_bak_when_free(tmp_path):
    from longhaul.config_update import check_study_file

    path = tmp_path / "opt.toml"
    original = _old_problem_text()
    path.write_text(original, encoding="utf-8")
    result = check_study_file(path, "optimize", update=True)
    assert result is not None
    assert "(backup opt.toml.bak)" in result
    assert path.with_name("opt.toml.bak").read_text(encoding="utf-8") == original


def test_check_update_drops_unknown_gui_column_ids(tmp_path):
    from helpers import _demo_text, demo_config_copy

    from longhaul.config_update import update_config_cli

    text = _demo_text() + (
        "\n[gui]\n"
        'optimize_column_order = ["family", "bogus", "delay_late_s"]\n'
        'optimize_hidden_columns = ["sigma_early_s", "gone"]\n'
    )
    path = demo_config_copy(tmp_path, text)
    update_config_cli(path)
    data = tomllib.loads(path.read_text())
    assert data["gui"]["optimize_column_order"] == ["family", "delay_late_s"]
    assert data["gui"]["optimize_hidden_columns"] == ["sigma_early_s"]
    assert "bogus" not in path.read_text() and "gone" not in path.read_text()
    assert path.with_name(path.name + ".bak").read_text() == text
    assert load_config(path).optimize_hidden_columns == ("sigma_early_s",)

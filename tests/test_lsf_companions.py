"""Staging of library companion sidecars (issue #25, tasks 1-2).

A followed model file may name sidecars relative to itself through TMI/age
options (``tmiInput``, ``tmipath``, ...). Staging must bring files along as
copies and directories along as symlinks, at the same relative place beside
the staged copy, and must never write through a link into the source tree.
"""

import hashlib
import logging
from pathlib import Path


def _digests(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def _staged(staging: Path, source: Path) -> Path:
    return staging / str(source).lstrip("/")


def test_companion_file_is_copied_beside_the_staged_model(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (pdk / "tmi.cfg").write_text("tmi config\n")
    model = pdk / "models.scs"
    model.write_text(".option tmiInput='tmi.cfg'\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_cfg = _staged(staging, pdk / "tmi.cfg")
    assert staged_cfg.is_file()
    assert not staged_cfg.is_symlink()
    assert staged_cfg.read_text() == "tmi config\n"
    assert _staged(staging, model).is_file()


def test_companion_directory_is_symlinked_beside_the_staged_model(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    conf = pdk / "confdir"
    conf.mkdir(parents=True)
    (conf / "data.txt").write_text("data\n")
    model = pdk / "models.scs"
    model.write_text('.option tmipath="confdir"\n')
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_conf = _staged(staging, conf)
    assert staged_conf.is_symlink()
    assert staged_conf.resolve() == conf.resolve()
    assert (staged_conf / "data.txt").read_text() == "data\n"


def test_every_companion_key_spelling_is_staged(tmp_path):
    """All spellings, any case, quoted or bare, anywhere in the file."""
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    spellings = [
        "tmiInput='tmiinput.cfg'",
        'tmipath="tmipath.cfg"',
        "etmiUsrInput=etmiusrinput.cfg",
        "tmi_cfg='tmi_cfg.cfg'",
        'tmicfg="tmicfg.cfg"',
        "AGEPATH='agepath.cfg'",
    ]
    for spelling in spellings:
        name = spelling.split("=")[1].strip("'\"")
        (pdk / name).write_text(f"{name}\n")
    model = pdk / "models.scs"
    model.write_text(
        ".option " + " ".join(spellings) + "\n"
        "options TMIINPUT='spectre.cfg'\n")
    (pdk / "spectre.cfg").write_text("spectre\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    for spelling in spellings:
        name = spelling.split("=")[1].strip("'\"")
        staged = _staged(staging, pdk / name)
        assert staged.is_file() and not staged.is_symlink(), name
        assert staged.read_text() == f"{name}\n"
    assert _staged(staging, pdk / "spectre.cfg").is_file()


def test_companion_named_on_an_instance_line_is_staged(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    aged = pdk / "agedir"
    aged.mkdir(parents=True)
    (aged / "age.txt").write_text("age\n")
    model = pdk / "models.scs"
    model.write_text("X1 a b cell tmi_opts options agePath=agedir\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged = _staged(staging, aged)
    assert staged.is_symlink()
    assert staged.resolve() == aged.resolve()


def test_absolute_companion_value_is_left_alone(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    elsewhere = tmp_path / "elsewhere.cfg"
    elsewhere.write_text("elsewhere\n")
    model = pdk / "models.scs"
    model.write_text(f".option tmiInput='{elsewhere}'\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    assert _staged(staging, model).is_file()
    assert not _staged(staging, elsewhere).exists()


def test_missing_companion_is_a_warning_not_a_failure(tmp_path, caplog):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    model = pdk / "models.scs"
    model.write_text(".option tmiInput='no-such.cfg'\n")
    staging = tmp_path / "staging"

    with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
        stage_inputs(f".lib {model} mos_tt\n", staging)

    assert _staged(staging, model).is_file()
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING]
    assert any("no-such.cfg" in message for message in warnings)


def test_include_into_a_linked_companion_directory_leaves_the_source_untouched(tmp_path):
    """A .include reaching into a symlinked companion dir must not write through it.

    The deck stages the model naming the companion directory first (which
    symlinks it under staging), then a model that includes a file inside
    that directory. That file is referenced in place (never copied through
    the link), the link stays, and every source file stays byte-identical.
    """
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    comp = pdk / "compdir"
    comp.mkdir(parents=True)
    (comp / "nested.inc").write_text("* nested\n")
    (comp / "shared.inc").write_text(".include nested.inc\n")
    first = pdk / "first.scs"
    first.write_text(".option tmipath='compdir'\n")
    second = pdk / "second.scs"
    second.write_text(".include compdir/shared.inc\n")
    staging = tmp_path / "staging"
    before = _digests(pdk)

    stage_inputs(f".lib {first} A\n.lib {second} B\n", staging)

    assert _digests(pdk) == before
    assert _staged(staging, comp).is_symlink()
    assert f"{comp / 'shared.inc'}" in _staged(staging, second).read_text()
    assert not _staged(staging, comp / "shared.inc").is_symlink()
    assert (comp / "shared.inc").read_text() == ".include nested.inc\n"


def test_staging_replaces_a_premade_link_at_the_target_path(tmp_path):
    """Task 2: a link to the source at the target path is replaced, not followed."""
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    extra = pdk / "extra.inc"
    extra.write_text("* extra\n")
    model = pdk / "models.scs"
    model.write_text(".include extra.inc\n")
    staging = tmp_path / "staging"
    staged_model = _staged(staging, model)
    staged_model.parent.mkdir(parents=True)
    staged_model.symlink_to(model)
    before = _digests(pdk)

    stage_inputs(f".lib {model} mos_tt\n", staging)

    assert _digests(pdk) == before
    assert staged_model.is_file() and not staged_model.is_symlink()
    assert f".include {_staged(staging, extra)}" in staged_model.read_text()
    assert model.read_text() == ".include extra.inc\n"


def test_copy_into_place_replaces_links_files_and_directories(tmp_path):
    from longhaul.lsf import _copy_into_place

    source = tmp_path / "source.txt"
    source.write_text("fresh\n")

    linked = tmp_path / "linked.txt"
    linked.symlink_to(source)
    _copy_into_place(source, linked)
    assert linked.is_file() and not linked.is_symlink()
    assert linked.read_text() == "fresh\n"

    existing = tmp_path / "existing.txt"
    existing.write_text("stale\n")
    _copy_into_place(source, existing)
    assert existing.read_text() == "fresh\n"

    directory = tmp_path / "adir"
    directory.mkdir()
    (directory / "inner.txt").write_text("inner\n")
    _copy_into_place(source, directory)
    assert directory.is_file()
    assert directory.read_text() == "fresh\n"
    assert source.read_text() == "fresh\n"

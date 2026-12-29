from __future__ import annotations

import gzip
import json
import os
from typing import Any
from pathlib import Path

import pytest
from click.testing import CliRunner

import spice_tools as spice
from spice_tools.cli import main


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def names(data):
    return {Path(item["path"]).name for item in data["files"]}


def test_whole_stack_and_opaque_vector(tmp_path):
    deck = put(
        tmp_path / "top.scs",
        """simulator lang=spectre
include "sub/driver.scs"
include "sub/driver.scs" // repeated
vec_include "wave.vec"
""",
    )
    put(
        tmp_path / "sub/driver.scs",
        """subckt Driver (a y)
include "../model.scs"
ends Driver
""",
    )
    model = put(tmp_path / "model.scs", "model nch mos1 type=n\n")
    vec = tmp_path / "wave.vec"
    vec.write_bytes(b'\x00\xff\ninclude "should never open.scs"\n')
    manifest = spice.fingerprint_manifest(deck)
    assert manifest["fingerprint"] == spice.fingerprint(deck)
    assert len(manifest["files"]) == 4
    assert names(manifest) == {"top.scs", "driver.scs", "model.scs", "wave.vec"}
    assert manifest["references"][-1]["kind"] == "leaf"
    assert manifest["files"][0]["digest"].startswith("blake3:")
    assert (
        next(f for f in manifest["files"] if f["path"] == str(deck))["digest"]
        == spice.parse(deck).digest
    )
    before = spice.fingerprint(deck)
    put(model, "model nch mos1 type=p\n")
    after = spice.fingerprint(deck)
    assert before != after
    vec.write_bytes(b"\xff\x00")
    assert after != spice.fingerprint(deck)


def test_mode_guarantees_and_persistent_cache(tmp_path, monkeypatch):
    deck = put(tmp_path / "top.sp", "deck\n.include 'm.sp'\n")
    model = put(tmp_path / "m.sp", ".param w=10\n")
    db = tmp_path / "spice.db"
    cold = spice.fingerprint(deck, mode="metadata", cache=db)
    full = spice.fingerprint(deck)
    assert cold != full
    assert cold == spice.fingerprint(deck, mode="metadata")
    import importlib

    fp = importlib.import_module("spice_tools.fingerprint")
    fp._recent.clear()
    with monkeypatch.context() as patch:
        patch.setattr(fp, "_read", lambda *args: pytest.fail("unexpected warm read"))
        assert cold == spice.fingerprint(deck, mode="metadata", cache=db)
    timestamp = model.stat().st_mtime_ns
    put(model, ".param w=11\n")
    os.utime(model, ns=(timestamp, timestamp))
    assert cold == spice.fingerprint(deck, mode="metadata", cache=db)
    updated = spice.fingerprint(deck)
    assert full != updated
    os.utime(model, ns=(timestamp, timestamp + 10**9))
    assert updated == spice.fingerprint(deck)
    assert cold != spice.fingerprint(deck, mode="metadata", cache=db)
    put(model, '.include "deep.sp"\n')
    put(tmp_path / "deep.sp", ".param c=1f\n")
    assert "deep.sp" in names(
        spice.fingerprint_manifest(deck, mode="metadata", cache=db)
    )


@pytest.mark.parametrize("mode", ["checksum", "metadata"])
def test_search_order_corner_and_environment(tmp_path, mode):
    root = put(
        tmp_path / "main.scs",
        """include "${PDK}/lib.scs" section=tt
include "analog.scs"
""",
    )
    put(
        tmp_path / "pdk/lib.scs",
        """library Cells
section tt
include "typical.scs"
endsection tt
section ss
include "missing.scs"
endsection ss
endlibrary Cells
""",
    )
    put(tmp_path / "pdk/typical.scs", "parameters speed=1\n")
    put(tmp_path / "last/analog.scs", "")
    command = spice.parse_command(
        [
            "spectre",
            str(root),
            "-I",
            str(tmp_path / "first"),
            "-I",
            str(tmp_path / "last"),
            "+aps",
        ]
    )
    environment = {"PDK": "pdk", "IGNORED": "1"}
    opts: dict[str, Any] = dict(command=command, env=environment, mode=mode)
    first = spice.fingerprint_manifest(root, **opts)
    assert names(first) == {"main.scs", "analog.scs", "lib.scs", "typical.scs"}
    assert first["references"][1]["section"] == "tt"
    assert list(first["environment"]) == ["PDK"]
    assert first["profile"] == command.profile
    assert spice.fingerprint(root, **opts) == first["fingerprint"]
    environment["IGNORED"] = "2"
    assert spice.fingerprint(root, **opts) == first["fingerprint"]
    assert spice.fingerprint(root, env_vars=["IGNORED"], **opts) != first["fingerprint"]
    put(tmp_path / "first/analog.scs", "")
    shadow = spice.fingerprint(root, **opts)
    assert shadow != first["fingerprint"]
    environment["PDK"] = "./pdk"
    assert spice.fingerprint(root, **opts) != shadow
    with pytest.raises(spice.FingerprintError, match="unset.*PDK"):
        spice.fingerprint(root, env={}, command=command)
    put(root, 'include "pdk/lib.scs" section=ss\n')
    with pytest.raises(spice.FingerprintError, match="missing.scs"):
        spice.fingerprint(root, mode=mode)
    put(root, 'include "pdk/lib.scs" section=bad\n')
    with pytest.raises(spice.FingerprintError, match="missing library section"):
        spice.fingerprint(root, mode=mode)


def test_hspice_option_lib_cycle_and_control_cards(tmp_path):
    path = put(
        tmp_path / "main.sp",
        """title
.option search='model dir'
.lib 'models.lib' TT
.control
.include missing.ctl
.endc
.end
.include bad.inc
""",
    )
    put(
        tmp_path / "model dir/models.lib",
        """.lib TT
.inc 'nested.sp'
.endl TT
.lib SS
.inc 'wrong.sp'
.endl SS
""",
    )
    put(tmp_path / "model dir/nested.sp", '.include "../main.sp"\n.vec "tiny.vec"\n')
    put(tmp_path / "model dir/tiny.vec", '.inc "missing.lib"\n')
    data = spice.fingerprint_manifest(path, dialect="hspice")
    assert len(data["files"]) == 4
    assert names(data) == {"main.sp", "nested.sp", "models.lib", "tiny.vec"}
    assert len(data["search_paths"]) == 1
    assert data["fingerprint"] == spice.fingerprint(path, dialect="hspice")


def test_veriloga_static_includes_and_cli_inputs(tmp_path):
    deck = put(tmp_path / "top.scs", 'ahdl_include "example.va"\n')
    put(
        tmp_path / "example.va",
        '// `include "bad"\n/* `include "bad" */\n`include "disc.vams"\n',
    )
    put(tmp_path / "disc.vams", '`include "nested.h"\n')
    put(tmp_path / "nested.h", "discipline voltage\n")
    cfg = put(tmp_path / "cfg.scs", 'include "more.scs"\n')
    put(tmp_path / "more.scs", "parameters v=1\n")
    data = put(tmp_path / "limits.txt", 'include "leaf-only"\n')
    args = [
        "spectre",
        "+config",
        str(cfg),
        "+param",
        str(data),
        "+newEngine=turbo",
        "-raw",
        "missing.raw",
        "+log",
        "missing.log",
    ]
    manifest = spice.fingerprint_manifest(deck, command=args)
    assert names(manifest) == {
        "top.scs",
        "example.va",
        "disc.vams",
        "nested.h",
        "cfg.scs",
        "more.scs",
        "limits.txt",
    }
    assert spice.fingerprint(deck, command=args + ["+mt=4"]) != manifest["fingerprint"]
    assert (
        spice.fingerprint(deck, command=args, simulator_version="A")
        != manifest["fingerprint"]
    )
    with pytest.raises(spice.UnknownFileOption):
        spice.fingerprint(deck, command=[*args, "--unknown=unknown.vec"])
    put(tmp_path / "example.va", "`include UNRESOLVED\n")
    with pytest.raises(spice.FingerprintError, match="HDL include"):
        spice.fingerprint(deck)


def test_gzip_deck_and_ordered_ngspice_arguments(tmp_path):
    deck = tmp_path / "deck.cir.gz"
    text = b'demo\n.include "models.inc"\n'
    deck.write_bytes(gzip.compress(text, mtime=10))
    put(tmp_path / "models.inc", ".param a=1\n")
    put(tmp_path / "extra.cir", "additional deck\n")
    args = ["ngspice", "-b", "-c", str(tmp_path / "extra.cir"), "-Da=1", "-Da=2"]
    key = spice.fingerprint(deck, command=args)
    assert key != spice.fingerprint(deck, command=args[:-2] + list(reversed(args[-2:])))
    deck.write_bytes(gzip.compress(text, mtime=15))
    assert key != spice.fingerprint(deck, command=args)
    with pytest.raises(ValueError, match="conflicts"):
        spice.fingerprint(deck, dialect="spectre", command=args)


def test_cli_key_manifest_and_missing_file(tmp_path):
    path = put(tmp_path / "test.scs", 'vec_include "input.vec"\n')
    runner = CliRunner()
    failed = runner.invoke(main, ["fingerprint", str(path)])
    assert failed.exit_code == 1 and "input.vec" in failed.output
    assert "blake3:" not in failed.output
    put(tmp_path / "input.vec", "101")
    argv = [
        "fingerprint",
        str(path),
        "--mode",
        "metadata",
        "--cache",
        str(tmp_path / "db.sqlite"),
        "--env",
        "FOO=tracked-secret",
        "--command",
        "spectre +aps",
    ]
    key = runner.invoke(main, argv)
    assert key.exit_code == 0, key.output
    assert key.output.strip().startswith("blake3:")
    manifest = runner.invoke(main, [*argv, "--manifest"])
    assert json.loads(manifest.output)["fingerprint"] == key.output.strip()
    assert "tracked-secret" not in manifest.output


def test_stat_cache_still_checksums_every_byte(tmp_path):
    root = put(tmp_path / "parent.scs", 'include "a.scs"\nvec_include "input.vec"\n')
    cache = tmp_path / "cache.sqlite"
    put(tmp_path / "a.scs", "// a\n")
    put(tmp_path / "b.scs", "// b\n")
    vec = put(tmp_path / "input.vec", "123")
    first = spice.fingerprint(root, cache=cache)
    assert first == spice.fingerprint(root, cache=cache) == spice.fingerprint(root)
    info = vec.stat()
    put(vec, "321")
    os.utime(vec, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert first != spice.fingerprint(root, cache=cache)
    info = root.stat()
    put(root, 'include "b.scs"\nvec_include "input.vec"\n')
    os.utime(root, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert names(spice.fingerprint_manifest(root, cache=cache)) == {
        "parent.scs",
        "b.scs",
        "input.vec",
    }


def test_ngspice_profile_code_model_inputs_and_command_env(tmp_path):
    deck = put(
        tmp_path / "deck.cir",
        """test
.model src filesource (file="stim.txt" amploffset=[0])
.model logic d_source(input_file = "bus.txt")
.model next d_state(clk_delay=1n state_file="machine.txt")
.end
""",
    )
    for name in ("stim.txt", "bus.txt", "machine.txt"):
        put(tmp_path / "data" / name, '.include "leaf"\n')
    env = {"NGSPICE_INPUT_DIR": "data", "RUN": "typ"}
    command = ["ngspice", "-b", "-DRUN=$RUN", "deck.cir"]
    run = spice.fingerprint_manifest("deck.cir", command=command, env=env, cwd=tmp_path)
    assert names(run) == {"deck.cir", "stim.txt", "bus.txt", "machine.txt"}
    assert set(run["environment"]) == {"RUN", "NGSPICE_INPUT_DIR"}
    assert all(r["kind"] == "leaf" for r in run["references"] if r["line"] is not None)
    env["RUN"] = "slow"
    assert run["fingerprint"] != spice.fingerprint(
        deck, command=command, env=env, cwd=tmp_path
    )


def test_cli_deck_relative_to_run_directory(tmp_path):
    root = put(tmp_path / "top.scs", 'include "libs.scs"\n')
    put(tmp_path / "libs.scs", "global 0\n")
    invocation = "spectre top.scs +aps"
    result = CliRunner().invoke(
        main,
        ["fingerprint", "--cwd", str(tmp_path), "--command", invocation, root.name],
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == spice.fingerprint(
        root, cwd=tmp_path, command=invocation
    )


def test_missing_nested_reference_fails_after_warm_cache(tmp_path):
    top = put(tmp_path / "test.scs", 'include "cell.scs"\n')
    leaf = put(tmp_path / "cell.scs", "parameters w=1\n")
    cache = tmp_path / "graph.db"
    spice.fingerprint(top, mode="metadata", cache=cache)
    leaf.unlink()
    with pytest.raises(spice.FingerprintError, match="test.scs:1.*cell.scs"):
        spice.fingerprint(top, mode="metadata", cache=cache)


def test_symlink_deck_resolves_relative_includes_from_symlink_parent(tmp_path):
    target_deck = put(
        tmp_path / "assets/real/deck.sp",
        """symlink test
.include "models.inc"
.lib "corners.lib" TT
.end
""",
    )
    target_decoy = put(tmp_path / "assets/real/models.inc", ".param origin=1\n")
    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    staged_deck = staged_dir / "deck.sp"
    staged_deck.symlink_to(target_deck)
    staged_models = put(staged_dir / "models.inc", ".param origin=2\n")
    staged_corners = put(
        staged_dir / "corners.lib",
        ".lib TT\n.param corner=1\n.endl TT\n",
    )

    manifest = spice.fingerprint_manifest(staged_deck, dialect="ngspice")
    file_paths = {item["path"] for item in manifest["files"]}
    assert file_paths == {
        str(target_deck.resolve()),
        str(staged_models.resolve()),
        str(staged_corners.resolve()),
    }
    before = manifest["fingerprint"]
    put(target_decoy, ".param origin=999\n")
    assert spice.fingerprint(staged_deck, dialect="ngspice") == before
    put(staged_models, ".param origin=3\n")
    assert spice.fingerprint(staged_deck, dialect="ngspice") != before


def test_same_target_via_two_symlink_dirs_expands_both_and_handles_cycles(tmp_path):
    shared_sub = put(tmp_path / "shared/sub.sp", '.include "local.inc"\n')
    shared_cycle = put(tmp_path / "shared/cycle.sp", '.include "loop/cycle.sp"\n')

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "sub.sp").symlink_to(shared_sub)
    (dir_b / "sub.sp").symlink_to(shared_sub)
    local_a = put(dir_a / "local.inc", ".param x=1\n")
    local_b = put(dir_b / "local.inc", ".param x=2\n")
    top = put(
        tmp_path / "top.sp",
        'top\n.include "dir_a/sub.sp"\n.include "dir_b/sub.sp"\n.end\n',
    )
    manifest = spice.fingerprint_manifest(top, dialect="ngspice")
    file_paths = {item["path"] for item in manifest["files"]}
    assert str(local_a.resolve()) in file_paths
    assert str(local_b.resolve()) in file_paths
    assert str(shared_sub.resolve()) in file_paths

    cycle_dir = tmp_path / "cycle_dir"
    cycle_dir.mkdir()
    (cycle_dir / "cycle.sp").symlink_to(shared_cycle)
    (cycle_dir / "loop").symlink_to(cycle_dir)
    cycle_manifest = spice.fingerprint_manifest(
        cycle_dir / "cycle.sp", dialect="ngspice"
    )
    assert [item["path"] for item in cycle_manifest["files"]] == [
        str(shared_cycle.resolve())
    ]


def test_symlink_hspice_option_search_uses_symlink_parent(tmp_path):
    target_deck = put(
        tmp_path / "assets/deck.sp",
        "title\n.option search='libs'\n.include 'cell.sp'\n.end\n",
    )
    staged = tmp_path / "staged"
    staged.mkdir()
    staged_deck = staged / "deck.sp"
    staged_deck.symlink_to(target_deck)
    cell = put(staged / "libs/cell.sp", ".param v=1\n")
    manifest = spice.fingerprint_manifest(staged_deck, dialect="hspice")
    assert str(cell.resolve()) in {item["path"] for item in manifest["files"]}


def test_path_aliases_portable_cross_run_cache_key(tmp_path):
    def make_run(root_name: str, run_name: str, pdk_name: str):
        root = tmp_path / root_name
        run_dir = root / "runs" / run_name
        pdk_dir = root / pdk_name
        deck = put(
            run_dir / "top.cir",
            'demo\n.include "${PDK}/models.lib"\n.include "local.inc"\n.end\n',
        )
        put(run_dir / "local.inc", ".param w=1u\n")
        put(pdk_dir / "models.lib", ".model nch nmos level=1\n")
        (run_dir / "extra").mkdir(parents=True, exist_ok=True)
        return run_dir, pdk_dir, deck

    run1, pdk1, deck1 = make_run("machine_a", "2026-01-01-100", "pdk")
    run2, pdk2, deck2 = make_run("machine_b", "2026-12-28-999", "shared_pdk")

    cmd1 = ["ngspice", "-b", str(deck1), "-o", str(run1 / "sim.log")]
    cmd2 = ["ngspice", "-b", str(deck2), "-o", str(run2 / "sim.log")]
    env1 = {"PDK": str(pdk1), "CORNER": "tt"}
    env2 = {"PDK": str(pdk2), "CORNER": "tt"}

    raw1 = spice.fingerprint(
        deck1,
        cwd=run1,
        command=cmd1,
        search_paths=[run1 / "extra", pdk1],
        env=env1,
        env_vars=["CORNER"],
    )
    raw2 = spice.fingerprint(
        deck2,
        cwd=run2,
        command=cmd2,
        search_paths=[run2 / "extra", pdk2],
        env=env2,
        env_vars=["CORNER"],
    )
    assert raw1 != raw2

    m1 = spice.fingerprint_manifest(
        deck1,
        cwd=run1,
        command=cmd1,
        search_paths=[run1 / "extra", pdk1],
        env=env1,
        env_vars=["CORNER"],
        path_aliases={run1: "<run>", pdk1: "<pdk>"},
    )
    m2 = spice.fingerprint_manifest(
        deck2,
        cwd=run2,
        command=cmd2,
        search_paths=[run2 / "extra", pdk2],
        env=env2,
        env_vars=["CORNER"],
        path_aliases={run2: "<run>", pdk2: "<pdk>"},
    )
    assert m1 == m2
    assert m1["working_directory"] == "<run>"
    assert m1["search_paths"] == ["<run>/extra", "<pdk>"]
    assert [item["path"] for item in m1["files"]] == [
        "<pdk>/models.lib",
        "<run>/local.inc",
        "<run>/top.cir",
    ]
    assert m1["references"][0]["path"] == "<run>/top.cir"
    assert m1["references"][1]["parent"] == "<run>/top.cir"
    assert m1["references"][1]["path"] == "<pdk>/models.lib"

    # Content and non-path env changes still invalidate the aliased key.
    put(run2 / "local.inc", ".param w=2u\n")
    assert (
        spice.fingerprint(
            deck2,
            cwd=run2,
            command=cmd2,
            search_paths=[run2 / "extra", pdk2],
            env=env2,
            env_vars=["CORNER"],
            path_aliases={run2: "<run>", pdk2: "<pdk>"},
        )
        != m1["fingerprint"]
    )


def test_path_aliases_longest_prefix_boundary_and_validation(tmp_path):
    root = tmp_path / "ws"
    run_dir = root / "runs/r1"
    sibling_dir = root / "runs/r10"
    deck = put(
        run_dir / "top.scs",
        'include "../r10/sib.scs"\ninclude "local.scs"\n',
    )
    put(run_dir / "local.scs", "parameters a=1\n")
    put(sibling_dir / "sib.scs", "parameters b=2\n")

    # Empty aliases produce the exact same result as None.
    assert spice.fingerprint(deck) == spice.fingerprint(deck, path_aliases={})

    manifest = spice.fingerprint_manifest(
        deck,
        cwd=run_dir,
        command=[
            "spectre",
            f"-I{run_dir}",
            f"+log={run_dir}/sim.log",
            str(deck),
        ],
        path_aliases={root: "<root>", run_dir: "<run>"},
    )
    assert [item["path"] for item in manifest["files"]] == [
        "<root>/runs/r10/sib.scs",
        "<run>/local.scs",
        "<run>/top.scs",
    ]
    assert manifest["search_paths"] == ["<run>"]

    with pytest.raises(ValueError, match="prefix"):
        spice.fingerprint(deck, path_aliases={"": "<x>"})
    with pytest.raises(ValueError, match="token"):
        spice.fingerprint(deck, path_aliases={run_dir: ""})


def test_cli_fingerprint_path_alias(tmp_path):
    run1 = tmp_path / "run1"
    run2 = tmp_path / "run2"
    d1 = put(run1 / "top.scs", 'include "a.scs"\n')
    put(run1 / "a.scs", "parameters x=1\n")
    d2 = put(run2 / "top.scs", 'include "a.scs"\n')
    put(run2 / "a.scs", "parameters x=1\n")

    runner = CliRunner()
    r1 = runner.invoke(
        main,
        ["fingerprint", str(d1), "--path-alias", f"{run1}=<run>", "--manifest"],
    )
    r2 = runner.invoke(
        main,
        ["fingerprint", str(d2), "--path-alias", f"{run2}=<run>", "--manifest"],
    )
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output
    assert json.loads(r1.output) == json.loads(r2.output)

    bad = runner.invoke(main, ["fingerprint", str(d1), "--path-alias", "no_equals"])
    assert bad.exit_code != 0
    assert "PREFIX=TOKEN" in bad.output


def test_ngspice_pre_osdi_in_control_and_bare_endc_fingerprint(tmp_path):
    osdi_a = tmp_path / "models/my bsim.osdi"
    osdi_a.parent.mkdir(parents=True, exist_ok=True)
    osdi_a.write_bytes(b"\x7fELF\x00\x01\x02bsim-v1")
    osdi_b = tmp_path / "extra.osdi"
    osdi_b.write_bytes(b"\x7fELF\x00\x01\x02extra-v1")

    deck = put(
        tmp_path / "top.cir",
        """ngspice osdi test
.control
pre_osdi "models/my bsim.osdi"
pre_osdi ${EXTRA_OSDI} ; comment
wrdata nonexistent_output.dat v(out)
endc
R1 in out 1k
.end
""",
    )
    env = {"EXTRA_OSDI": "extra.osdi"}
    manifest = spice.fingerprint_manifest(deck, env=env)
    assert manifest["dialect"] == "ngspice"
    assert names(manifest) == {"top.cir", "my bsim.osdi", "extra.osdi"}
    leaf_refs = [r for r in manifest["references"] if r["kind"] == "leaf"]
    assert len(leaf_refs) == 2
    before = manifest["fingerprint"]

    osdi_a.write_bytes(b"\x7fELF\x00\x01\x02bsim-v2")
    assert spice.fingerprint(deck, env=env) != before


def test_symlink_pre_osdi_and_path_aliases_combined(tmp_path):
    shared_deck = put(
        tmp_path / "assets/deck.cir",
        """combined test
.control
pre_osdi "local.osdi"
endc
.include "local.inc"
.end
""",
    )
    manifests = []
    for name in ("run_one", "run_two"):
        run_dir = tmp_path / "runs" / name
        run_dir.mkdir(parents=True)
        staged = run_dir / "deck.cir"
        staged.symlink_to(shared_deck)
        (run_dir / "local.osdi").write_bytes(b"\x7fELFosdi-bytes")
        put(run_dir / "local.inc", ".param vdd=1.0\n")
        manifests.append(
            spice.fingerprint_manifest(
                staged,
                cwd=run_dir,
                command=["ngspice", "-b", str(staged)],
                path_aliases={
                    run_dir: "<run>",
                    tmp_path / "assets": "<assets>",
                },
            )
        )
    assert manifests[0] == manifests[1]
    assert [item["path"] for item in manifests[0]["files"]] == [
        "<assets>/deck.cir",
        "<run>/local.inc",
        "<run>/local.osdi",
    ]

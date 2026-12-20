"""Portable pilot payloads: snapshot run-root files, rewrite includes, cap."""

from __future__ import annotations

import hashlib
from pathlib import Path

from longhaul.deck import Deck
from longhaul.farm_pilot import (
    _collect_artifacts,
    _collect_small_logs,
    _handle_work,
)
from longhaul.ngspice import RunOutput
from longhaul.pilot_payload import (
    PortableCollector,
    portable_inputs,
    relocate_text,
)


def _deck_request(text: str, key: str = "k1") -> dict:
    digest = hashlib.sha256(text.encode()).hexdigest()
    return {
        "version": 3, "key": key, "backend": "ngspice:test",
        "simulator": "ngspice-test",
        "edges": [{"edge": "cycle", "attempts": [{
            "text": text, "n_stages": 1, "tstop_s": 1e-9,
            "names": ["delay"], "optional": [], "derate": 1.0,
            "tran_step_ps": None, "measures": [], "waveform": [],
            "sha256": digest,
        }]}],
    }


def test_portable_inputs_snapshots_run_root_and_lists_external_collateral(tmp_path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    netlist = run_root / "cache" / "cells" / "buf.sp"
    netlist.parent.mkdir(parents=True)
    nested = run_root / "cache" / "cells" / "extra.inc"
    nested.write_text("* extra\n")
    netlist.write_text(f".subckt buf a b\n.include {nested.name}\n.ends\n")
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    model = pdk / "models.lib"
    model.write_text(".model nch nmos\n")
    deck = (
        ".lib " + str(model) + " TT\n"
        ".include " + str(netlist) + "\n"
        ".include relative.sp\n"
        ".end\n"
    )
    (run_root / "relative.sp").write_text("* relative in run root\n")

    texts, files, external = portable_inputs([deck], run_root, base=run_root)
    assert isinstance(texts, list)
    assert str(model) in texts[0]
    assert str(netlist) in texts[0]
    assert str(run_root / "relative.sp") in texts[0]
    assert set(files) == {
        "cache/cells/buf.sp", "cache/cells/extra.inc", "relative.sp"}
    assert f".include {nested}" in files["cache/cells/buf.sp"].decode()
    assert external == (str(model),)
    assert str(model) not in files


def test_portable_inputs_missing_external_stays_in_collateral(tmp_path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    missing = tmp_path / "pdk" / "gone.lib"
    texts, files, external = portable_inputs(
        [f".lib {missing} TT\n"], run_root)
    assert isinstance(texts, list)
    assert external == (str(missing),)
    assert files == {}
    assert str(missing) in texts[0]


def test_relocate_text_rewrites_only_the_run_root_prefix(tmp_path):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    text = (f".include {old_root}/cache/a.sp\n"
            f".lib {tmp_path}/pdk/models.lib TT\n")
    out = relocate_text(text, old_root=old_root, new_root=new_root)
    assert f".include {new_root}/cache/a.sp" in out
    assert f".lib {tmp_path}/pdk/models.lib TT" in out


def test_handle_work_runs_after_run_root_moved_and_restores_deck_hash(tmp_path):
    run_root = tmp_path / "run"
    cache = run_root / "cache"
    cache.mkdir(parents=True)
    netlist = cache / "buf.sp"
    netlist.write_text(".subckt buf a b\nR1 a b 1\n.ends\n")
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    model = pdk / "models.lib"
    model.write_text(".model nch nmos\n")
    deck_text = f".lib {model} TT\n.include {netlist}\n.end\n"
    collector = PortableCollector(run_root)
    rewritten = collector.prepare_deck(deck_text)
    files = dict(collector.files)
    request = _deck_request(rewritten)
    original_hash = request["edges"][0]["attempts"][0]["sha256"]
    # The run root is moved away after the payload snapshot was taken.
    moved = tmp_path / "moved-away"
    run_root.rename(moved)
    assert not netlist.exists()

    seen = {}

    def run(deck: Deck, workdir: Path, cancel):
        seen["text"] = deck.text
        # The include path must point into the pilot's local temporary tree
        # and the netlist content must be the snapshotted copy.
        assert str(run_root) not in deck.text
        assert str(moved) not in deck.text
        assert str(model) in deck.text  # external collateral stays absolute
        (workdir / f"{deck.edge}.log").write_text("ok\n")
        return RunOutput({name: 1.5 for name in deck.names}, "ok", 0.1, runs=1)

    data = {"request_id": "req-1", "request": request,
            "run_root": str(run_root), "collateral": [str(model)]}
    result, blobs = _handle_work(
        data, files, backends={"ngspice": (run, lambda: "ngspice-test")},
        temp_dir=tmp_path / "pilot-tmp")
    assert result["status"] == "ok"
    assert result["response"]["edges"]["cycle"]["values"] == {"delay": 1.5}
    # The response reports the deck digest the session submitted, not the
    # locally relocated text's digest.
    assert result["response"]["edges"]["cycle"]["deck_sha256"] == original_hash
    assert result["logs"]["cycle.log"] == "ok\n"
    assert blobs == {}
    # The temporary directory was cleaned up.
    assert not any((tmp_path / "pilot-tmp").iterdir())


def test_handle_work_rewrites_nested_run_root_includes(tmp_path):
    run_root = tmp_path / "run"
    (run_root / "cache").mkdir(parents=True)
    (run_root / "cache" / "cell.sp").write_text(
        ".subckt cell a b\n.include part.inc\n.ends\n")
    (run_root / "cache" / "part.inc").write_text("* part\n")
    deck_text = f".include {run_root}/cache/cell.sp\n.end\n"
    collector = PortableCollector(run_root)
    rewritten = collector.prepare_deck(deck_text)
    request = _deck_request(rewritten)
    seen = {}

    def run(deck: Deck, workdir: Path, cancel):
        lines = deck.text.splitlines()
        include = next(line.split()[1] for line in lines
                       if line.startswith(".include "))
        cell = Path(include)
        seen["cell"] = cell.read_text()
        seen["part_exists"] = (cell.parent / "part.inc").is_file()
        (workdir / f"{deck.edge}.log").write_text("ok\n")
        return RunOutput({name: 1.0 for name in deck.names}, "ok", 0.1, runs=1)

    result, _ = _handle_work(
        {"request_id": "r", "request": request, "run_root": str(run_root)},
        collector.files, backends={"ngspice": (run, lambda: "ngspice-test")},
        temp_dir=tmp_path / "pilot-tmp")
    assert result["status"] == "ok"
    assert str(run_root) not in seen["cell"]
    include_path = Path(seen["cell"].split(".include ", 1)[1].splitlines()[0])
    assert include_path.is_absolute() and include_path.name == "part.inc"
    assert "pilot-tmp" in str(include_path)
    assert seen["part_exists"] is True


def test_handle_work_returns_failure_artifacts_with_truncation_note(
        tmp_path, monkeypatch):
    from longhaul import farm_pilot

    run_root = tmp_path / "run"
    run_root.mkdir()
    request = _deck_request("* deck\n")

    def failing(deck: Deck, workdir: Path, cancel):
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("x" * 2000)
        (workdir / f"{deck.edge}_wave_full.dat").write_text("y" * 2000)
        from longhaul.errors import SimulationFailed
        raise SimulationFailed("exploded")

    monkeypatch.setattr(farm_pilot, "ARTIFACT_CAP_BYTES", 1000)
    result, blobs = _handle_work(
        {"request_id": "fail", "request": request, "run_root": str(run_root)},
        {}, backends={"ngspice": (failing, lambda: "ngspice-test")},
        temp_dir=tmp_path / "pilot-tmp")
    assert result["status"] == "failed"
    assert "exploded" in result["error"]
    assert result.get("artifacts_truncated")
    assert "result/cycle.failed.log" in blobs
    total = sum(len(data) for data in blobs.values())
    assert total <= 1000


def test_collect_artifacts_caps_and_reports_note(tmp_path):
    (tmp_path / "request.json").write_text("{}")
    result = tmp_path / "result"
    result.mkdir()
    (result / "cycle.failed.sp").write_bytes(b"a" * 60)
    (result / "cycle.failed.log").write_bytes(b"b" * 60)
    blobs, note = _collect_artifacts(tmp_path, cap=100)
    assert sum(len(value) for value in blobs.values()) <= 100
    assert note is not None and "truncated" in note
    assert "request.json" in blobs


def test_collect_small_logs_caps_total_size(tmp_path):
    result = tmp_path / "result"
    result.mkdir()
    (result / "cycle.log").write_text("a" * 80)
    (result / "cycle.spectre.log").write_text("b" * 80)
    logs = _collect_small_logs(result, limit=50)
    assert "truncated" in logs["cycle.log"] and "a" * 80 not in logs["cycle.log"]
    assert "truncated" in logs["cycle.spectre.log"]

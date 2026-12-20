import subprocess
import time

import pytest

from conftest import CONFIG
from longhaul import magic_cap
from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.magic_cap import CapGeometry, extract_cap_per_um, magic_identity


def extract(tmp, g):
    cfg = load_config(CONFIG)
    return extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp, magic_identity())


@pytest.mark.slow
def test_metal4_over_metal3_min_spacing(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc"))
    assert c.couple_af == pytest.approx(2 * 253.93, rel=5e-3)
    assert c.down_af == pytest.approx(35.70, rel=5e-3)
    assert c.up_af == 0 and abs(c.sub_af) < 0.1


@pytest.mark.slow
def test_coupling_follows_magic_sidewall_rule(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 2.1, "metal3", None, "hrhc"))
    assert c.couple_af / 2 == pytest.approx(68.814 / (2.1 + 0.061), rel=5e-3)
    assert c.down_af == pytest.approx(102.23, rel=5e-3)


@pytest.mark.slow
def test_fox_with_topmetal_above(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 0.21, None, "metal5", "hrhc"))
    assert c.up_af == pytest.approx(19.00, rel=1e-2)
    assert c.sub_af == pytest.approx(3.54, rel=2e-2) and c.down_af == 0


def test_a_capacitor_magic_marks_floating_is_counted():
    # A wire with no coupling partner is only capacitively connected, and ext2spice
    # appends "**FLOATING" to its lines; skipping them read the wire as 0 F/um.
    text = ("* SPICE3 file created from capt.ext\n\n"
            "C0 nr sub 17.0012f **FLOATING\n"
            "C1 sig sub 17.0012f **FLOATING\n"
            "C2 nl sub 17.0012f **FLOATING\n")
    assert magic_cap._parse_spice(text) == {"couple": 0.0, "down": 0.0, "up": 0.0,
                                            "sub": 17.0012}


def test_no_capacitor_on_the_wire_is_an_error_not_zero():
    with pytest.raises(ValueError, match="no capacitor on sig"):
        magic_cap._parse_spice("C0 nl sub 1.0f\nC1 nr sub 1.0f\n")


def test_the_cache_key_changes_with_the_parser_version(tmp_path, monkeypatch):
    rc = tmp_path / "x.magicrc"
    rc.write_text("")
    g = CapGeometry("metal5", 1.64, 8.2, None, None, "hrhc")
    before = magic_cap._cache_key(g, rc, "ngspice", "magic 8")
    monkeypatch.setattr(magic_cap, "PARSER_VERSION", magic_cap.PARSER_VERSION + 1)
    assert magic_cap._cache_key(g, rc, "ngspice", "magic 8") != before


@pytest.mark.slow
def test_a_wide_spaced_top_metal_over_fox_keeps_its_substrate_cap(tmp_path):
    # Beyond the sidewall halo there is no coupling, and no plane above or below:
    # the substrate cap is all there is, and it must not read as zero.
    c = extract(tmp_path, CapGeometry("metal5", 1.64, 8.2, None, None, "hrhc"))
    assert c.couple_af == 0 and c.down_af == 0 and c.up_af == 0
    assert c.sub_af > 10.0


@pytest.mark.slow
def test_second_call_is_cached(tmp_path, monkeypatch):
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    first = extract(tmp_path, g)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("Magic re-run"))
    assert extract(tmp_path, g) == first


def test_magic_timeout_is_a_config_error_with_the_log(tmp_path, monkeypatch):
    # A wrapper that does not exec: the timeout must kill its child too, or the pipes
    # stay open until the child exits.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "magic").write_text("#!/bin/sh\necho starting\nsleep 30\n")
    (bin_dir / "magic").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setattr(magic_cap, "MAGIC_TIMEOUT_S", 0.5)
    cfg = load_config(CONFIG)
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    start = time.monotonic()
    with pytest.raises(ConfigError, match=r"timed out after 0\.5 s.*log (\S+)") as e:
        extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path / "cache", "magic-test")
    assert time.monotonic() - start < 5
    log = e.value.args[0].rsplit("log ", 1)[1]
    assert "starting" in open(log).read()


def test_a_cancelled_extraction_starts_no_magic(tmp_path, monkeypatch):
    from longhaul.errors import Cancelled
    from longhaul.ngspice import CancelToken

    monkeypatch.setattr("longhaul.ngspice.subprocess.Popen",
                        lambda *a, **k: pytest.fail("Magic ran a cancelled extraction"))
    token = CancelToken()
    token.cancel()
    cfg = load_config(CONFIG)
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    with pytest.raises(Cancelled):
        extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path / "cache",
                           "magic-test", cancel=token)
    assert not (tmp_path / "cache").exists()


def test_a_cancel_between_the_two_lengths_stops_the_second(tmp_path, monkeypatch):
    from longhaul.errors import Cancelled
    from longhaul.ngspice import CancelToken

    token = CancelToken()
    lengths = []

    def fake_run(geom, length_um, magicrc, style, cancel=None):
        lengths.append(length_um)
        token.cancel()
        return {"couple": 1.0, "down": 1.0, "up": 0.0, "sub": 0.0}

    monkeypatch.setattr(magic_cap, "_run_magic", fake_run)
    cfg = load_config(CONFIG)
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    with pytest.raises(Cancelled):
        extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path / "cache",
                           "magic-test", cancel=token)
    assert lengths == [magic_cap.LENGTHS_UM[0]]
    # Nothing half-extracted is published.
    assert not (tmp_path / "cache" / "magic").exists()


# --- Task 4: an unusable capacitance record is a cache miss -------------------

INVALID_RECORDS = [
    "{not json",
    "[]",
    "",
    '{"couple_af": 1.0, "down_af": 2.0, "up_af": 3.0}',
    '{"couple_af": 1.0, "down_af": 2.0, "up_af": 3.0, "sub_af": 0.0, "extra": 1}',
    '{"couple_af": NaN, "down_af": 2.0, "up_af": 3.0, "sub_af": 0.0}',
    '{"couple_af": 1.0, "down_af": Infinity, "up_af": 3.0, "sub_af": 0.0}',
    '{"couple_af": 1.0, "down_af": 2.0, "up_af": 3.0, "sub_af": -Infinity}',
    '{"couple_af": "1.0", "down_af": 2.0, "up_af": 3.0, "sub_af": 0.0}',
    '{"couple_af": null, "down_af": 2.0, "up_af": 3.0, "sub_af": 0.0}',
]


@pytest.mark.parametrize("record", INVALID_RECORDS)
def test_invalid_capacitance_cache_is_rebuilt(tmp_path, monkeypatch, record):
    import json
    from dataclasses import asdict

    calls = []

    def fake_run(geom, length_um, magicrc, style, cancel=None):
        calls.append(length_um)
        return {"couple": 1.0, "down": 0.5, "up": 0.25, "sub": 0.125}

    monkeypatch.setattr(magic_cap, "_run_magic", fake_run)
    cfg = load_config(CONFIG)
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    first = extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path, "magic-test")
    assert len(calls) == 2
    cache_file = next((tmp_path / "magic").iterdir())
    cache_file.write_text(record)

    again = extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path, "magic-test")
    assert again == first
    # The unusable record was a miss: Magic ran again and the replacement is
    # published over the bad file.
    assert len(calls) == 4
    assert json.loads(cache_file.read_text()) == asdict(first)
    assert extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path, "magic-test") == first
    assert len(calls) == 4


def test_a_valid_capacitance_record_is_still_a_hit(tmp_path, monkeypatch):
    monkeypatch.setattr(magic_cap, "_run_magic",
                        lambda *a, **k: pytest.fail("Magic re-ran a valid record"))
    cfg = load_config(CONFIG)
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    cache_dir = tmp_path / "magic"
    cache_dir.mkdir()
    (cache_dir / f"{magic_cap._cache_key(g, cfg.magicrc, cfg.magic_style, 'magic-test')}.json"
     ).write_text('{"couple_af": 1.0, "down_af": 2.0, "up_af": 3.0, "sub_af": 4.0}')
    cap = extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path, "magic-test")
    assert (cap.couple_af, cap.down_af, cap.up_af, cap.sub_af) == (1.0, 2.0, 3.0, 4.0)


# --- packratted logs, zero system /tmp -------------------------------------------


def _fake_magic(tmp_path, monkeypatch, body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "magic"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return script


def test_run_magic_success_keeps_log_outside_the_scratch_dir(tmp_path, monkeypatch):
    _fake_magic(tmp_path, monkeypatch,
                "echo extracting\n"
                "printf 'C0 sig nl 1.0f\\nC1 sig sub 2.0f\\n' > capt.spice\n")
    magicrc = tmp_path / "x.magicrc"
    magicrc.write_text("")
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    run_tmp = tmp_path / "run-tmp"
    log = tmp_path / "cache" / "magic" / "k-short.log"

    buckets = magic_cap._run_magic(g, 100.0, magicrc, "ngspice", None,
                                   tmp_dir=run_tmp, log=log,
                                   failed_dir=tmp_path / "failed")

    assert buckets == {"couple": 1.0, "down": 0.0, "up": 0.0, "sub": 2.0}
    assert "extracting" in log.read_text()
    assert list(run_tmp.iterdir()) == []  # the scratch dir is gone, nothing in /tmp


def test_run_magic_failure_preserves_the_work_dir_and_ends_with_log(
        tmp_path, monkeypatch):
    _fake_magic(tmp_path, monkeypatch, "echo magic-broke >&2\nexit 3\n")
    magicrc = tmp_path / "x.magicrc"
    magicrc.write_text("")
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    run_tmp = tmp_path / "run-tmp"
    failed_dir = tmp_path / "cache" / "magic" / "failed" / "k-short-abcd1234"

    with pytest.raises(ConfigError) as e:
        magic_cap._run_magic(g, 100.0, magicrc, "ngspice", None, tmp_dir=run_tmp,
                             log=tmp_path / "cache" / "magic" / "k-short.log",
                             failed_dir=failed_dir)

    message = e.value.args[0]
    assert message.endswith(f"log {failed_dir / 'magic.log'}")
    assert (failed_dir / "ext.tcl").is_file()
    kept_log = (failed_dir / "magic.log").read_text()
    assert "magic-broke" in kept_log and "exit_code: 3" in kept_log
    assert list(run_tmp.iterdir()) == []


def test_lpe_failure_preserves_work_and_uses_run_tmp(tmp_path, monkeypatch):
    from longhaul import lpe

    _fake_magic(tmp_path, monkeypatch, "echo lpe-broke >&2\nexit 2\n")
    magicrc = tmp_path / "x.magicrc"
    magicrc.write_text("")
    gds = tmp_path / "cell.gds"
    gds.write_bytes(b"fake gds")
    run_tmp = tmp_path / "run-tmp"
    failed_dir = tmp_path / "cache" / "lpe" / "failed" / "k-abcd1234"
    log = tmp_path / "cache" / "lpe" / "k.log"

    with pytest.raises(ConfigError, match="kept at") as e:
        lpe._run_magic(gds, "cell", magicrc, 30.0, log, None,
                       tmp_dir=run_tmp, failed_dir=failed_dir)

    assert f"kept at {failed_dir}" in e.value.args[0]
    assert (failed_dir / "lpe.tcl").is_file()
    assert "lpe-broke" in (failed_dir / "k.log").read_text()
    assert "lpe-broke" in log.read_text()
    assert list(run_tmp.iterdir()) == []


def test_lpe_script_names_its_output_relatively(tmp_path):
    # The output file does not exist yet and Magic runs in its directory, so
    # the script must name the bare filename: aliasing the full output path
    # would send Magic's output into an alias tree the caller never reads
    # whenever the scratch path holds a Tcl-unsafe character.
    from longhaul import lpe

    out = tmp_path / "job[1]" / "work" / "buf_4.spice"
    script = lpe._script(tmp_path / "cells.gds", "buf_4", out)
    assert "ext2spice -o {buf_4.spice}" in script
    assert "job[1]" not in script


def test_lpe_run_magic_writes_output_under_a_bracketed_tmp_dir(tmp_path, monkeypatch):
    from longhaul import lpe

    _fake_magic(tmp_path, monkeypatch,
                "printf '* fake cell\\n' > cell.spice\n")
    magicrc = tmp_path / "x.magicrc"
    magicrc.write_text("")
    gds = tmp_path / "cell.gds"
    gds.write_bytes(b"fake gds")
    run_tmp = tmp_path / "job[1]" / "run-tmp"

    text = lpe._run_magic(gds, "cell", magicrc, 30.0,
                          tmp_path / "cache" / "lpe" / "k.log", None,
                          tmp_dir=run_tmp)

    assert text == "* fake cell\n"
    assert list(run_tmp.iterdir()) == []  # nothing stranded in an alias tree


def test_extract_passes_log_and_failed_dir_to_a_new_signature(tmp_path, monkeypatch):
    seen = []

    def fake_run(geom, length_um, magicrc, style, cancel=None, *, tmp_dir=None,
                 log=None, failed_dir=None):
        seen.append((length_um, tmp_dir, log, failed_dir))
        return {"couple": 1.0, "down": 0.5, "up": 0.25, "sub": 0.125}

    monkeypatch.setattr(magic_cap, "_run_magic", fake_run)
    cfg = load_config(CONFIG)
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp_path, "magic-test")

    assert len(seen) == 2
    for _length, _tmp_dir, log, failed_dir in seen:
        assert log.parent == tmp_path / "magic"
        assert failed_dir.parent == tmp_path / "magic" / "failed"
    assert seen[0][2].name.endswith("-short.log")
    assert seen[1][2].name.endswith("-long.log")


@pytest.mark.slow
def test_a_narrower_neighbor_extracts_lower_coupling_than_equal_width(tmp_path):
    equal = extract(tmp_path / "equal", CapGeometry(
        "metal4", 0.4, 0.4, "metal3", None, "hrhc"))
    narrow = extract(tmp_path / "narrow", CapGeometry(
        "metal4", 0.4, 0.4, "metal3", None, "hrhc", neighbor_width_um=0.2))
    # The victim is 0.4 um wide; signal neighbors equal it, a shield is 0.2 um.
    assert narrow.couple_af > 0 and narrow.couple_af <= equal.couple_af
    assert narrow.down_af == pytest.approx(equal.down_af, rel=1e-2)
    # The narrow extraction is a distinct cache entry and is served as a hit.
    base = CapGeometry("metal4", 0.4, 0.4, "metal3", None, "hrhc")
    narrow_geom = CapGeometry("metal4", 0.4, 0.4, "metal3", None, "hrhc",
                              neighbor_width_um=0.2)
    cfg = load_config(CONFIG)
    assert cfg.magicrc is not None and cfg.magic_style is not None
    assert (magic_cap._cache_key(narrow_geom, cfg.magicrc, cfg.magic_style, magic_identity())
            != magic_cap._cache_key(base, cfg.magicrc, cfg.magic_style, magic_identity()))
    assert extract(tmp_path / "narrow", narrow_geom) == narrow


def test_the_script_draws_each_neighbor_at_its_own_width():
    geom = CapGeometry("metal4", 0.4, 0.3, None, None, "hrhc",
                       neighbor_width_um=0.2)
    script = magic_cap._script(geom, 100.0, "ngspice")
    assert "box -0.5000um 0.0000um -0.3000um 100.0000um; paint metal4" in script
    assert "box 0.7000um 0.0000um 0.9000um 100.0000um; paint metal4" in script
    assert "box 0.0000um 0.0000um 0.4000um 100.0000um; paint metal4" in script
    # Defaults to the victim width when the field is unset, exactly as before.
    legacy = magic_cap._script(CapGeometry("metal4", 0.4, 0.3, None, None, "hrhc"),
                               100.0, "ngspice")
    assert "box -0.7000um 0.0000um -0.3000um 100.0000um; paint metal4" in legacy
    assert "box 0.7000um 0.0000um 1.1000um 100.0000um; paint metal4" in legacy


def test_the_cache_key_changes_with_the_neighbor_width(tmp_path):
    rc = tmp_path / "x.magicrc"
    rc.write_text("")
    base = CapGeometry("metal4", 0.4, 0.3, None, None, "hrhc",
                       neighbor_width_um=0.2)
    wider = CapGeometry("metal4", 0.4, 0.3, None, None, "hrhc",
                        neighbor_width_um=0.4)
    assert (magic_cap._cache_key(base, rc, "ngspice", "magic 8")
            != magic_cap._cache_key(wider, rc, "ngspice", "magic 8"))
    assert magic_cap._rounded(base) == base

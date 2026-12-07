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

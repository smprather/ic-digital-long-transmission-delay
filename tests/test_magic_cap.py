import subprocess

import pytest

from conftest import CONFIG
from longhaul.config import load_config
from longhaul.magic_cap import CapGeometry, extract_cap_per_um, magic_identity

pytestmark = pytest.mark.slow


def extract(tmp, g):
    cfg = load_config(CONFIG)
    return extract_cap_per_um(g, cfg.magicrc, cfg.magic_style, tmp, magic_identity())


def test_metal4_over_metal3_min_spacing(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc"))
    assert c.couple_af == pytest.approx(2 * 253.93, rel=5e-3)
    assert c.down_af == pytest.approx(35.70, rel=5e-3)
    assert c.up_af == 0 and abs(c.sub_af) < 0.1


def test_coupling_follows_magic_sidewall_rule(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 2.1, "metal3", None, "hrhc"))
    assert c.couple_af / 2 == pytest.approx(68.814 / (2.1 + 0.061), rel=5e-3)
    assert c.down_af == pytest.approx(102.23, rel=5e-3)


def test_fox_with_topmetal_above(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 0.21, None, "metal5", "hrhc"))
    assert c.up_af == pytest.approx(19.00, rel=1e-2)
    assert c.sub_af == pytest.approx(3.54, rel=2e-2) and c.down_af == 0


def test_second_call_is_cached(tmp_path, monkeypatch):
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    first = extract(tmp_path, g)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Magic re-run"))
    assert extract(tmp_path, g) == first

import re
from dataclasses import dataclass, replace

import pytest

from conftest import CONFIG
from longhaul.catalog import build_catalog
from longhaul.config import load_config
from longhaul.deck import Deck, build_deck, initial_tstop, ramp_seconds, stage_edges
from longhaul.liberty import load_libraries
from longhaul.magic_cap import CapPerUm
from longhaul.magic_rules import read_magic_rules
from longhaul.model import default_route, wire_model
from longhaul.techlef import read_tech_lef

SUFFIX = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3}


def spice_value(token):
    if token[-1] in SUFFIX:
        return float(token[:-1]) * SUFFIX[token[-1]]
    return float(token)


def sum_values(text, pattern):
    total = 0.0
    for line in re.findall(pattern + r".*$", text, re.M):
        total += spice_value(line.split()[-1])
    return total


@dataclass
class Ctx:
    cfg: object
    pvt: object
    th: object
    catalog: object
    stack: object
    rules: object

    def route(self, **changes):
        return replace(default_route(self.cfg, self.catalog, self.stack), **changes)

    def wire(self, route):
        return wire_model(self.cfg, self.pvt, self.catalog, self.stack, self.rules, route,
                          cap_fn=lambda g: CapPerUm(500.0, 40.0, 0.0, 0.0))

    def deck(self, route, n_stages, edge="rise", cfg=None, **kw):
        return build_deck(cfg or self.cfg, self.pvt, self.th, self.catalog, route,
                          self.wire(route), n_stages, edge, **kw)


@pytest.fixture(scope="module")
def ctx():
    cfg = load_config(CONFIG)
    libs, pvt, th = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    return Ctx(cfg, pvt, th, catalog, read_tech_lef(cfg.lef_files[0]),
               read_magic_rules(cfg.magic_tech, cfg.magic_style))


def cell_of(ctx, family, drive=4):
    return ctx.catalog.get(ctx.route().vth, family, drive)


def test_ramp_is_31ps(ctx):
    assert ramp_seconds(cell_of(ctx, "buf"), ctx.th, "rise") == pytest.approx(0.0186e-9 / 0.6)


def test_stage_edges(ctx):
    inv, buf = cell_of(ctx, "inv"), cell_of(ctx, "buf")
    assert stage_edges(inv, 3, "rise") == ("fall", "rise", "fall")
    assert stage_edges(buf, 3, "fall") == ("fall", "fall", "fall")


def test_two_stage_buf_structure(ctx):
    r = ctx.route(length_um=5000, family="buf", drive=4, supply_pin_ohms=10.0, end_load=True,
                  via_cuts=1)
    w = ctx.wire(r)
    d = ctx.deck(r, 2)
    t = d.text
    assert isinstance(d, Deck) and d.names == ("delay", "tr_1", "tr_2") and d.n_stages == 2
    assert len(re.findall(r"^R1_\d+ ", t, re.M)) == 50
    assert len(re.findall(r"^R2_\d+ ", t, re.M)) == 50
    assert sum_values(t, r"^R1_\d+ ") == pytest.approx(w.r_ohm_per_um * 2500, rel=1e-5)
    assert sum_values(t, r"^C[ab]1_\d+ ") == pytest.approx(w.c_f_per_um * 2500, rel=1e-5)
    assert re.search(r"^Rup1 o1 w1_0 60", t, re.M)
    assert re.search(r"^Rdn2 w2_50 p2 60", t, re.M)
    assert len(re.findall(r"^Rv[pg]\d+ ", t, re.M)) == 4 and re.search(r"^Rv[pg]L ", t, re.M)
    assert "pre_osdi" in t and "mos_ss" in t and re.search(r"tran 10p \S+ 0 10p", t)
    assert "\t" not in t and t.endswith(".end\n")
    assert re.search(r"^XL .*\beo\b", t, re.M) and "p2" in re.search(r"^XL .*$", t, re.M).group()


def test_zero_supply_ohms_connects_directly(ctx):
    t = ctx.deck(ctx.route(supply_pin_ohms=0.0), 2).text
    assert not re.search(r"^Rv[pg]", t, re.M)


def test_delay_target_swing(ctx):
    cfg = replace(ctx.cfg, delay_target_swing_pct=90.0)
    r = ctx.route(family="inv", drive=4, end_load=True)
    t = ctx.deck(r, 3, "rise", cfg=cfg).text
    assert "targ v(p3) val=0.108 fall=1" in t


def test_no_end_load_ends_open(ctx):
    r = ctx.route(length_um=5000, end_load=False)
    d = ctx.deck(r, 1)
    assert "Rdn1" not in d.text and "v(w1_100)" in d.text and "XL" not in d.text


def test_pull_ohms_adds_stage_nodes(ctx):
    t = ctx.deck(ctx.route(), 2, cfg=replace(ctx.cfg, pull_ohms=500.0)).text
    assert re.search(r"^Rpull1 g1 0 500", t, re.M) and re.search(r"^Rpull2 g2 0 500", t, re.M)
    assert re.search(r"^Ca1_0 w1_0 g1 ", t, re.M)


def test_zero_vias_chain_directly(ctx):
    r = ctx.route(layer="Metal1", ground_plane="FOX", over_layer="TopMetal1",
                  length_um=1000, end_load=True)
    t = ctx.deck(r, 2).text
    assert "Rup" not in t and "Rdn" not in t
    assert re.search(r"^X1 w1_0 in ", t, re.M) and re.search(r"^X2 w2_0 w1_\d+ ", t, re.M)
    assert re.search(r"^XL w2_\d+ |^XL .* w2_\d+ ", t, re.M)


def test_falling_deck_and_tstop(ctx):
    r = ctx.route()
    d = ctx.deck(r, 2, "fall")
    assert d.edge == "fall" and re.search(r"^VIN in 0 PWL\(0 1.08 ", d.text, re.M)
    w = ctx.wire(r)
    ramp = ramp_seconds(cell_of(ctx, r.family, r.drive), ctx.th, "fall")
    assert d.tstop_s == pytest.approx(initial_tstop(w, r, 2, ramp))
    assert ctx.deck(r, 2, tstop_s=3e-9).tstop_s == 3e-9
    with pytest.raises(ValueError):
        ctx.deck(r, 0)
    with pytest.raises(ValueError):
        ctx.deck(r, 1, "up")

import math
import re
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from helpers import (
    FakeWireRCBackend,
    demo_cell_library,
    fake_cap,
    route,
    six_port_config,
    two_vth_catalog,
    two_vth_models,
)

from longhaul.config import DEFAULT_MESH_PIECES, LayerSetting
from longhaul.deck import (
    MAX_STEP_PS,
    MIN_STEP_PS,
    Deck,
    _supply_header,
    auto_tran_step_ps,
    build_deck,
    max_tran_ramp_seconds,
    mesh_rule,
    nearest_coarse_tran,
    stage_edges,
    stage_transition_estimates,
    tran_step_rule,
)
from longhaul.model import end_spec, wire_model

SUFFIX = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3}


def exact(value):
    """pytest.approx with no absolute floor: the default abs=1e-12 swamps
    picofarad and picosecond values."""
    return pytest.approx(value, rel=1e-9, abs=0.0)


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
    pdk: object

    def __getattr__(self, name):
        return getattr(self.pdk, name)

    def route(self, **changes):
        return route(self.pdk, **changes)

    def wire(self, route):
        return wire_model(*self.pdk.model_args, route, cap_fn=fake_cap)

    def deck(self, route, n_stages, edge="cycle", cfg=None, th=None, **kw):
        if "netlists" not in kw:
            # The route cell, pre-driver cell, and end cell, all mapped to the first PDK netlist.
            cfg_ = cfg or self.cfg
            end = kw.get("end") or end_spec(cfg_, self.catalog, route)
            cells = [self.catalog.get(route.vth, route.family, route.drive)]
            predriver_cell = self.catalog.resolve_predriver(
                route.predriver or cfg_.predriver,
                route.vth,
                cfg_.end_load_family,
                cfg_.end_load_drive,
            )
            cells.append(predriver_cell)
            if end.cell is not None:
                cells.append(end.cell)
            kw["netlists"] = {c.name: cfg_.netlists[0] for c in cells}
        kw.setdefault("drive_ohms", 1000.0)
        return build_deck(cfg or self.cfg, self.pvt, th or self.th, self.catalog, route,
                          self.wire(route), n_stages, edge, **kw)


@pytest.fixture
def ctx(pdk):
    return Ctx(pdk)


def test_supply_header_is_unchanged_at_zero_boost(ctx):
    plain = route(ctx.pdk)
    assert plain.vdd_boost_pct == 0.0
    lines = _supply_header(plain, ctx.pvt)
    assert "boosted" not in " ".join(lines)
    # The pre-boost wording, byte for byte (the demo route has 50 ohm pins).
    assert plain.supply_pin_ohms == 50.0
    assert " ".join("\n".join(lines).split()) == (
        "* Supply 50 ohm in series with every cell's power pin and ground pin")
    # And a passed pvt changes nothing at zero boost.
    assert _supply_header(plain) == lines


def test_supply_header_reports_the_applied_supply_when_boosted(ctx):
    boosted = replace(route(ctx.pdk), vdd_boost_pct=6.0)
    text = " ".join(line.lstrip("*").strip() for line in _supply_header(boosted, ctx.pvt))
    assert "boosted 6%" in text
    assert "1.1448 V" in text  # applied: 1.08 V at +6%
    assert "Liberty tables read directly at 1.08 V" in text
    assert "extrapolat" not in text.lower()


def test_supply_header_words_a_droop_as_below_not_boosted_above(ctx):
    drooped = replace(route(ctx.pdk), vdd_boost_pct=-5.0)
    text = " ".join(line.lstrip("*").strip() for line in _supply_header(drooped, ctx.pvt))
    assert "supply drooped 5% below the Liberty voltage" in text
    assert "boosted -5%" not in text
    assert "1.026 V" in text  # applied: 1.08 V at -5%
    assert "Liberty tables read directly at 1.08 V" in text
    assert "extrapolat" not in text.lower()


def cell_of(ctx, family, drive=4):
    return ctx.catalog.get(ctx.route().vth, family, drive)


def test_the_stimulus_is_a_predriver_with_a_config_ramp(ctx):
    r = ctx.route()
    cell = cell_of(ctx, r.family, r.drive)
    deck = ctx.deck(r, 2)
    lines = deck.text.splitlines()
    # Without a limit, the ideal source feeds the pre-driver input `pre`; XP
    # drives stage 1 `in`.
    source = next(line for line in lines if line.startswith("VIN "))
    assert source.startswith("VIN pre 0 PWL(")
    assert f"XP in pre vdd 0 {cell.name}" in lines
    ramp = ctx.cfg.stimulus_ramp_ns * 1e-9
    points = _pwl_points(source)
    assert points[0] == pytest.approx((0.0, 0.0))
    assert points[2][0] - points[1][0] == pytest.approx(ramp)
    assert points[4][0] - points[3][0] == pytest.approx(ramp)
    assert deck.tstop_s == pytest.approx(100e-12 + 2 * r.sides.period_ns * 1e-9)
    cfg = replace(ctx.cfg, stimulus_ramp_ns=0.05)
    assert ctx.deck(r, 2, cfg=cfg).text != deck.text


def test_the_input_ramp_follows_the_max_transition(ctx):
    # With a limit the pre-driver receives an ideal ramp whose derated
    # crossing is the limit, and drives stage 1 input `in`.
    th = ctx.th
    ramp = max_tran_ramp_seconds(th, "rise", 0.1)
    assert ramp == pytest.approx(
        0.1e-9 * th.slew_derate / ((th.slew_upper_rise - th.slew_lower_rise) / 100),
        rel=1e-9, abs=0.0)
    r = ctx.route()
    d = ctx.deck(r, 2, max_tran_ns=0.1)
    lines = d.text.splitlines()
    source = next(line for line in lines if line.startswith("VIN "))
    assert source.startswith("VIN pre 0 PWL(")
    assert f"{1e-10 + ramp:.12g}" in d.text
    assert any(line.startswith("XP ") for line in lines)
    assert d.tstop_s == pytest.approx(100e-12 + 2 * r.sides.period_ns * 1e-9)


def test_a_derated_library_puts_the_limit_in_table_units(ctx):
    th = replace(ctx.th, slew_derate=2.0)
    ramp = max_tran_ramp_seconds(th, "rise", 0.1)
    # The physical crossing is twice the table-unit limit.
    assert ramp == pytest.approx(
        0.2e-9 / ((th.slew_upper_rise - th.slew_lower_rise) / 100), rel=1e-9, abs=0.0)
    d = ctx.deck(ctx.route(), 2, th=th, max_tran_ns=0.1)
    assert f"{1e-10 + ramp:.12g}" in d.text


def test_the_predriver_inverts_its_source_for_an_inverting_cell(ctx):
    r = ctx.route(family="inv", drive=4, predriver="sg13cmos5l_inv_4")
    source = next(line for line in ctx.deck(r, 2).text.splitlines()
                  if line.startswith("VIN "))
    points = _pwl_points(source)
    # Inverting pre-driver: input starts high and falls first so stage 1's
    # input `in` rises in the rise window.
    assert points[0][1] == pytest.approx(ctx.pvt.voltage)
    assert points[1][1] == pytest.approx(ctx.pvt.voltage)
    assert points[3][1] == pytest.approx(0.0)

    r_buf_pre = ctx.route(family="inv", drive=4, predriver="sg13cmos5l_buf_4")
    source_buf = next(line for line in ctx.deck(r_buf_pre, 2).text.splitlines()
                      if line.startswith("VIN "))
    points_buf = _pwl_points(source_buf)
    assert points_buf[0][1] == pytest.approx(0.0)
    assert points_buf[3][1] == pytest.approx(ctx.pvt.voltage)


def _pwl_points(line):
    inside = line[line.index("PWL(") + 4:line.rindex(")")]
    vals = [float(x) for x in inside.split()]
    return list(zip(vals[0::2], vals[1::2]))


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
    assert isinstance(d, Deck)
    assert d.edge == "cycle" and d.n_stages == 2
    for name in ("a_rise", "lo1_rise", "hi2_fall", "at2_fall", "q_rise", "q_fall",
                 "i_init", "irs_1_rise", "ire_2_fall", "irp_2_rise", "irg_1_fall"):
        assert name in d.names, name
    assert not ({"delay", "t_settle", "q_route"} & set(d.names))
    # The deck writes each value at ~6 significant digits, so a sum of the
    # mesh pieces carries text-rounding noise; rel=1e-5 is the precision of
    # the text, not a floor that would hide a wrong value. The victim mesh
    # carries the whole route resistance, its ground caps the ground cap,
    # and its lateral caps half the coupling (split with the outers' side).
    assert sum_values(t, r"^Rvw\d+ ") == pytest.approx(
        w.r_ohm_per_um * 5000, rel=1e-5, abs=0.0)
    assert sum_values(t, r"^Cgvw\d+[ab] ") == pytest.approx(
        w.c_ground_f_per_um * 5000, rel=1e-5, abs=0.0)
    assert sum_values(t, r"^Cl[lr]w\d+[ab] ") == pytest.approx(
        w.c_couple_f_per_um * 5000, rel=1e-5, abs=0.0)
    assert re.search(r"^Rup1 o1 vw0b 60", t, re.M)
    assert re.search(r"^Rdn2 vw\d+ p2 60", t, re.M)
    # Four route-cell supply resistors (two per stage) and the end load's two.
    assert len(re.findall(r"^Rv[pg]\d+ ", t, re.M)) == 4
    assert re.search(r"^RvpL vddl_r vpL ", t, re.M) and re.search(r"^RvgL vgL 0 ", t, re.M)
    assert "pre_osdi" in t and "mos_ss" in t
    assert re.search(rf"^\.tran {d.tran_step_ps:g}p \S+ 0 {d.tran_step_ps:g}p$", t, re.M)
    assert "\t" not in t and t.endswith(".end\n")
    assert t.index("set num_threads=1") < t.index("pre_osdi")
    assert t.index(".control") < t.index("set num_threads=1")
    assert re.search(r"^XL .*\beo\b", t, re.M) and "p2" in re.search(r"^XL .*$", t, re.M).group()


def test_explicit_mesh_gives_four_segments_per_span(ctx):
    cfg = replace(ctx.cfg, mesh=250.0)
    t = ctx.deck(ctx.route(length_um=3000.0), 3, cfg=cfg).text
    # 1000 um stages with a 250 um max piece: four pieces per stage span.
    assert len(re.findall(r"^Rvw\d+ ", t, re.MULTILINE)) == 12


def test_zero_supply_ohms_connects_directly(ctx):
    t = ctx.deck(ctx.route(supply_pin_ohms=0.0), 2).text
    assert not re.search(r"^Rv[pg]", t, re.M)


@pytest.mark.parametrize(("copies", "ohms"), [(1, "50"), (4, "12.5")])
@pytest.mark.parametrize("tag", ["F", "lxF"])
def test_fanout_cell_supply_resistance_is_shared_in_parallel(ctx, copies, ohms, tag):
    from longhaul.deck import _cell_lines

    cell = ctx.catalog.get("std", "inv", 4)
    elements = _cell_lines(cell, tag, "in", "out", 50.0, "vdd", m=copies)
    assert elements[:2] == [f"Rvp{tag} vdd vp{tag} {ohms}", f"Rvg{tag} vg{tag} 0 {ohms}"]


def test_delay_target_swing(ctx):
    cfg = replace(ctx.cfg, delay_target_swing_pct=90.0)
    r = ctx.route(family="inv", drive=4, end_load=True)
    t = ctx.deck(r, 3, "cycle", cfg=cfg).text
    assert "when v(p3)=0.108 fall=1" in t


def test_no_end_load_ends_open(ctx):
    r = ctx.route(length_um=5000)
    d = ctx.deck(r, 1, end=end_spec(ctx.cfg, ctx.catalog, r, "open"))
    assert "Rdn1" not in d.text and "v(vw" in d.text and "XL" not in d.text


def test_zero_vias_chain_directly(ctx):
    r = ctx.route(layer="Metal1", below_layer="FOX", above_layer="Metal2",
                  length_um=1000, end_load=True)
    t = ctx.deck(r, 2).text
    assert "Rup" not in t and "Rdn" not in t
    assert re.search(r"^X1 vw\d+b in ", t, re.M)
    assert re.search(r"^X2 vw\d+b vw\d+ ", t, re.M)
    assert re.search(r"^XL eo vw\d+ ", t, re.M)


def test_cycle_deck_timing(ctx):
    r = ctx.route()
    d = ctx.deck(r, 2, "fall")
    # Every deck is the cycle deck: the named edge and stop time do not
    # change it, and the stop is the quiet window plus two cycles.
    assert d.edge == "cycle"
    assert d.tstop_s == pytest.approx(100e-12 + 2 * r.sides.period_ns * 1e-9)
    assert ctx.deck(r, 2, tstop_s=3e-9).tstop_s == d.tstop_s
    with pytest.raises(ValueError):
        ctx.deck(r, 0)


def test_transition_meas_lines_follow_the_arriving_edge(ctx):
    th, vdd = ctx.th, ctx.pvt.voltage
    t = ctx.deck(ctx.route(family="inv", drive=4, end_load=True), 2, "cycle").text
    lo_f, hi_f = th.slew_lower_fall / 100 * vdd, th.slew_upper_fall / 100 * vdd
    lo_r, hi_r = th.slew_lower_rise / 100 * vdd, th.slew_upper_rise / 100 * vdd
    # Stage 1 of an inverter chain falls in the rise window: its slew band
    # crossings are at the fall thresholds, windowed by td=.
    assert f"meas tran lo1_rise when v(p1)={lo_f:.6g} fall=1 td=" in t
    assert f"meas tran hi1_rise when v(p1)={hi_f:.6g} fall=1 td=" in t
    assert f"meas tran lo2_rise when v(p2)={lo_r:.6g} rise=1 td=" in t
    assert f"meas tran hi2_rise when v(p2)={hi_r:.6g} rise=1 td=" in t


# --- Task 3: end structures, includes and the auto step -----------------------


def test_two_rails_and_sense_sources(ctx):
    t = ctx.deck(ctx.route(), 2).text
    assert re.search(r"^VDD vdd 0 1\.08$", t, re.M)
    assert re.search(r"^VSENSE vdd vdd_r 0$", t, re.M)
    assert re.search(r"^VDDL vddl 0 1\.08$", t, re.M)
    assert re.search(r"^VSENSEL vddl vddl_r 0$", t, re.M)
    # Route cells draw from the route rail, the end load from the load rail.
    assert re.search(r"^Rvp1 vdd_r vp1 ", t, re.M) and re.search(r"^Rvp2 vdd_r vp2 ", t, re.M)
    assert re.search(r"^RvpL vddl_r vpL ", t, re.M)
    assert re.search(r"^VDDN vddn 0 1\.08$", t, re.M)
    assert re.search(r"^Rvpl1 vddn vpl1 ", t, re.M)
    assert re.search(r"^Rvpr1 vddn vpr1 ", t, re.M)
    assert not re.search(r"^Rvp\w+ vdd ", t, re.M)


def test_zero_supply_ohms_uses_the_rail_node(ctx):
    t = ctx.deck(ctx.route(supply_pin_ohms=0.0), 1).text
    assert not re.search(r"^Rv[pg]", t, re.M)
    assert re.search(r"^X1 .* vdd_r 0 sg13cmos5l_buf_4$", t, re.M)
    assert re.search(r"^XL .* vddl_r 0 sg13cmos5l_buf_4$", t, re.M)


def test_restorer_structure(ctx):
    r = ctx.route(family="inv", drive=4)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = ctx.deck(r, 3, end=end)
    t = d.text
    assert d.end == end
    # The restorer is a route cell: it draws from the route rail.
    assert re.search(r"^XR .* sg13cmos5l_inv_2$", t, re.M)
    assert re.search(r"^RvpR vdd_r vpR ", t, re.M)
    # Its fanout load belongs to the receiver: explicit parallel copies, on the load rail.
    for i in range(1, 4):
        assert re.search(rf"^XF_{i} .* sg13cmos5l_inv_2$", t, re.M)
    assert re.search(r"^RvpF vddl_r vpF ", t, re.M)
    assert "XL" not in t
    # The delay target and the last transition are read at the restorer output.
    assert "at4_rise" in d.names and "hi4_fall" in d.names
    assert re.search(r"meas tran hi4_rise when v\(ro\)=", t)


def test_restorer_delay_uses_the_restorer_output_edge(ctx):
    # inv route, N=3, rising input: the stage ends see fall, rise, fall; the
    # restorer inverts once more, so its output rises.
    r = ctx.route(family="inv", drive=4)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    t = ctx.deck(r, 3, "cycle", end=end).text
    assert "v(ro)=0.54 rise=1" in t


def test_explicit_open_end_overrides_the_route_flag(ctx):
    r = ctx.route(end_load=True)
    end = end_spec(ctx.cfg, ctx.catalog, r, "open")
    d = ctx.deck(r, 1, end=end)
    assert d.end.kind == "open" and "XL" not in d.text and "Rdn1" not in d.text
    assert "v(vw" in d.text


def test_a_deck_includes_exactly_its_cells_netlists(ctx):
    route = ctx.route(end_load=False)
    d = ctx.deck(route, 2, netlists={"sg13cmos5l_buf_4": Path("/x/buf_4.sp")})
    assert d.includes == (Path("/x/buf_4.sp"),)
    assert all(str(p) not in d.text for p in ctx.cfg.netlists)


def test_a_cell_without_a_netlist_is_refused(ctx):
    with pytest.raises(ValueError, match="no netlist for cell sg13cmos5l_buf_4"):
        ctx.deck(ctx.route(end_load=False), 2, netlists={})


def test_includes_from_a_mapping(ctx, tmp_path):
    a = tmp_path / "a.spice"
    a.write_text("* a\n")
    # Two cell names, one file: the deck includes it once.
    d = ctx.deck(ctx.route(), 2, netlists={"sg13cmos5l_buf_4": a, "sg13cmos5l_buf_4 ": a})
    assert d.includes == (a,) and f'.include "{a}"' in d.text
    assert not any(str(n) in d.text for n in ctx.cfg.netlists)


def test_stage_transition_estimates(ctx):
    r = ctx.route(family="inv", drive=4, end_load=True)
    w = ctx.wire(r)
    cell, load = cell_of(ctx, "inv", 4), cell_of(ctx, "buf", 4)
    est = stage_transition_estimates(w, r, 3, cell, load.input_cap_f, 1000.0)
    assert len(est) == 3 and est[0] == est[1]
    # The last stage drives the end load, whose input pin is smaller than a repeater's.
    assert est[2] < est[0]
    seg = r.length_um / 3
    r_stage = w.r_ohm_per_um * seg + w.via_up_ohm + w.via_down_ohm
    c_stage = w.c_f_per_um * seg
    assert est[0] == exact(1000.0 * (c_stage + cell.input_cap_f)
                           + 0.5 * r_stage * c_stage)


def test_auto_step_short_and_long(ctx):
    short = ctx.deck(ctx.route(length_um=50.0, family="inv", drive=4), 1)
    assert 1.0 <= short.tran_step_ps <= 3.0
    ps = short.tran_step_ps
    assert re.search(rf"^\.tran {ps:g}p \S+ 0 {ps:g}p$", short.text, re.M)
    # A 10 mm route clamps at the cap.
    long = ctx.deck(ctx.route(length_um=10000.0), 20)
    assert long.tran_step_ps == exact(10.0)
    assert ".tran 10p" in long.text
    # The default 5 mm route sits just under it (the demo caps are no longer
    # multiplied by 1.1).
    mid = ctx.deck(ctx.route(length_um=5000.0), 20)
    assert 7.5 <= mid.tran_step_ps <= 8.5


def test_auto_step_scale_halves_after_the_clamp(ctx):
    cfg = replace(ctx.cfg, tran_step_scale=0.5)
    d = ctx.deck(ctx.route(length_um=10000.0), 20, cfg=cfg)
    assert d.tran_step_ps == exact(5.0)
    assert ".tran 5p" in d.text


def test_fixed_step_reproduces_today(ctx):
    cfg = replace(ctx.cfg, tran_step_auto=False, tran_step_ps=10.0)
    d = ctx.deck(ctx.route(), 2, cfg=cfg)
    assert ".tran 10p" in d.text and d.tran_step_ps == exact(10.0)


def test_auto_step_matches_the_estimate(ctx):
    r = ctx.route(length_um=5000.0)
    d = ctx.deck(r, 20)
    cell = cell_of(ctx, "buf", 4)
    assert d.tran_step_ps == exact(
        auto_tran_step_ps(ctx.wire(r), r, 20, cell, cell.input_cap_f, 1000.0))


def test_measured_auto_step_uses_the_coarse_worst_transition(ctx):
    r = ctx.route(length_um=5000.0)
    cell = cell_of(ctx, "buf", 4)
    coarse = {20: 363.4e-12}
    limit = 0.5
    rule = tran_step_rule(ctx.cfg, ctx.wire(r), r, 20, cell, cell.input_cap_f,
                          1000.0, coarse_tran_s=coarse,
                          max_tran_ns=limit, slew_derate=ctx.th.slew_derate)
    assert rule.measured_s == pytest.approx(363.4e-12)
    assert rule.divisor == 20.0
    assert rule.step_ps == pytest.approx(363.4e-12 * 1e12 / 20.0)
    d = ctx.deck(r, 20, coarse_tran_s=coarse, max_tran_ns=limit)
    assert d.tran_step_ps == pytest.approx(rule.step_ps)
    assert "coarse worst transition 363.4 ps / 20" in d.text
    assert re.search(rf"^\.tran {d.tran_step_ps:g}p ", d.text, re.MULTILINE)
    # No floor for the measured rule: tiny transitions are not clamped; huge
    # transitions are capped by the stage-1 input transition, and
    # tran_step_scale multiplies the measured rule.
    tiny = ctx.deck(r, 20, coarse_tran_s={20: 10e-12}, max_tran_ns=limit)
    huge = ctx.deck(r, 20, coarse_tran_s={20: 10e-9}, max_tran_ns=limit)
    assert tiny.tran_step_ps == pytest.approx(0.5)
    assert huge.tran_step_ps == pytest.approx(
        limit * 1e-9 * ctx.th.slew_derate * 1e12 / 20.0)
    scaled = ctx.deck(r, 20, cfg=replace(ctx.cfg, tran_step_scale=0.5),
                      coarse_tran_s={20: 400e-12}, max_tran_ns=limit)
    assert scaled.tran_step_ps == pytest.approx(10.0)


def test_measured_step_caps_only_above_the_stage1_input_transition(ctx):
    r = ctx.route(length_um=5000.0)
    cell = cell_of(ctx, "buf", 4)
    wire = ctx.wire(r)
    coarse_huge = {20: 19.7428e-9}
    limit = 0.4
    t_in = limit * 1e-9 * ctx.th.slew_derate
    capped = tran_step_rule(ctx.cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0,
                            coarse_tran_s=coarse_huge, max_tran_ns=limit,
                            slew_derate=ctx.th.slew_derate)
    assert capped.input_s == pytest.approx(t_in)
    assert capped.step_ps == pytest.approx(t_in * 1e12 / 20.0)
    d = ctx.deck(r, 20, coarse_tran_s=coarse_huge, max_tran_ns=limit)
    assert d.tran_step_ps == pytest.approx(capped.step_ps)
    assert "stage-1 input" in d.text
    # Below the cap the measured rule is unchanged (t_worst / divisor).
    below_s = t_in * 0.9
    below = tran_step_rule(ctx.cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0,
                           coarse_tran_s={20: below_s}, max_tran_ns=limit,
                           slew_derate=ctx.th.slew_derate)
    assert below.step_ps == pytest.approx(below_s * 1e12 / 20.0)
    # A derated library enlarges the limit ramp's crossing time.
    derated = tran_step_rule(ctx.cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0,
                             coarse_tran_s=coarse_huge, max_tran_ns=limit,
                             slew_derate=2.0)
    assert derated.input_s == pytest.approx(2.0 * t_in)
    assert derated.step_ps == pytest.approx(2.0 * t_in * 1e12 / 20.0)
    # Without a limit the deck's pre-driver stimulus ramp is the estimate.
    nl_ramp = ctx.cfg.stimulus_ramp_ns * 1e-9
    no_limit = tran_step_rule(ctx.cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0,
                              coarse_tran_s={20: 1e-9})
    assert no_limit.input_s == pytest.approx(nl_ramp)
    assert no_limit.step_ps == pytest.approx(nl_ramp * 1e12 / 20.0)
    nl_deck = ctx.deck(r, 20, coarse_tran_s={20: 1e-9})
    assert nl_deck.tran_step_ps == pytest.approx(no_limit.step_ps)
    # Below the no-limit estimate it is uncapped; a slower estimate raises it.
    below_nl = tran_step_rule(ctx.cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0,
                              coarse_tran_s={20: nl_ramp * 0.5})
    assert below_nl.step_ps == pytest.approx(nl_ramp * 0.5 * 1e12 / 20.0)
    slow_cfg = replace(ctx.cfg, stimulus_ramp_ns=0.05)
    slow_nl = tran_step_rule(slow_cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0,
                             coarse_tran_s={20: 1e-9})
    assert slow_nl.input_s == pytest.approx(0.05e-9)
    assert slow_nl.step_ps == pytest.approx(0.05e-9 * 1e12 / 20.0)


def test_nearest_coarse_transition_and_ties(ctx):
    assert nearest_coarse_tran(None, 5) is None
    assert nearest_coarse_tran({}, 5) is None
    assert nearest_coarse_tran({5: 2e-10}, 5) == 2e-10
    assert nearest_coarse_tran({4: 1e-10, 8: 3e-10}, 5) == 1e-10
    assert nearest_coarse_tran({4: 1e-10, 8: 3e-10}, 7) == 3e-10
    # Equidistant coarse counts resolve to the larger N.
    assert nearest_coarse_tran({4: 1e-10, 6: 3e-10}, 5) == 3e-10
    # Invalid entries are ignored; all-invalid falls back.
    assert nearest_coarse_tran({4: -1.0, 5: math.inf, 6: 0.0}, 5) is None
    assert nearest_coarse_tran({4: float("nan"), 6: 2e-10}, 5) == 2e-10
    r = ctx.route(length_um=3000.0)
    cell = cell_of(ctx, "buf", 4)
    # Configured deck uses the nearest coarse count, ties to the larger N.
    rule = tran_step_rule(ctx.cfg, ctx.wire(r), r, 5, cell, cell.input_cap_f,
                          1000.0, coarse_tran_s={4: 100e-12, 6: 300e-12},
                          max_tran_ns=0.5, slew_derate=ctx.th.slew_derate)
    assert rule.measured_s == 300e-12
    assert rule.step_ps == pytest.approx(15.0)


def test_step_rule_uses_fallback_clamps_without_coarse_data(ctx):
    r = ctx.route(length_um=5000.0)
    cell = cell_of(ctx, "buf", 4)
    wire = ctx.wire(r)
    rule = tran_step_rule(ctx.cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0)
    assert rule.measured_s is None
    assert MIN_STEP_PS <= rule.step_ps <= MAX_STEP_PS
    assert rule.step_ps == pytest.approx(
        auto_tran_step_ps(wire, r, 20, cell, cell.input_cap_f, 1000.0))
    d = ctx.deck(r, 20)
    assert "auto fallback: fastest stage estimate / 20, clamped to 1-10 ps" in d.text
    assert d.tran_step_ps == pytest.approx(rule.step_ps)
    # Clamp boundaries still hold in the fallback path.
    tiny = auto_tran_step_ps(wire, replace(r, length_um=0.001), 1, cell,
                             cell.input_cap_f, 1000.0)
    assert tiny == pytest.approx(MIN_STEP_PS)
    long = ctx.deck(ctx.route(length_um=10000.0), 20)
    assert long.tran_step_ps == pytest.approx(MAX_STEP_PS)
    short = ctx.deck(ctx.route(length_um=50.0, family="inv", drive=4), 1)
    assert MIN_STEP_PS <= short.tran_step_ps <= MAX_STEP_PS
    # The configured divisor replaces 20 in both measured and fallback paths.
    cfg = replace(ctx.cfg, tran_step_divisor=LayerSetting(40.0))
    assert tran_step_rule(cfg, wire, r, 20, cell, cell.input_cap_f, 1000.0).step_ps == pytest.approx(
        auto_tran_step_ps(wire, r, 20, cell, cell.input_cap_f, 1000.0, divisor=40.0))
    assert ctx.deck(r, 20, cfg=cfg).text.count("estimate / 40") == 1


def test_tran_step_divisor_per_layer_and_fixed(ctx):
    r = ctx.route(length_um=3000.0)
    cell = cell_of(ctx, "buf", 4)
    wire = ctx.wire(r)
    cfg = replace(ctx.cfg, tran_step_divisor=LayerSetting(
        20.0, {"Metal4": 40.0, "Metal1": 10.0}), tran_step_scale=2.0)
    # 800 ps coarse worst is capped by the 400 ps limit ramp, then divided.
    coarse = {5: 800e-12}
    limit = 0.4
    t_in_ps = limit * 1e-9 * ctx.th.slew_derate * 1e12
    # Default route layer Metal4 -> 400 ps / 40 * 2 = 20 ps.
    assert tran_step_rule(cfg, wire, r, 5, cell, cell.input_cap_f, 1000.0,
                          coarse_tran_s=coarse, max_tran_ns=limit,
                          slew_derate=ctx.th.slew_derate).step_ps == pytest.approx(
                              t_in_ps / 40.0 * 2.0)
    # Metal1 override -> 400 / 10 * 2 = 80 ps.
    m1 = replace(r, layer="Metal1")
    assert tran_step_rule(cfg, wire, m1, 5, cell, cell.input_cap_f, 1000.0,
                          coarse_tran_s=coarse, max_tran_ns=limit,
                          slew_derate=ctx.th.slew_derate).step_ps == pytest.approx(
                              t_in_ps / 10.0 * 2.0)
    # Other layers take the default divisor.
    m2 = replace(r, layer="Metal2")
    assert tran_step_rule(cfg, wire, m2, 5, cell, cell.input_cap_f, 1000.0,
                          coarse_tran_s=coarse, max_tran_ns=limit,
                          slew_derate=ctx.th.slew_derate).step_ps == pytest.approx(
                              t_in_ps / 20.0 * 2.0)
    # A fixed number is used as-is even with coarse data and scale.
    fixed = replace(cfg, tran_step_auto=False, tran_step_ps=7.5)
    d = ctx.deck(r, 5, cfg=fixed, coarse_tran_s=coarse, max_tran_ns=limit)
    assert d.tran_step_ps == pytest.approx(7.5)
    assert ".tran 7.5p" in d.text


def test_mesh_rule_auto_uses_coarse_measurement_and_layer_fraction(ctx):
    r = ctx.route(length_um=3000.0)
    wire = ctx.wire(r)
    stage_um = 1000.0
    t_worst = 400e-12
    expected_l = math.sqrt(ctx.cfg.mesh_rc_fraction.for_layer(r.layer) * t_worst
                           / (wire.r_ohm_per_um * wire.c_f_per_um))
    expected_pieces = max(2, math.ceil(stage_um / expected_l - 1e-9))
    rule = mesh_rule(ctx.cfg, r, wire, 3, coarse_tran_s={3: t_worst})
    assert rule.kind == "auto"
    assert rule.l_max_um == pytest.approx(expected_l)
    assert rule.pieces_per_stage == expected_pieces
    assert rule.max_piece_um == pytest.approx(stage_um / expected_pieces)
    d = ctx.deck(r, 3, coarse_tran_s={3: t_worst})
    assert f"{expected_pieces} pieces per stage" in " ".join(d.text.split())
    assert "auto mesh: L_max" in d.text and "t_worst 400 ps" in d.text
    # Per-layer fraction override changes the auto mesh for that route layer.
    cfg = replace(ctx.cfg, mesh_rc_fraction=LayerSetting(
        0.01, {"Metal4": 0.04, "Metal1": 0.001}))
    m4 = mesh_rule(cfg, r, wire, 3, coarse_tran_s={3: t_worst})
    m1 = mesh_rule(cfg, replace(r, layer="Metal1"), wire, 3, coarse_tran_s={3: t_worst})
    assert m4.l_max_um == pytest.approx(2 * expected_l)
    assert m1.l_max_um == pytest.approx(expected_l / math.sqrt(10))
    # Nearest coarse N is used when this N was not probed.
    near = mesh_rule(ctx.cfg, r, wire, 3, coarse_tran_s={2: 100e-12, 4: 400e-12})
    # N=2 and N=4 are equidistant from 3: the larger N's value wins.
    assert near.t_worst_s == pytest.approx(400e-12)


def test_mesh_rule_fallback_explicit_and_accurate(ctx):
    r = ctx.route(length_um=3000.0)
    wire = ctx.wire(r)
    # No coarse measurement: today's 8 pieces per stage.
    fallback = mesh_rule(ctx.cfg, r, wire, 3)
    assert fallback.kind == "fallback"
    assert fallback.pieces_per_stage == DEFAULT_MESH_PIECES == 8
    assert fallback.max_piece_um == pytest.approx(1000.0 / 8)
    d = ctx.deck(r, 3)
    assert "auto mesh fallback: no coarse measurement, 8 pieces per stage" in d.text
    assert "8 mesh pieces per stage (max 125 um)" in " ".join(d.text.split())
    # Explicit max piece length: max(2, ceil(stage_um / number)).
    explicit = mesh_rule(replace(ctx.cfg, mesh=250.0), r, wire, 3)
    assert (explicit.kind, explicit.pieces_per_stage, explicit.max_piece_um) == (
        "explicit", 4, pytest.approx(250.0))
    huge_piece = mesh_rule(replace(ctx.cfg, mesh=1e6), r, wire, 3)
    assert huge_piece.pieces_per_stage == 2
    assert huge_piece.max_piece_um == pytest.approx(500.0)
    # Accurate keeps at least 10 pieces per stage, including the fallback.
    accurate = replace(ctx.cfg, accurate_mesh=True)
    assert mesh_rule(accurate, r, wire, 3).pieces_per_stage == 10
    assert mesh_rule(replace(accurate, mesh=1e6), r, wire, 3).pieces_per_stage == 10
    fine = replace(accurate, mesh=50.0)  # 1000 / 50 = 20 pieces/stage
    assert mesh_rule(fine, r, wire, 3).pieces_per_stage == 20
    # Internal exact piece override is what calibration and the coarse deck use.
    exact = replace(ctx.cfg, mesh_pieces=1)
    assert mesh_rule(exact, r, wire, 3).pieces_per_stage == 1


def test_the_predriver_is_not_a_stage_and_is_outside_route_energy(ctx):
    r = ctx.route(family="buf", drive=4, length_um=2000.0)
    for kind in ("end_load", "restorer", "open"):
        end = end_spec(ctx.cfg, ctx.catalog, r, kind)
        d = ctx.deck(r, 2, end=end)
        lines = d.text.splitlines()
        xp = next(line.split() for line in lines if line.startswith("XP "))
        # Subckt port order X A VDD VSS: output in, input pre, power vdd (not vdd_r).
        assert xp == ["XP", "in", "pre", "vdd", "0", r.family and xp[-1]]
        assert xp[-1] == cell_of(ctx, "buf", 4).name
        # Stage 1 reads the pre-driver output; delay starts there.
        x1 = next(line.split() for line in lines if line.startswith("X1 "))
        assert x1[2] == "in"
        a_rise = next(m for m in d.measures if m.name == "a_rise")
        assert a_rise.targ.signal.name == "in" and a_rise.targ.edge == "rise"
        # The pre-driver is not a measured stage and no stage ID names it.
        assert d.n_stages == 2
        assert not [n for n in d.names if n.startswith(("at", "tr_")) and "P" in n]
        assert len([line for line in lines if line.startswith("XP ")]) == 1


def test_the_input_slew_band_is_measured_at_the_predriver_output(ctx):
    d = ctx.deck(ctx.route(), 2)
    by = {m.name: m for m in d.measures}
    for edge in ("rise", "fall"):
        for band in ("inlo", "inhi"):
            m = by[f"{band}_{edge}"]
            assert m.targ.signal.name == "in" and m.targ.edge == edge
            assert m in d.measures
            assert f"{band}_{edge}" in d.optional


# --- Task 5: the first stop time covers the settle point ----------------------


def test_energy_names_are_required(ctx):
    names = set(ctx.deck(ctx.route(), 2).names)
    assert {"q_rise", "q_fall", "i_init"} <= names
    assert not ({"t_settle", "q_route", "delay"} & names)


def test_waveform_line(ctx):
    t = ctx.deck(ctx.route(), 2).text
    assert "set wr_singlescale" in t and "set wr_vecnames" in t
    assert "wrdata cycle_wave_full.dat" in t
    wr = next(line for line in t.splitlines() if line.startswith("wrdata"))
    assert "v(in)" in wr and "v(p2)" in wr
    # Decimation happens in probe, so the measurements must come first.
    assert t.index("meas tran a_rise") < t.index("wrdata")


@pytest.mark.slow
def test_one_deck_measures_energy_and_writes_the_full_waveform(ctx, tmp_path):
    from longhaul.ngspice import run_with_retry

    r = ctx.route(length_um=1000.0, supply_pin_ohms=10.0)
    deck = ctx.deck(r, 2)

    def make(tstop):
        return replace(deck, tstop_s=tstop) if tstop else deck

    _, out = run_with_retry(make, tmp_path, None, retries=0)
    assert out.runs == 1
    assert all(math.isfinite(out.values[name]) for name in ("q_rise", "q_fall", "i_init"))
    assert 0 < out.values["i_init"] < 1e-3
    rows = (tmp_path / "cycle_wave_full.dat").read_text().splitlines()
    # wr_vecnames writes a header row per vector, then the samples.
    samples = [row for row in rows if len(row.split()) == 9
               and all(part.replace(".", "").replace("-", "").replace("e", "")
                       .replace("+", "").isdigit() for part in row.split())]
    assert len(samples) >= 2
    first = [float(x) for x in samples[0].split()]
    assert first[0] == pytest.approx(0.0, abs=1e-15)
    # The first column is time, the second the input, the third the end of line.
    assert first[1] == pytest.approx(0.0, abs=1e-3)
    assert not (tmp_path / "cycle_wave.dat").exists()


def _hint_lines(deck):
    return [line for line in deck.text.splitlines() if line.startswith(".nodeset ")]


def _hint(node, level):
    return f".nodeset v({node})={level:.6g}"


def test_no_line_starts_with_ic(ctx):
    r = ctx.route(family="inv")
    for end in ("end_load", "restorer", "open"):
        d = ctx.deck(r, 2, "cycle", end=end_spec(ctx.cfg, ctx.catalog, r, end))
        assert not [line for line in d.text.splitlines() if line.lower().startswith(".ic")]
        assert _hint_lines(d)


@pytest.mark.parametrize("family", ["buf", "inv"])
def test_hint_sets_every_stage_output_to_its_pre_edge_level(ctx, family):
    vdd = ctx.pvt.voltage
    r = ctx.route(family=family)
    d = ctx.deck(r, 3, "cycle")
    cell = ctx.catalog.get(r.vth, r.family, r.drive)
    arrivals = stage_edges(cell, 3, "rise")
    # A stage output arrives as a rise from 0 V, as a fall from VDD. The
    # victim's hints come first; neighbor and outer hints follow.
    expected = [_hint(f"o{k}", 0.0 if arr == "rise" else vdd)
                for k, arr in enumerate(arrivals, start=1)]
    load = end_spec(ctx.cfg, ctx.catalog, r).cell
    last = arrivals[-1] if not load.inverting else {"rise": "fall", "fall": "rise"}[arrivals[-1]]
    expected.append(_hint("eo", 0.0 if last == "rise" else vdd))
    assert _hint_lines(d)[:len(expected)] == expected
    assert len(_hint_lines(d)) > len(expected)  # neighbor and outer outputs too


def test_hint_at_an_open_end_has_only_stage_outputs(ctx):
    r = ctx.route(family="inv")
    d = ctx.deck(r, 2, "cycle", end=end_spec(ctx.cfg, ctx.catalog, r, "open"))
    assert [line.split("=")[0] for line in _hint_lines(d)][:2] == [
        ".nodeset v(o1)", ".nodeset v(o2)"]


def test_hint_at_a_restorer_end_includes_ro_and_its_fanout(ctx):
    vdd = ctx.pvt.voltage
    r = ctx.route(family="inv")
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = ctx.deck(r, 3, "cycle", end=end)
    # Three inverters: o1 falls, o2 rises, o3 falls; ro rises; the fanout falls.
    assert _hint_lines(d)[:5] == [_hint("o1", vdd), _hint("o2", 0.0),
                                  _hint("o3", vdd), _hint("ro", 0.0),
                                  _hint("eo", vdd)]


def test_hint_names_mesh_nodes_when_there_is_no_up_via(ctx):
    r = ctx.route(layer="Metal1", below_layer="FOX", above_layer="Metal2",
                  length_um=1000, end_load=True)
    d = ctx.deck(r, 2, "cycle")
    assert "Rup" not in d.text
    hints = [line.split("=")[0] for line in _hint_lines(d)]
    assert hints[0] == ".nodeset v(vw0b)"
    assert hints[1].startswith(".nodeset v(vw") and hints[1].endswith("b)")


def test_hint_lines_precede_the_tran_line_and_follow_the_elements(ctx):
    for end in ("end_load", "restorer", "open"):
        r = ctx.route(family="inv")
        d = ctx.deck(r, 2, "cycle", end=end_spec(ctx.cfg, ctx.catalog, r, end))
        lines = d.text.splitlines()
        tran = next(i for i, line in enumerate(lines) if line.startswith(".tran "))
        hints = [i for i, line in enumerate(lines) if line.startswith((".ic ", ".nodeset "))]
        assert hints and max(hints) < tran
        assert all(line.startswith("*") for line in lines[max(hints) + 1:tran])
        assert lines[tran + 1] == ".control"
        last_element = max(i for i, line in enumerate(lines) if line[:1] in "XRCV")
        assert last_element < min(hints)
        assert "uic" not in lines[tran].lower()


# --- Task 4: every path reaches the tool that reads it ------------------------


def test_include_paths_are_quoted_for_ngspice(ctx, tmp_path):
    net = tmp_path / "my assets" / "cell.spice"
    net.parent.mkdir()
    net.write_text("* a\n")
    d = ctx.deck(ctx.route(end_load=False), 2, netlists={"sg13cmos5l_buf_4": net})
    # ngspice quotes .include; an unquoted path with a space cannot be opened.
    assert f'.include "{net}"' in d.text
    # The Deck still carries the real path, which is what the cache key hashes.
    assert d.includes == (net,)


def test_a_spaced_model_and_osdi_path_is_written_as_one_token(ctx, tmp_path):
    from longhaul.config import ModelLib

    lib = tmp_path / "my models" / "cornerMOSlv.lib"
    osdi = tmp_path / "my osdi" / "psp103.osdi"
    for path in (lib, osdi):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("* asset\n")
    cfg = replace(ctx.cfg, models=(ModelLib(lib, "mos_{corner}"),), osdi=(osdi,))
    t = ctx.deck(ctx.route(), 2, cfg=cfg).text
    lib_line = next(line for line in t.splitlines() if line.startswith(".lib "))
    osdi_line = next(line for line in t.splitlines() if line.startswith("pre_osdi"))
    # ngspice's .lib and pre_osdi parsers split on whitespace and keep quotes,
    # so neither can carry a spaced path: the token must have none.
    assert len(lib_line.split()) == 3 and len(osdi_line.split()) == 2
    assert Path(lib_line.split()[1]).resolve() == lib.resolve()
    assert Path(osdi_line.split()[1]).resolve() == osdi.resolve()


@pytest.mark.slow
def test_a_deck_with_spaced_asset_paths_runs(ctx, tmp_path):
    import shutil

    from longhaul.config import ModelLib
    from longhaul.ngspice import run_with_retry

    assets = tmp_path / "my assets"
    shutil.copytree(ctx.cfg.models[0].path.parent, assets / "models", symlinks=False)
    (assets / "osdi").mkdir(parents=True)
    for path in ctx.cfg.osdi:
        shutil.copy2(path, assets / "osdi" / f"spaced {path.name}")
    shutil.copy2(ctx.cfg.netlists[0], assets / "cells.spice")
    model = assets / "models" / f"spaced {ctx.cfg.models[0].path.name}"
    shutil.copy2(assets / "models" / ctx.cfg.models[0].path.name, model)
    cfg = replace(ctx.cfg, mesh=250.0,
                  models=(ModelLib(model, ctx.cfg.models[0].section),),
                  osdi=tuple(assets / "osdi" / f"spaced {p.name}" for p in ctx.cfg.osdi))
    r = ctx.route(length_um=1000.0, supply_pin_ohms=10.0)
    end = end_spec(cfg, ctx.catalog, r)
    cells = [ctx.catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    deck = ctx.deck(r, 2, cfg=cfg,
                    netlists={c.name: assets / "cells.spice" for c in cells})
    work = tmp_path / "run dir"
    work.mkdir()
    _, out = run_with_retry(lambda t: replace(deck, tstop_s=t) if t else deck, work, None)
    assert "q_rise" in out.values and "q_fall" in out.values


def test_a_non_inverting_restorer_keeps_the_edge(ctx):
    from longhaul.model import EndSpec

    r = ctx.route(family="buf")
    restorer = cell_of(ctx, "buf", 4)
    d = ctx.deck(r, 2, end=EndSpec("restorer", restorer, 3))
    line = next(line for line in d.text.splitlines() if line.startswith("meas tran hi3_rise"))
    assert "rise=1" in line and "fall=1" not in line


# --- auxiliary rail pins -------------------------------------------------------


def _x(deck, tag):
    line = next(line for line in deck.text.splitlines() if line.startswith(f"X{tag} "))
    return line.split()


def _six_deck(pdk, tmp_path, route, n, kind=None, edge="cycle", mesh=None):
    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries

    cfg6 = load_config(six_port_config(tmp_path))
    if mesh is not None:
        cfg6 = replace(cfg6, mesh=mesh)
    cat6 = build_catalog(cfg6, load_libraries(cfg6)[0])
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    end = end_spec(cfg6, cat6, route, kind)
    cells = [cat6.get(route.vth, route.family, route.drive)]
    cells.append(cat6.resolve_predriver(
        route.predriver or cfg6.predriver, route.vth,
        cfg6.end_load_family, cfg6.end_load_drive))
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg6.netlists[0] for c in cells}
    return build_deck(cfg6, pdk.pvt, pdk.th, cat6, route, wire, n, edge,
                      end=end, netlists=netlists, drive_ohms=1000.0)


def test_port_nodes_follow_the_four_port_order(ctx):
    from longhaul.deck import port_nodes

    buf = ctx.catalog.get("std", "buf", 4)  # X A VDD VSS
    assert port_nodes(buf, "i", "o", "p", "g") == ("o", "i", "p", "g")


def test_six_port_repeaters_and_end_load_tie_taps_to_their_rails(pdk, tmp_path):
    r = route(pdk, family="buf", drive=4, supply_pin_ohms=10.0, end_load=True)
    deck = _six_deck(pdk, tmp_path, r, 2)
    x1 = _x(deck, "1")  # ports VPW X VDD A VNW VSS
    assert x1[1] == x1[6] == "vg1" and x1[3] == x1[5] == "vp1" and x1[4] == "in"
    assert x1[2] in ("o1", "w1_0") and x1[7] == "sg13cmos5l_buf_4"
    xl = _x(deck, "L")
    assert xl[1] == xl[6] == "vgL" and xl[3] == xl[5] == "vpL" and xl[2] == "eo"


def test_a_six_port_restorer_and_its_fanout_tie_taps_to_their_rails(pdk, tmp_path):
    r = route(pdk, family="inv", drive=4, supply_pin_ohms=10.0)
    deck = _six_deck(pdk, tmp_path, r, 1, kind="restorer")
    x1 = _x(deck, "1")  # inv_4 unchanged: Y A VDD VSS
    assert x1[3:5] == ["vp1", "vg1"] and x1[2] == "in"
    xr = _x(deck, "R")
    assert xr[1] == xr[6] == "vgR" and xr[3] == xr[5] == "vpR" and xr[2] == "ro"
    for i in range(1, 4):
        xf = _x(deck, f"F_{i}")
        assert xf[1] == xf[6] == "vgF" and xf[3] == xf[5] == "vpF" and xf[4] == "ro"
        assert xf[2] == "eo" and xf[-1] == "sg13cmos5l_inv_2"


def test_zero_supply_ohms_ties_taps_to_the_rail_nodes(pdk, tmp_path):
    r = route(pdk, family="buf", drive=4, supply_pin_ohms=0.0, end_load=True)
    deck = _six_deck(pdk, tmp_path, r, 2)
    x1, xl = _x(deck, "1"), _x(deck, "L")
    assert x1[1] == x1[6] == "0" and x1[3] == x1[5] == "vdd_r"
    assert xl[1] == xl[6] == "0" and xl[3] == xl[5] == "vddl_r"


@pytest.mark.slow
def test_a_six_port_cell_simulates_like_its_four_port_original(ctx, pdk, tmp_path):
    from longhaul.ngspice import run_with_retry

    r = route(pdk, length_um=1000.0, family="buf", drive=4, supply_pin_ohms=10.0,
              end_load=True)
    # A modest mesh on both decks: the comparison is six-vs-four agreement,
    # which the same mesh preserves at a fraction of the runtime.
    four = ctx.deck(r, 2, cfg=replace(ctx.cfg, mesh=250.0))
    six = _six_deck(pdk, tmp_path, r, 2, mesh=250.0)
    results = {}
    for name, deck in (("four", four), ("six", six)):
        work = tmp_path / name
        work.mkdir()
        _, out = run_with_retry(lambda t, d=deck: replace(d, tstop_s=t) if t else d,
                                work, None)
        results[name] = out
    for name in ("at2_rise", "hi1_rise", "q_rise"):
        assert results["six"].values[name] == pytest.approx(
            results["four"].values[name], rel=1e-4)


# --- device model sections by corner and Vth -----------------------------------


def _libs(deck):
    return [line for line in deck.text.splitlines() if line.startswith(".lib ")]


def _vth_deck(pdk, tmp_path, route, n, end=None, edge="cycle", mesh=None):
    cfg = replace(pdk.cfg, models=two_vth_models(tmp_path),
                  **({"mesh": mesh} if mesh is not None else {}))
    cat = two_vth_catalog(pdk.catalog)
    wire = wire_model(pdk.cfg, pdk.pvt, cat, pdk.stack, pdk.rules, route, cap_fn=fake_cap)
    resolved = end if end is not None else end_spec(cfg, cat, route)
    cells = [cat.get(route.vth, route.family, route.drive)]
    if resolved.cell is not None:
        cells.append(resolved.cell)
    netlists = {c.name: pdk.cfg.netlists[0] for c in cells}
    return build_deck(cfg, pdk.pvt, pdk.th, cat, route, wire, n, edge,
                      end=resolved, netlists=netlists, drive_ohms=1000.0)


def test_a_deck_includes_the_sections_of_its_cells_vth(pdk, tmp_path):
    deck = _vth_deck(pdk, tmp_path, route(pdk, vth="lvt"), 2)
    assert [line.split()[-1] for line in _libs(deck)] == ["Corner_SS", "LVT_Devices"]
    assert [m.section for m in deck.models] == ["Corner_SS", "LVT_Devices"]


def test_a_restorer_of_another_vth_brings_its_sections(pdk, tmp_path):
    from longhaul.model import EndSpec

    cat = two_vth_catalog(pdk.catalog)
    end = EndSpec("restorer", cat.get("std", "inv", 2), 3)
    deck = _vth_deck(pdk, tmp_path, route(pdk, vth="lvt"), 1, end=end)
    assert [line.split()[-1] for line in _libs(deck)] == [
        "Corner_SS", "STD_Devices", "LVT_Devices"]


def test_corner_only_models_keep_todays_lib_line(ctx):
    (line,) = _libs(ctx.deck(ctx.route(), 2))
    assert line.endswith(" mos_ss")


@pytest.mark.slow
def test_a_two_section_vth_library_runs_in_ngspice(pdk, ctx, tmp_path):
    from longhaul.ngspice import run_with_retry

    r_std = route(pdk, length_um=1000.0, family="buf", drive=4, supply_pin_ohms=10.0)
    std = ctx.deck(r_std, 2, cfg=replace(ctx.cfg, mesh=250.0))
    lvt = _vth_deck(pdk, tmp_path, replace(r_std, vth="lvt"), 2, mesh=250.0)
    results = {}
    for name, deck in (("std", std), ("lvt", lvt)):
        work = tmp_path / name
        work.mkdir()
        _, out = run_with_retry(lambda t, d=deck: replace(d, tstop_s=t) if t else d,
                                work, None)
        results[name] = out
    assert results["lvt"].values["at2_rise"] == pytest.approx(
        results["std"].values["at2_rise"], rel=1e-4)


@pytest.mark.slow
def test_a_library_view_simulates_like_its_per_cell_file(ctx, tmp_path):
    from longhaul.lpe_library import read_library, write_view
    from longhaul.ngspice import run_with_retry

    r = ctx.route(length_um=1000.0, family="buf", drive=4, supply_pin_ohms=10.0,
                  end_load=True)
    cell = ctx.catalog.get("std", "buf", 4)
    per_cell = ctx.cfg.lpe_prebuilt[0] / "sg13cmos5l_buf_4.spice"
    fast = replace(ctx.cfg, mesh=250.0)
    dir_deck = ctx.deck(r, 2, cfg=fast, netlists={cell.name: per_cell})
    library = read_library(demo_cell_library(tmp_path))
    view = write_view(library, cell.name, cell.subckt_ports, tmp_path / "cache")
    lib_deck = ctx.deck(r, 2, cfg=fast, netlists={cell.name: view})
    results = {}
    for name, deck in (("dir", dir_deck), ("lib", lib_deck)):
        work = tmp_path / name
        work.mkdir()
        _, out = run_with_retry(lambda t, d=deck: replace(d, tstop_s=t) if t else d,
                                work, None)
        results[name] = out
    assert results["lib"].values["at2_rise"] == pytest.approx(
        results["dir"].values["at2_rise"], rel=1e-6)


def test_the_ngspice_meas_lines_are_rendered_from_the_measures(ctx):
    from longhaul.deck import ngspice_meas_line
    from longhaul.measure import Signal

    d = ctx.deck(ctx.route(), 3)
    rendered = [ngspice_meas_line(m) for m in d.measures]
    assert rendered == [line for line in d.text.splitlines() if line.startswith("meas tran ")]
    assert {m.name for m in d.measures} == set(d.names)
    assert d.waveform[0] == Signal("v", "in")


def test_ngspice_renders_window_start_and_fixed_stop():
    from longhaul.deck import ngspice_meas_line
    from longhaul.measure import Crossing, Measure, Signal

    when = Measure("t", "when", targ=Crossing(Signal("v", "a"), 0.5, "rise", after_s=2e-9))
    assert ngspice_meas_line(when) == "meas tran t when v(a)=0.5 rise=1 td=2000p"
    integ = Measure("q", "integ", signal=Signal("i", "VSENSE"), start_s=1e-9, stop_s=3e-9)
    assert ngspice_meas_line(integ) == "meas tran q integ i(vsense) from=1000p to=3000p"
    plain = Measure("t", "when", targ=Crossing(Signal("v", "a"), 0.5, "rise"))
    assert "td=" not in ngspice_meas_line(plain)
    pair = Measure("d", "trig_targ",
                   trig=Crossing(Signal("v", "a"), 0.2, "rise", after_s=1e-9),
                   targ=Crossing(Signal("v", "b"), 0.8, "rise", after_s=1e-9))
    assert ngspice_meas_line(pair) == (
        "meas tran d trig v(a) val=0.2 rise=1 td=1000p targ v(b) val=0.8 rise=1 td=1000p")


def _ir_measures(deck):
    return [m for m in deck.measures if m.name.startswith(("irs_", "ire_", "irp_", "irg_"))]


def test_cycle_deck_ir_measures_buffer(ctx):
    from longhaul.deck import QUIET_S
    from longhaul.measure import Signal

    r = ctx.route()
    d = ctx.deck(r, 3, "cycle")
    ir = _ir_measures(d)
    assert len(ir) == 24  # four per route cell per window (rise and fall)
    by = {m.name: m for m in d.measures}
    vdd = ctx.pvt.voltage
    assert by["irs_1_rise"].targ.signal == Signal("v", "in")
    assert by["irs_1_rise"].targ.level == pytest.approx(0.10 * vdd)
    assert by["irs_1_rise"].targ.edge == "rise"
    assert by["irs_1_rise"].targ.after_s == pytest.approx(QUIET_S + 20e-9)
    assert by["ire_1_rise"].targ.signal == Signal("v", "o1")
    assert by["ire_1_rise"].targ.level == pytest.approx(0.75 * vdd)
    assert by["ire_1_rise"].targ.edge == "rise"
    assert by["irp_1_rise"].kind == "avg"
    assert by["irp_1_rise"].signal == Signal("v", "vp1")
    assert (by["irp_1_rise"].start_at, by["irp_1_rise"].stop_at) == ("irs_1_rise", "ire_1_rise")
    assert by["irg_1_rise"].signal == Signal("v", "vg1")
    assert {m.name for m in ir} <= set(d.optional)


def test_cycle_deck_ir_levels_follow_each_stages_arrival_edge(ctx):
    d = ctx.deck(ctx.route(family="inv", drive=4), 3, "cycle")
    by = {m.name: m for m in d.measures}
    vdd = ctx.pvt.voltage
    assert by["irs_2_rise"].targ.edge == "fall"
    assert by["irs_2_rise"].targ.level == pytest.approx(0.90 * vdd)
    assert by["ire_2_rise"].targ.edge == "rise"
    assert by["ire_2_rise"].targ.level == pytest.approx(0.75 * vdd)
    assert by["irs_2_fall"].targ.edge == "rise"
    assert by["irs_2_fall"].targ.level == pytest.approx(0.10 * vdd)


def test_restorer_is_measured_and_the_load_rail_is_not(ctx):
    from longhaul.measure import Signal

    r = ctx.route(family="inv", drive=4)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = ctx.deck(r, 3, end=end)
    by = {m.name: m for m in d.measures}
    assert by["irp_4_rise"].signal == Signal("v", "vpR")
    assert by["irg_4_rise"].signal == Signal("v", "vgR")
    # The restorer's input is the last stage's end (after its down-via).
    assert by["irs_4_rise"].targ.signal == Signal("v", "p3")
    nodes = set()
    for m in _ir_measures(d):
        for crossing in (m.trig, m.targ):
            if crossing is not None:
                nodes.add(crossing.signal.name)
        if m.signal is not None:
            nodes.add(m.signal.name)
    assert not any(name.startswith(("vpL", "vgL", "vpF", "vgF")) for name in nodes)
    assert "vddl_r" not in nodes and "vddl" not in nodes


def test_zero_pin_ohms_has_no_ir_measures(ctx):
    d = ctx.deck(ctx.route(supply_pin_ohms=0.0), 2)
    assert _ir_measures(d) == []
    assert not [name for name in d.optional if name.startswith("ir")]


# --- deck comments ------------------------------------------------------------


def _comment_deck(ctx, route_, n, *, wire=None, cfg=None, th=None, end=None,
                  max_tran_ns=None, edge="cycle"):
    cfg = cfg or ctx.cfg
    wire = wire or ctx.wire(route_)
    resolved = end if end is not None else end_spec(cfg, ctx.catalog, route_)
    cells = [ctx.catalog.get(route_.vth, route_.family, route_.drive)]
    cells.append(ctx.catalog.resolve_predriver(
        route_.predriver or cfg.predriver, route_.vth,
        cfg.end_load_family, cfg.end_load_drive))
    if resolved.cell is not None:
        cells.append(resolved.cell)
    return build_deck(cfg, ctx.pvt, th or ctx.th, ctx.catalog, route_, wire, n, edge,
                      end=resolved, netlists={c.name: cfg.netlists[0] for c in cells},
                      max_tran_ns=max_tran_ns, drive_ohms=1000.0)


def _nodes_rows(text):
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("* Nodes"))
    rows = []
    for line in lines[start:]:
        if line == "*":
            break
        assert line.startswith("* ") and line[2:11].strip() in ("", "Nodes"), line
        rows.append((line[11:24].strip(), line[24:]))
    return rows


def _expanded_node(token):
    return token.replace("<k>", "1").replace("<i>", "0").replace("<j>", "1")


def _element_nodes(text):
    nodes = set()
    started = False
    for line in text.splitlines():
        if line.startswith("VDD "):
            started = True
        if line.startswith(".nodeset"):
            break
        if not started or not line.strip() or line.startswith("*"):
            continue
        for token in line.split()[1:]:
            if token == "0" or token[0].isdigit() or "=" in token or "(" in token:
                continue
            nodes.add(token)
    return nodes


def test_a_cycle_deck_explains_itself(ctx):
    import longhaul

    r = ctx.route(family="buf", drive=4, length_um=2000.0)
    wire = ctx.wire(r)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = _comment_deck(ctx, r, 2, wire=wire, end=end, max_tran_ns=0.5)
    lines = d.text.splitlines()
    cell = ctx.catalog.get(r.vth, r.family, r.drive)
    assert lines[0].startswith("* longhaul ")
    assert f"* Generated by longhaul {longhaul.__version__}: one probe of a repeated " \
           f"route, cycle input." in lines
    assert "* Comment lines are documentation only; the probe cache key ignores them." in lines
    assert f"* Route    {cell.name} ({r.family}, drive {r.drive}, vth {r.vth}), " \
           f"non-inverting" in lines
    assert f"*          2 stages x 1000 um = 2000 um on {r.layer}, " \
           f"8 mesh pieces per stage (max 125 um)" in lines
    assert f"*          width {wire.width_um:g} um (x{r.width_factor:g} min), " \
           f"spacing {wire.spacing_um:g} um (x{r.spacing_factor:g} min)" in lines
    assert f"*          neighbors: {r.below_layer} below at " \
           f"{r.below_density * 100:g}% density, {r.above_layer} above at " \
           f"{r.above_density * 100:g}% density" in lines
    assert f"* Wire     per um: R {wire.r_ohm_per_um:.4g} ohm, " \
           f"C {wire.c_f_per_um * 1e15:.4g} fF = " \
           f"{wire.c_ground_f_per_um * 1e15:.4g} fF ground + " \
           f"{wire.c_couple_f_per_um * 1e15:.4g} fF coupling" in lines
    assert not any("cap multiplier" in line for line in lines)
    assert "* Vias     1 cut: pin up to Metal4 60 ohm, Metal4 down to pin 60 ohm " \
           "(last stage 60 ohm)" in lines
    assert "* Supply   50 ohm in series with every cell's power pin and ground pin" in lines
    assert end.cell is not None
    assert f"* End      restorer {end.cell.name}, driving a fanout load of " \
           f"{end.fanout} copies" in lines
    assert "* Corner   SS, 1.08 V, 125 C" in lines
    ramp_rise_ps = max_tran_ramp_seconds(ctx.th, "rise", 0.5) * 1e12
    ramp_fall_ps = max_tran_ramp_seconds(ctx.th, "fall", 0.5) * 1e12
    assert f"* Input    rise ramp over {ramp_rise_ps:.4g} ps full swing, fall ramp over " \
           f"{ramp_fall_ps:.4g} ps full swing:" in lines
    assert "*          rise 20-80% and fall 20-80% each take 0.5 ns, the max-transition " \
           "limit (derate 1)" in lines
    assert any(line.startswith("XP ") for line in lines)
    assert "* Measure  delay from in at 50% to the target ro at 50% in each window; " \
           "transitions 20-80%" in lines
    flat_early = " ".join(" ".join(line.lstrip("*").strip() for line in lines
                                   if line.startswith("*")).split())
    assert "50% duty square wave, period 20 ns: two cycles, measured in the second" \
        in flat_early
    assert "left: opposite, phase 0 deg, stagger 0; right: opposite, phase 0 deg, " \
           "stagger 0" in flat_early
    assert "timing launched (neighbors driven by their own sources)" in flat_early
    assert "victim and neighbor wires share" in flat_early and "mesh points" in flat_early
    rows = _nodes_rows(d.text)
    assert [field for field, _desc in rows] == [
        "pre", "in", "o<k>", "vw<j>", "p<k>", "lw<j> rw<j>", "lxw<j>", "rxw<j>",
        "l<k>o r<k>o", "vp<k> vg<k>", "lpre rpre", "ro eo", "vddn", "vdd_r vddl_r"]
    assert "victim wire mesh node" in rows[3][1]

    flat = " ".join(" ".join(line.lstrip("*").strip() for line in lines
                             if line.startswith("*")).split())

    def before(comment, target):
        body = comment.lstrip("* ").strip()
        assert body in flat, comment
        line_at = next(i for i, line in enumerate(lines) if line.startswith(target))
        for i, line in enumerate(lines):
            if line.startswith("*"):
                content = line.lstrip("*").strip()
                if content and (body.startswith(content) or content.startswith(body)):
                    return i < line_at
        raise AssertionError(comment)

    assert before("* Temperature and transistor models: the ss corner section of the "
                  "PDK library", ".option TEMP")
    assert before("* Cell netlist for sg13cmos5l_buf_4, sg13cmos5l_inv_2", ".include ")
    assert before("* Supplies. VDD feeds the route cells", "VDD vdd 0 ")
    assert before("* Stimulus: pre holds its initial level", "VIN pre 0 ")
    assert before("* Stage 1 of 2: X1 (sg13cmos5l_buf_4) drives 1000 um of Metal4 "
                  "from in.", "Rvp1 ")
    assert before("* Restorer XR (sg13cmos5l_inv_2) on the route rail restores the "
                  "polarity;", "RvpR ")
    assert before("* Operating-point hints: each cell output at its settled level "
                  "before the edge.", ".nodeset ")
    assert before("* Transient:", ".tran ")
    assert any(line.startswith("* stop ") for line in lines)
    assert "plus two cycles at 20 ns" in flat
    for note, measure in (
            ("* a_<edge>: in at 50% in the measured window;",
             "meas tran a_rise "),
            ("* q_rise/q_fall: route supply charge over each half-cycle window",
             "meas tran q_rise "),
            ("* i_init: mean route supply current over the quiet window (leakage), amps",
             "meas tran i_init ")):
        assert before(note, measure), note
    assert before("* IR self-drop of cell k: irp_k_rise/irg_k_rise are the mean",
                  "meas tran irs_1_rise ")
    assert before("* One thread per ngspice: longhaul runs several ngspice processes "
                  "at once.", "set num_threads=1")
    assert before("* Load the compiled (OSDI) transistor models.", "pre_osdi ")
    assert before("* Measurements: values in SI units, printed to the log as "
                  "name = value.", "meas tran ")
    assert before("* The waveforms longhaul keeps: in, the delay target and the",
                  "set wr_singlescale")


@pytest.mark.parametrize("variant", [
    "cycle", "restorer", "open", "no-limit", "fixed-step", "inverting"])
def test_comment_lines_are_ascii_and_short(ctx, variant):
    r = ctx.route()
    cfg = ctx.cfg
    kw = {}
    if variant == "cycle":
        kw["max_tran_ns"] = 0.5
    elif variant == "restorer":
        kw["end"] = end_spec(cfg, ctx.catalog, r, "restorer")
    elif variant == "open":
        r = ctx.route(end_load=False)
    elif variant == "no-limit":
        kw["max_tran_ns"] = None
    elif variant == "fixed-step":
        cfg = replace(cfg, tran_step_auto=False, tran_step_ps=5.0)
    elif variant == "inverting":
        r = ctx.route(family="inv", drive=4, end_load=True)
    d = _comment_deck(ctx, r, 2, cfg=cfg, **kw)
    comments = [line for line in d.text.splitlines() if line.lstrip().startswith("*")]
    assert comments
    assert any(line.startswith("* Generated by longhaul") for line in comments)
    for line in comments:
        assert line.startswith("*"), line
        assert line.isascii(), line
        assert len(line) <= 100, line


def test_node_rows_list_only_nodes_in_the_deck(ctx):
    def check(deck, expect=(), forbid=()):
        rows = _nodes_rows(deck.text)
        tokens = {token for field, _desc in rows for token in field.split()}
        elements = _element_nodes(deck.text)
        for field, _desc in rows:
            for token in field.split():
                assert _expanded_node(token) in elements, (token, field)
        for name in expect:
            assert name in tokens, name
        for name in forbid:
            assert name not in tokens, name

    r = ctx.route(family="inv", drive=4)
    restorer = ctx.deck(r, 2, end=end_spec(ctx.cfg, ctx.catalog, r, "restorer"))
    check(restorer, expect=("o<k>", "vw<j>", "p<k>", "vp<k>", "ro", "eo"),
          forbid=("g<k>",))
    open_deck = ctx.deck(ctx.route(), 1, end=end_spec(ctx.cfg, ctx.catalog, ctx.route(), "open"))
    check(open_deck, expect=("in", "vw<j>"),
          forbid=("p<k>", "ro", "eo", "g<k>"))
    wire = replace(ctx.wire(r), via_up_ohm=0.0)
    no_up = _comment_deck(ctx, r, 2, wire=wire)
    check(no_up, expect=("vw<j>", "p<k>"), forbid=("o<k>",))
    no_supply = ctx.deck(ctx.route(supply_pin_ohms=0.0), 2)
    check(no_supply, forbid=("vp<k>", "vg<k>"))


def test_stage_comments_scale_with_stages_not_sections(ctx):
    def count(cfg, n):
        d = _comment_deck(ctx, ctx.route(length_um=2000.0), n, cfg=cfg)
        return sum(1 for line in d.text.splitlines() if line.startswith("*"))

    c8_n2 = count(replace(ctx.cfg, mesh=125.0), 2)
    c16_n2 = count(replace(ctx.cfg, mesh=62.5), 2)
    assert c8_n2 == c16_n2
    c8_n3 = count(replace(ctx.cfg, mesh=125.0), 3)
    c16_n3 = count(replace(ctx.cfg, mesh=62.5), 3)
    assert c8_n3 - c8_n2 == c16_n3 - c16_n2
    assert c8_n3 > c8_n2


def test_variant_comment_wording(ctx):
    r_open = ctx.route()
    open_text = _comment_deck(ctx, r_open, 2,
                              end=end_spec(ctx.cfg, ctx.catalog, r_open, "open")).text
    assert "* End      open: nothing at the far end" in open_text.splitlines()
    assert "* Open end: the last span ends in nothing." in open_text.splitlines()
    assert ("* VDDL is the receiver's rail; the route ends open, so no cell sits on it."
            in open_text.splitlines())
    assert "receiver's cells" not in open_text

    r_load = ctx.route(end_load=True)
    load_text = _comment_deck(ctx, r_load, 2).text
    cell = ctx.catalog.get(r_load.vth, r_load.family, r_load.drive)
    assert f"* End      end load {cell.name} at the far end" in load_text.splitlines()
    assert "* End load: XL (sg13cmos5l_buf_4) at the far end on the load rail; " \
           "its output eo is unloaded." in load_text.splitlines()

    default = _comment_deck(ctx, ctx.route(), 2).text
    ramp_ps = ctx.cfg.stimulus_ramp_ns * 1e3
    flat_default = " ".join(line.lstrip("*").strip() for line in default.splitlines()
                            if line.startswith("*"))
    assert "pre-driver sg13cmos5l_buf_4 (same cell) drives stage 1 input in directly" \
        in flat_default
    assert f"ideal ramp over {ramp_ps:g} ps full swing" in flat_default
    assert "maximum" not in flat_default and "max-transition limit" not in flat_default

    inverting = _comment_deck(ctx, ctx.route(family="inv", drive=4), 2,
                              end=end_spec(ctx.cfg, ctx.catalog,
                                           ctx.route(family="inv", drive=4),
                                           "restorer")).text
    assert "inverting: stage outputs alternate" in inverting
    assert "non-inverting" not in inverting

    fixed = _comment_deck(ctx, ctx.route(), 2,
                          cfg=replace(ctx.cfg, tran_step_auto=False,
                                      tran_step_ps=5.0)).text
    assert "* Transient: 5 ps step (fixed by solve.tran_step)" in fixed.splitlines()

    wire = replace(ctx.wire(ctx.route()), via_up_ohm=0.0, via_down_ohm=0.0,
                   via_down_end_ohm=0.0)
    no_via = _comment_deck(ctx, ctx.route(), 2, wire=wire).text
    assert not any(line.startswith("* Vias") for line in no_via.splitlines())
    assert "Rup1" not in no_via and "Rdn1" not in no_via

    no_supply = ctx.deck(ctx.route(supply_pin_ohms=0.0), 2).text
    assert "* Supply   cell supply pins tied straight to the rails" in \
        no_supply.splitlines()


def test_ngspice_deck_inserts_user_deck_lines_after_tran_and_before_run(ctx):
    plain_lines = ctx.deck(ctx.route(), 2).text.splitlines()
    assert "* User-configured deck lines (spice.deck_lines)." not in plain_lines

    cfg = replace(ctx.cfg, deck_lines=(".option reltol=1e-4", ".option method=gear"))
    lines = _comment_deck(ctx, ctx.route(), 2, cfg=cfg).text.splitlines()
    tran_idx = next(i for i, line in enumerate(lines) if line.startswith(".tran "))
    run_idx = lines.index("run")
    note_idx = lines.index("* User-configured deck lines (spice.deck_lines).")
    assert tran_idx < note_idx < run_idx
    assert lines[note_idx + 1] == ".option reltol=1e-4"
    assert lines[note_idx + 2] == ".option method=gear"


def test_decap_instances_and_per_instance_series_resistors(ctx):
    r_direct = ctx.route(
        decap_cell="sg13cmos5l_decap_4", decap_count=3, decap_pin_ohms=0.0)
    cells = [ctx.catalog.get(r_direct.vth, r_direct.family, r_direct.drive),
             ctx.catalog.resolve_decap("sg13cmos5l_decap_4")]
    end = end_spec(ctx.cfg, ctx.catalog, r_direct)
    if end.cell is not None and end.cell.name not in {c.name for c in cells}:
        cells.append(end.cell)
    netlists = {c.name: ctx.cfg.netlists[0] for c in cells}

    d0 = build_deck(ctx.cfg, ctx.pvt, ctx.th, ctx.catalog, r_direct,
                    ctx.wire(r_direct), 2, "cycle", end=end, netlists=netlists, drive_ohms=1000.0)
    lines0 = d0.text.splitlines()
    for i in range(1, 4):
        assert f"Xd1_{i} vp1 vg1 sg13cmos5l_decap_4" in lines0
    assert not any(" m=3" in line for line in lines0 if line.startswith("Xd1"))
    assert not any(line.startswith("Rvdp1 ") for line in lines0)

    r_ser = ctx.route(
        decap_cell="sg13cmos5l_decap_4", decap_count=3, decap_pin_ohms=60.0)
    d1 = build_deck(ctx.cfg, ctx.pvt, ctx.th, ctx.catalog, r_ser,
                    ctx.wire(r_ser), 2, "cycle", end=end, netlists=netlists, drive_ohms=1000.0)
    lines1 = d1.text.splitlines()
    assert "Rvdp1 vp1 vdp1 20" in lines1
    assert "Rvdg1 vdg1 vg1 20" in lines1
    for i in range(1, 4):
        assert f"Xd1_{i} vdp1 vdg1 sg13cmos5l_decap_4" in lines1
    assert not any(line.startswith(("Xdl", "Xdr")) for line in lines1)

    r_nbr = replace(r_ser, decap_neighbors=True)
    d2 = build_deck(ctx.cfg, ctx.pvt, ctx.th, ctx.catalog, r_nbr,
                    ctx.wire(r_nbr), 2, "cycle", end=end, netlists=netlists, drive_ohms=1000.0)
    lines2 = d2.text.splitlines()
    assert any(line.startswith("Xdl1_") for line in lines2)
    assert any(line.startswith("Xdr1_") for line in lines2)
    assert any(line.startswith("Xdlx1_") for line in lines2)

    # N=1 omits m= multiplier and keeps raw decap_pin_ohms; supply_pin_ohms=0 ties directly.
    r_one = ctx.route(
        decap_cell="auto", decap_count=1, decap_pin_ohms=50.0, supply_pin_ohms=0.0)
    d3 = build_deck(ctx.cfg, ctx.pvt, ctx.th, ctx.catalog, r_one,
                    ctx.wire(r_one), 1, "cycle", end=end, netlists=netlists, drive_ohms=1000.0)
    lines3 = d3.text.splitlines()
    assert "Rvdp1 vdd_r vdp1 50" in lines3
    assert "Rvdg1 vdg1 0 50" in lines3
    assert "Xd1 vdp1 vdg1 sg13cmos5l_decap_4" in lines3
    assert not any(" m=1" in line for line in lines3 if line.startswith("Xd1 "))
    hdr = " ".join(line.lstrip("*").strip() for line in _supply_header(r_nbr, ctx.pvt, decap=cells[1]))
    assert "3x sg13cmos5l_decap_4 decap per stage driver" in hdr
    assert "60 ohm per rail/instance" in hdr
    assert "(victim and neighbors)" in hdr


@pytest.mark.usefixtures("fake_tool_identities")
def test_probe_key_parts_normalizes_decap_aliases_and_zero_count(pdk, tmp_path):
    from conftest import CONFIG
    from longhaul.cache import probe_key_parts
    from longhaul.config import load_config
    from longhaul.tech import load_tech

    cfg = load_config(CONFIG)
    real_tech = load_tech(cfg.path, cache_dir=tmp_path / "cache")
    real_tech.wire_rc_backend = FakeWireRCBackend()
    real_tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
    r_zero_a = route(pdk, decap_count=0, decap_cell="sg13cmos5l_decap_4",
                     decap_pin_ohms=0.0, decap_neighbors=False)
    r_zero_b = route(pdk, decap_count=0, decap_cell="sg13cmos5l_decap_8",
                     decap_pin_ohms=250.0, decap_neighbors=True)
    wire = real_tech.wire(r_zero_a)
    end = end_spec(real_tech.cfg, real_tech.catalog, r_zero_a)
    assert probe_key_parts(real_tech, r_zero_a, 2, wire, end, None) == probe_key_parts(
        real_tech, r_zero_b, 2, wire, end, None)

    r_auto = route(pdk, decap_count=2, decap_cell="auto")
    r_explicit = route(pdk, decap_count=2, decap_cell="sg13cmos5l_decap_4")
    assert probe_key_parts(real_tech, r_auto, 2, wire, end, None) == probe_key_parts(
        real_tech, r_explicit, 2, wire, end, None)


@pytest.mark.slow
def test_decap_count_scales_full_capacitance_under_ideal_cell_reduction(tmp_path):
    """Explicit parallel decap instances avoid ngspice-47 nested subckt m= overwrite.

    Under ideal-cell reduction, sg13cmos5l_decap_8 merges its parallel MOS devices
    with m=2. Expanding decap_count=8 explicitly must match merge_devices=False
    (rather than halving the decap capacitance).
    """
    from conftest import DEMO_CONFIG
    from longhaul.model import default_route
    from longhaul.probe import simulate
    from longhaul.tech import load_tech

    def _run(merge_devices: bool | None):
        sub = tmp_path / ("merged" if merge_devices is None else "unmerged")
        sub.mkdir()
        text = DEMO_CONFIG.read_text()
        if merge_devices is False:
            text = text.replace('algorithm = "ideal-cell"',
                                'algorithm = "ideal-cell"\nmerge_devices = false')
        cfg_path = sub / "demo.toml"
        cfg_path.write_text(text)
        for name in ("ihp-sg13cmos5l", "bin"):
            (sub / name).symlink_to(DEMO_CONFIG.parent / name)
        t = load_tech(cfg_path, sub / "cache")
        r = replace(
            default_route(t.cfg, t.catalog, t.stack),
            family="buf", drive=4, length_um=2000.0,
            supply_pin_ohms=100.0, decap_cell="sg13cmos5l_decap_8",
            decap_count=8, decap_pin_ohms=0.0,
        )
        return simulate(t, r, 2, max_tran_ns=0.5)

    merged = _run(None)
    unmerged = _run(False)
    assert merged.delay_rise_s == pytest.approx(unmerged.delay_rise_s, rel=1e-4, abs=0.0)
    assert merged.delay_fall_s == pytest.approx(unmerged.delay_fall_s, rel=1e-4, abs=0.0)
    assert merged.stage_ir_out_fall_v == pytest.approx(
        unmerged.stage_ir_out_fall_v, rel=1e-3, abs=0.0)


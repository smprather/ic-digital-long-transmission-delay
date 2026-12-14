import re
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from longhaul.deck import (
    SETTLE_TAIL, Deck, auto_tran_step_ps, build_deck, initial_tstop,
    max_tran_ramp_seconds, ramp_seconds, stage_edges, stage_transition_estimates,
)
from longhaul.model import end_spec, wire_model

from helpers import (
    demo_cell_library, fake_cap, route, six_port_config, two_vth_catalog, two_vth_models,
)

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

    def deck(self, route, n_stages, edge="rise", cfg=None, th=None, **kw):
        if "netlists" not in kw:
            # The route cell and its end cell, both mapped to the first PDK netlist.
            cfg_ = cfg or self.cfg
            end = kw.get("end") or end_spec(cfg_, self.catalog, route)
            cells = [self.catalog.get(route.vth, route.family, route.drive)]
            if end.cell is not None:
                cells.append(end.cell)
            kw["netlists"] = {c.name: cfg_.netlists[0] for c in cells}
        return build_deck(cfg or self.cfg, self.pvt, th or self.th, self.catalog, route,
                          self.wire(route), n_stages, edge, **kw)


@pytest.fixture
def ctx(pdk):
    return Ctx(pdk)


def cell_of(ctx, family, drive=4):
    return ctx.catalog.get(ctx.route().vth, family, drive)


def test_ramp_is_31ps(ctx):
    assert ramp_seconds(cell_of(ctx, "buf"), ctx.th, "rise") == pytest.approx(0.0186e-9 / 0.6, rel=1e-9, abs=0.0)


def test_the_input_ramp_follows_the_max_transition(ctx):
    # The limit is in table units; the physical crossing is limit * slew_derate.
    th = ctx.th
    ramp = max_tran_ramp_seconds(th, "rise", 0.1)
    assert ramp == pytest.approx(
        0.1e-9 * th.slew_derate / ((th.slew_upper_rise - th.slew_lower_rise) / 100),
        rel=1e-9, abs=0.0)
    r = ctx.route()
    d = ctx.deck(r, 2, max_tran_ns=0.1)
    assert f"PWL(0 0 1e-10 0 {1e-10 + ramp:.6g} 1.08)" in d.text
    end_cap = cell_of(ctx, ctx.cfg.end_load_family, ctx.cfg.end_load_drive).input_cap_f
    assert d.tstop_s == pytest.approx(initial_tstop(
        ctx.wire(r), r, 2, ramp, cell_of(ctx, r.family, r.drive), end_cap))
    # Without a limit the cell's own minimum slew still sets the ramp.
    assert f"{1e-10 + ramp_seconds(cell_of(ctx, r.family, r.drive), th, 'rise'):.6g}" in \
        ctx.deck(r, 2).text


def test_a_derated_library_puts_the_limit_in_table_units(ctx):
    th = replace(ctx.th, slew_derate=2.0)
    ramp = max_tran_ramp_seconds(th, "rise", 0.1)
    # The physical crossing is twice the table-unit limit.
    assert ramp == pytest.approx(
        0.2e-9 / ((th.slew_upper_rise - th.slew_lower_rise) / 100), rel=1e-9, abs=0.0)
    d = ctx.deck(ctx.route(), 2, th=th, max_tran_ns=0.1)
    assert f"{1e-10 + ramp:.6g}" in d.text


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
    assert d.names == ("delay", "tr_1", "tr_2", "d_1", "d_2", "t_settle", "i_init",
                       "q_route", "irs_1", "ire_1", "irp_1", "irg_1",
                       "irs_2", "ire_2", "irp_2", "irg_2")
    assert d.n_stages == 2
    assert len(re.findall(r"^R1_\d+ ", t, re.M)) == 8
    assert len(re.findall(r"^R2_\d+ ", t, re.M)) == 8
    # The deck writes each value at ~6 significant digits, so a sum of 8 of
    # them carries text-rounding noise (each value's last digit is a few
    # 1e-6 relative); rel=1e-5 is the precision of the text, not a floor
    # that would hide a wrong value.
    assert sum_values(t, r"^R1_\d+ ") == pytest.approx(
        w.r_ohm_per_um * 2500, rel=1e-5, abs=0.0)
    assert sum_values(t, r"^C[ab]1_\d+ ") == pytest.approx(
        w.c_f_per_um * 2500, rel=1e-5, abs=0.0)
    assert re.search(r"^Rup1 o1 w1_0 60", t, re.M)
    assert re.search(r"^Rdn2 w2_8 p2 60", t, re.M)
    # Four route-cell supply resistors (two per stage) and the end load's two.
    assert len(re.findall(r"^Rv[pg]\d+ ", t, re.M)) == 4
    assert re.search(r"^RvpL vddl_r vpL ", t, re.M) and re.search(r"^RvgL vgL 0 ", t, re.M)
    assert "pre_osdi" in t and "mos_ss" in t
    assert re.search(rf"^\.tran {d.tran_step_ps:g}p \S+ 0 {d.tran_step_ps:g}p$", t, re.M)
    assert "\t" not in t and t.endswith(".end\n")
    assert t.index("set num_threads=1") < t.index("pre_osdi")
    assert t.index(".control") < t.index("set num_threads=1")
    assert re.search(r"^XL .*\beo\b", t, re.M) and "p2" in re.search(r"^XL .*$", t, re.M).group()


def test_pi_per_span_gives_four_segments_per_span(ctx):
    cfg = replace(ctx.cfg, pi_per_span=4)
    t = ctx.deck(ctx.route(length_um=3000.0), 3, cfg=cfg).text
    for k in (1, 2, 3):
        assert len(re.findall(rf"^R{k}_\d+ ", t, re.MULTILINE)) == 4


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
    assert "Rdn1" not in d.text and "v(w1_8)" in d.text and "XL" not in d.text


def test_pull_ohms_adds_stage_nodes(ctx):
    t = ctx.deck(ctx.route(), 2, cfg=replace(ctx.cfg, pull_ohms=500.0)).text
    assert re.search(r"^Rpull1 g1 0 500", t, re.M) and re.search(r"^Rpull2 g2 0 500", t, re.M)
    assert re.search(r"^Ca1_0 w1_0 g1 ", t, re.M)


def test_zero_vias_chain_directly(ctx):
    r = ctx.route(layer="Metal1", below_layer="FOX", above_layer="Metal2",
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
    cell = cell_of(ctx, r.family, r.drive)
    ramp = ramp_seconds(cell, ctx.th, "fall")
    end_cap = cell_of(ctx, ctx.cfg.end_load_family, ctx.cfg.end_load_drive).input_cap_f
    assert d.tstop_s == pytest.approx(initial_tstop(w, r, 2, ramp, cell, end_cap))
    assert ctx.deck(r, 2, tstop_s=3e-9).tstop_s == 3e-9
    with pytest.raises(ValueError):
        ctx.deck(r, 0)
    with pytest.raises(ValueError):
        ctx.deck(r, 1, "up")


def test_initial_tstop_covers_the_driver(ctx):
    # buf_1 on a wide (low-R) wire: the driver's R*C dominates the wire's own RC.
    r = ctx.route(family="buf", drive=1, width_factor=10.0, via_cuts=2, end_load=True)
    buf1, end = cell_of(ctx, "buf", 1), cell_of(ctx, "buf", 4)
    c_wire = ctx.wire(r).c_f_per_um * r.length_um
    one = ctx.deck(r, 1).tstop_s
    assert one >= 5 * buf1.drive_ohms * (c_wire + end.input_cap_f)
    # Every earlier stage adds about Rd * C_stage; the last one 5 * Rd * C_stage.
    c4 = c_wire / 4
    assert ctx.deck(r, 4).tstop_s >= buf1.drive_ohms * (
        3 * (c4 + buf1.input_cap_f) + 5 * (c4 + end.input_cap_f))
    assert ctx.deck(replace(r, end_load=False), 1).tstop_s < one
    assert ctx.deck(replace(r, drive=4), 1).tstop_s < one


def test_transition_meas_lines_follow_the_arriving_edge(ctx):
    th, vdd = ctx.th, ctx.pvt.voltage
    t = ctx.deck(ctx.route(family="inv", drive=4, end_load=True), 2, "rise").text
    lo_f, hi_f = th.slew_lower_fall / 100 * vdd, th.slew_upper_fall / 100 * vdd
    lo_r, hi_r = th.slew_lower_rise / 100 * vdd, th.slew_upper_rise / 100 * vdd
    # Stage 1 of an inverter chain falls: trigger on the upper threshold, target the lower.
    assert (f"meas tran tr_1 trig v(p1) val={hi_f:.6g} fall=1 "
            f"targ v(p1) val={lo_f:.6g} fall=1") in t
    assert (f"meas tran tr_2 trig v(p2) val={lo_r:.6g} rise=1 "
            f"targ v(p2) val={hi_r:.6g} rise=1") in t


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
    # Its fanout load belongs to the receiver: one instance with m=, on the load rail.
    assert re.search(r"^XF .* sg13cmos5l_inv_2 m=3$", t, re.M)
    assert re.search(r"^RvpF vddl_r vpF ", t, re.M)
    assert "XL" not in t
    # The delay is measured to the restorer output, and its transition is checked too.
    assert "targ v(ro)" in t
    assert d.names[:5] == ("delay", "tr_1", "tr_2", "tr_3", "tr_4")
    assert d.names[5:9] == ("d_1", "d_2", "d_3", "d_4")
    assert re.search(r"meas tran tr_4 trig v\(ro\)", t)


def test_restorer_delay_uses_the_restorer_output_edge(ctx):
    # inv route, N=3, rising input: the stage ends see fall, rise, fall; the
    # restorer inverts once more, so its output rises.
    r = ctx.route(family="inv", drive=4)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    t = ctx.deck(r, 3, "rise", end=end).text
    assert "targ v(ro) val=0.54 rise=1" in t


def test_explicit_open_end_overrides_the_route_flag(ctx):
    r = ctx.route(end_load=True)
    end = end_spec(ctx.cfg, ctx.catalog, r, "open")
    d = ctx.deck(r, 1, end=end)
    assert d.end.kind == "open" and "XL" not in d.text and "Rdn1" not in d.text
    assert "v(w1_8)" in d.text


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
    est = stage_transition_estimates(w, r, 3, cell, load.input_cap_f)
    assert len(est) == 3 and est[0] == est[1]
    # The last stage drives the end load, whose input pin is smaller than a repeater's.
    assert est[2] < est[0]
    seg = r.length_um / 3
    r_stage = w.r_ohm_per_um * seg + w.via_up_ohm + w.via_down_ohm
    c_stage = w.c_f_per_um * seg
    assert est[0] == exact(cell.drive_ohms * (c_stage + cell.input_cap_f)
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
    # The default 5 mm route sits just under it.
    mid = ctx.deck(ctx.route(length_um=5000.0), 20)
    assert 9.0 <= mid.tran_step_ps <= 10.0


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
        auto_tran_step_ps(ctx.wire(r), r, 20, cell, cell.input_cap_f))


# --- Task 5: the first stop time covers the settle point ----------------------


def test_settle_term_is_part_of_the_estimate(ctx, monkeypatch):
    import longhaul.deck as deck_module

    r = ctx.route(length_um=1000.0)
    w, cell = ctx.wire(r), cell_of(ctx, "buf", 4)
    load = cell_of(ctx, ctx.cfg.end_load_family, ctx.cfg.end_load_drive)
    ramp = ramp_seconds(cell, ctx.th, "rise")
    tstop = initial_tstop(w, r, 4, ramp, cell, load.input_cap_f)
    monkeypatch.setattr(deck_module, "SETTLE_TAIL", 0.0)
    without = initial_tstop(w, r, 4, ramp, cell, load.input_cap_f)
    # The last stage drives the end load, the earlier ones a repeater's pin.
    fastest = min(stage_transition_estimates(w, r, 4, cell, load.input_cap_f))
    assert fastest > 0
    assert tstop - without == pytest.approx(SETTLE_TAIL * fastest, rel=1e-9, abs=0.0)


@pytest.mark.slow
@pytest.mark.parametrize("family,length_um,n_stages", [
    ("inv", 50.0, 2), ("buf", 3000.0, 10), ("buf", 10000.0, 20),
])
def test_first_tstop_covers_the_settle_point(ctx, family, length_um, n_stages, tmp_path):
    from longhaul.ngspice import run_with_retry

    r = ctx.route(family=family, length_um=length_um)
    deck = ctx.deck(r, n_stages)
    _, out = run_with_retry(lambda t: replace(deck, tstop_s=t) if t else deck, tmp_path, None)
    assert out.runs == 1, "the first stop time was too short"
    cell = cell_of(ctx, family, r.drive)
    load = cell_of(ctx, ctx.cfg.end_load_family, ctx.cfg.end_load_drive)
    estimate = initial_tstop(ctx.wire(r), r, n_stages,
                             ramp_seconds(cell, ctx.th, "rise"), cell, load.input_cap_f)
    settle = max(out.values["t_settle"], 0.0)
    assert settle < estimate * 0.95


def test_energy_meas_lines(ctx):
    t = ctx.deck(ctx.route(), 2).text
    vdd = ctx.pvt.voltage
    settle = 0.99 * vdd
    assert f"meas tran t_settle when v(p2)={settle:.6g} rise=1" in t
    assert "meas tran i_init avg i(vsense) from=0 to=100p" in t
    assert "meas tran q_route integ i(vsense) from=100p to=$&t_settle" in t


def test_falling_deck_settle_threshold(ctx):
    t = ctx.deck(ctx.route(), 2, "fall").text
    assert f"meas tran t_settle when v(p2)={0.01 * ctx.pvt.voltage:.6g} fall=1" in t


def test_settle_targets_the_end_of_line_node(ctx):
    r = ctx.route(family="inv", drive=4)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    t = ctx.deck(r, 3, end=end).text
    # The restorer output is the end-of-line node there.
    assert "meas tran t_settle when v(ro)=" in t
    open_end = ctx.deck(ctx.route(end_load=False), 1).text
    assert "meas tran t_settle when v(w1_8)=" in open_end


def test_energy_names_are_required(ctx):
    assert {"t_settle", "q_route", "i_init"} <= set(ctx.deck(ctx.route(), 2).names)


def test_waveform_line(ctx):
    t = ctx.deck(ctx.route(), 2).text
    assert "set wr_singlescale" in t and "set wr_vecnames" in t
    assert "wrdata rise_wave_full.dat" in t
    wr = next(line for line in t.splitlines() if line.startswith("wrdata"))
    assert "v(in)" in wr and "v(p2)" in wr
    # Decimation happens in probe, so the measurements must come first.
    assert t.index("meas tran delay") < t.index("wrdata")


@pytest.mark.slow
def test_one_deck_measures_energy_and_writes_the_full_waveform(ctx, tmp_path):
    from longhaul.ngspice import run_with_retry

    r = ctx.route(length_um=1000.0, supply_pin_ohms=10.0)
    deck = ctx.deck(r, 2)

    def make(tstop):
        return replace(deck, tstop_s=tstop) if tstop else deck

    _, out = run_with_retry(make, tmp_path, None)
    assert out.values["q_route"] > 0 and out.values["t_settle"] > 100e-12
    assert 0 < out.values["i_init"] < 1e-3
    rows = (tmp_path / "rise_wave_full.dat").read_text().splitlines()
    # wr_vecnames writes a header row per vector, then the samples.
    samples = [row for row in rows if len(row.split()) == 3
               and all(part.replace(".", "").replace("-", "").replace("e", "")
                       .replace("+", "").isdigit() for part in row.split())]
    assert len(samples) >= 2
    first = [float(x) for x in samples[0].split()]
    assert first[0] == pytest.approx(0.0, abs=1e-15)
    # The first column is time, the second the input, the third the end of line.
    assert first[1] == pytest.approx(0.0, abs=1e-3)
    assert not (tmp_path / "rise_wave.dat").exists()


def _meas(deck, name):
    return next(line for line in deck.text.splitlines() if line.startswith(f"meas tran {name} "))


def _side(line, side):  # "trig v(n) val=... rise=1" -> that clause
    return line.split(f" {side} ", 1)[1].split(" targ ")[0] if side == "trig" else line.split(" targ ", 1)[1]


@pytest.mark.parametrize("family, n", [("buf", 3), ("inv", 3), ("inv", 2)])
def test_stage_delays_chain_the_stage_ends(ctx, family, n):
    for edge in ("rise", "fall"):
        d = ctx.deck(ctx.route(family=family), n, edge)
        names = d.names
        assert names[1 + n:1 + 2 * n] == tuple(f"d_{k}" for k in range(1, n + 1))
        assert _side(_meas(d, "d_1"), "trig") == _side(_meas(d, "delay"), "trig")
        assert _side(_meas(d, f"d_{n}"), "targ") == _side(_meas(d, "delay"), "targ")
        for k in range(2, n + 1):
            # d_k starts where d_{k-1} ended: same node, level and edge.
            assert _side(_meas(d, f"d_{k}"), "trig") == _side(_meas(d, f"d_{k - 1}"), "targ")
            node = _meas(d, f"tr_{k}").split("trig ")[1].split(" ")[0]
            assert _side(_meas(d, f"d_{k}"), "targ").startswith(node)


def test_a_restorer_adds_its_own_stage_delay(ctx):
    route = ctx.route(family="inv")
    end = end_spec(ctx.cfg, ctx.catalog, route, "restorer")
    d = ctx.deck(route, 3, "rise", end=end)
    assert "d_4" in d.names and _side(_meas(d, "d_4"), "targ").startswith("v(ro)")
    assert _side(_meas(d, "d_4"), "targ") == _side(_meas(d, "delay"), "targ")


def _hint_lines(deck):
    return [line for line in deck.text.splitlines() if line.startswith(".nodeset ")]


def _hint(node, level):
    return f".nodeset v({node})={level:.6g}"


def test_no_line_starts_with_ic(ctx):
    r = ctx.route(family="inv")
    for end in ("end_load", "restorer", "open"):
        d = ctx.deck(r, 2, "rise", end=end_spec(ctx.cfg, ctx.catalog, r, end))
        assert not [line for line in d.text.splitlines() if line.lower().startswith(".ic")]
        assert _hint_lines(d)


@pytest.mark.parametrize("family", ["buf", "inv"])
@pytest.mark.parametrize("edge", ["rise", "fall"])
def test_hint_sets_every_stage_output_to_its_pre_edge_level(ctx, family, edge):
    vdd = ctx.pvt.voltage
    r = ctx.route(family=family)
    d = ctx.deck(r, 3, edge)
    cell = ctx.catalog.get(r.vth, r.family, r.drive)
    arrivals = stage_edges(cell, 3, edge)
    # A stage output arrives as a rise from 0 V, as a fall from VDD.
    expected = [_hint(f"o{k}", 0.0 if arr == "rise" else vdd)
                for k, arr in enumerate(arrivals, start=1)]
    load = end_spec(ctx.cfg, ctx.catalog, r).cell
    last = arrivals[-1] if not load.inverting else {"rise": "fall", "fall": "rise"}[arrivals[-1]]
    expected.append(_hint("eo", 0.0 if last == "rise" else vdd))
    assert _hint_lines(d) == expected


def test_hint_at_an_open_end_has_only_stage_outputs(ctx):
    r = ctx.route(family="inv")
    d = ctx.deck(r, 2, "rise", end=end_spec(ctx.cfg, ctx.catalog, r, "open"))
    assert [line.split("=")[0] for line in _hint_lines(d)] == [
        ".nodeset v(o1)", ".nodeset v(o2)"]


def test_hint_at_a_restorer_end_includes_ro_and_its_fanout(ctx):
    vdd = ctx.pvt.voltage
    r = ctx.route(family="inv")
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = ctx.deck(r, 3, "rise", end=end)
    # Three inverters: o1 falls, o2 rises, o3 falls; ro rises; the fanout falls.
    assert _hint_lines(d) == [_hint("o1", vdd), _hint("o2", 0.0),
                              _hint("o3", vdd), _hint("ro", 0.0),
                              _hint("eo", vdd)]


def test_hint_names_w_k_0_when_there_is_no_up_via(ctx):
    r = ctx.route(layer="Metal1", below_layer="FOX", above_layer="Metal2",
                  length_um=1000, end_load=True)
    d = ctx.deck(r, 2, "rise")
    assert "Rup" not in d.text
    assert [line.split("=")[0] for line in _hint_lines(d)][:2] == [
        ".nodeset v(w1_0)", ".nodeset v(w2_0)"]


def test_hint_lines_precede_the_tran_line_and_follow_the_elements(ctx):
    for end in ("end_load", "restorer", "open"):
        r = ctx.route(family="inv")
        d = ctx.deck(r, 2, "fall", end=end_spec(ctx.cfg, ctx.catalog, r, end))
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
    cfg = replace(ctx.cfg,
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
    assert out.values["delay"] > 0 and out.values["q_route"] > 0


def test_a_non_inverting_restorer_keeps_the_edge(ctx):
    from longhaul.model import EndSpec

    r = ctx.route(family="buf")
    restorer = cell_of(ctx, "buf", 4)
    d = ctx.deck(r, 2, end=EndSpec("restorer", restorer, 3))
    line = next(line for line in d.text.splitlines() if line.startswith("meas tran tr_3"))
    assert "rise=1" in line and "fall=1" not in line


# --- auxiliary rail pins -------------------------------------------------------


def _x(deck, tag):
    line = next(line for line in deck.text.splitlines() if line.startswith(f"X{tag} "))
    return line.split()


def _six_deck(pdk, tmp_path, route, n, kind=None, edge="rise"):
    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries

    cfg6 = load_config(six_port_config(tmp_path))
    cat6 = build_catalog(cfg6, load_libraries(cfg6)[0])
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    end = end_spec(cfg6, cat6, route, kind)
    cells = [cat6.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg6.netlists[0] for c in cells}
    return build_deck(cfg6, pdk.pvt, pdk.th, cat6, route, wire, n, edge,
                      end=end, netlists=netlists)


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
    xr, xf = _x(deck, "R"), _x(deck, "F")
    assert xr[1] == xr[6] == "vgR" and xr[3] == xr[5] == "vpR" and xr[2] == "ro"
    assert xf[1] == xf[6] == "vgF" and xf[3] == xf[5] == "vpF" and xf[4] == "ro"
    assert xf[2] == "eo" and xf[-2:] == ["sg13cmos5l_inv_2", "m=3"]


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
    four = ctx.deck(r, 2)
    six = _six_deck(pdk, tmp_path, r, 2)
    results = {}
    for name, deck in (("four", four), ("six", six)):
        work = tmp_path / name
        work.mkdir()
        _, out = run_with_retry(lambda t, d=deck: replace(d, tstop_s=t) if t else d,
                                work, None)
        results[name] = out
    for name in ("delay", "tr_1", "q_route"):
        assert results["six"].values[name] == pytest.approx(
            results["four"].values[name], rel=1e-4)


# --- device model sections by corner and Vth -----------------------------------


def _libs(deck):
    return [line for line in deck.text.splitlines() if line.startswith(".lib ")]


def _vth_deck(pdk, tmp_path, route, n, end=None, edge="rise"):
    cfg = replace(pdk.cfg, models=two_vth_models(tmp_path))
    cat = two_vth_catalog(pdk.catalog)
    wire = wire_model(pdk.cfg, pdk.pvt, cat, pdk.stack, pdk.rules, route, cap_fn=fake_cap)
    resolved = end if end is not None else end_spec(cfg, cat, route)
    cells = [cat.get(route.vth, route.family, route.drive)]
    if resolved.cell is not None:
        cells.append(resolved.cell)
    netlists = {c.name: pdk.cfg.netlists[0] for c in cells}
    return build_deck(cfg, pdk.pvt, pdk.th, cat, route, wire, n, edge,
                      end=resolved, netlists=netlists)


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
    std = ctx.deck(r_std, 2)
    lvt = _vth_deck(pdk, tmp_path, replace(r_std, vth="lvt"), 2)
    results = {}
    for name, deck in (("std", std), ("lvt", lvt)):
        work = tmp_path / name
        work.mkdir()
        _, out = run_with_retry(lambda t, d=deck: replace(d, tstop_s=t) if t else d,
                                work, None)
        results[name] = out
    assert results["lvt"].values["delay"] == pytest.approx(
        results["std"].values["delay"], rel=1e-4)


@pytest.mark.slow
def test_a_library_view_simulates_like_its_per_cell_file(ctx, tmp_path):
    from longhaul.lpe_library import read_library, write_view
    from longhaul.ngspice import run_with_retry

    r = ctx.route(length_um=1000.0, family="buf", drive=4, supply_pin_ohms=10.0,
                  end_load=True)
    cell = ctx.catalog.get("std", "buf", 4)
    per_cell = ctx.cfg.lpe_prebuilt[0] / "sg13cmos5l_buf_4.spice"
    dir_deck = ctx.deck(r, 2, netlists={cell.name: per_cell})
    library = read_library(demo_cell_library(tmp_path))
    view = write_view(library, cell.name, cell.subckt_ports, tmp_path / "cache")
    lib_deck = ctx.deck(r, 2, netlists={cell.name: view})
    results = {}
    for name, deck in (("dir", dir_deck), ("lib", lib_deck)):
        work = tmp_path / name
        work.mkdir()
        _, out = run_with_retry(lambda t, d=deck: replace(d, tstop_s=t) if t else d,
                                work, None)
        results[name] = out
    assert results["lib"].values["delay"] == pytest.approx(
        results["dir"].values["delay"], rel=1e-6)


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


def _output_node(ctx, route_, k):
    return f"o{k}" if ctx.wire(route_).via_up_ohm > 0 else f"w{k}_0"


def test_lumped_deck_ir_measures_buffer(ctx):
    from longhaul.measure import Signal

    r = ctx.route()
    d = ctx.deck(r, 3, "rise")
    ir = _ir_measures(d)
    assert len(ir) == 12  # four per route cell
    by = {m.name: m for m in d.measures}
    vdd = ctx.pvt.voltage
    assert by["irs_1"].targ.signal == Signal("v", "in")
    assert by["irs_1"].targ.level == pytest.approx(0.10 * vdd)
    assert by["irs_1"].targ.edge == "rise"
    assert by["ire_1"].targ.signal == Signal("v", _output_node(ctx, r, 1))
    assert by["ire_1"].targ.level == pytest.approx(0.75 * vdd)
    assert by["ire_1"].targ.edge == "rise"
    assert by["irp_1"].kind == "avg"
    assert by["irp_1"].signal == Signal("v", "vp1")
    assert (by["irp_1"].start_at, by["irp_1"].stop_at) == ("irs_1", "ire_1")
    assert by["irg_1"].signal == Signal("v", "vg1")
    assert set(d.optional) == {m.name for m in ir}


def test_lumped_deck_ir_levels_follow_each_stages_arrival_edge(ctx):
    d = ctx.deck(ctx.route(family="inv", drive=4), 3, "rise")
    by = {m.name: m for m in d.measures}
    vdd = ctx.pvt.voltage
    assert by["irs_2"].targ.edge == "fall"
    assert by["irs_2"].targ.level == pytest.approx(0.90 * vdd)
    assert by["ire_2"].targ.edge == "rise"
    assert by["ire_2"].targ.level == pytest.approx(0.75 * vdd)


def test_restorer_is_measured_and_the_load_rail_is_not(ctx):
    from longhaul.measure import Signal

    r = ctx.route(family="inv", drive=4)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = ctx.deck(r, 3, end=end)
    by = {m.name: m for m in d.measures}
    assert by["irp_4"].signal == Signal("v", "vpR")
    assert by["irg_4"].signal == Signal("v", "vgR")
    # The restorer's input is the last stage's end (after its down-via).
    assert by["irs_4"].targ.signal == Signal("v", "p3")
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
    assert d.optional == ()


# --- deck comments ------------------------------------------------------------


def _comment_deck(ctx, route_, n, *, wire=None, cfg=None, th=None, end=None,
                  max_tran_ns=None, edge="rise"):
    cfg = cfg or ctx.cfg
    wire = wire or ctx.wire(route_)
    resolved = end if end is not None else end_spec(cfg, ctx.catalog, route_)
    cells = [ctx.catalog.get(route_.vth, route_.family, route_.drive)]
    if resolved.cell is not None:
        cells.append(resolved.cell)
    return build_deck(cfg, ctx.pvt, th or ctx.th, ctx.catalog, route_, wire, n, edge,
                      end=resolved, netlists={c.name: cfg.netlists[0] for c in cells},
                      max_tran_ns=max_tran_ns)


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


def test_a_lumped_deck_explains_itself(ctx):
    import longhaul

    r = ctx.route(family="buf", drive=4, length_um=2000.0)
    wire = ctx.wire(r)
    end = end_spec(ctx.cfg, ctx.catalog, r, "restorer")
    d = _comment_deck(ctx, r, 2, wire=wire, end=end, max_tran_ns=0.5)
    lines = d.text.splitlines()
    cell = ctx.catalog.get(r.vth, r.family, r.drive)
    assert lines[0].startswith("* longhaul ")
    assert f"* Generated by longhaul {longhaul.__version__}: one probe of a repeated " \
           f"route, rise input edge." in lines
    assert "* Comment lines are documentation only; the probe cache key ignores them." in lines
    assert f"* Route    {cell.name} ({r.family}, drive {r.drive}, vth {r.vth}), " \
           f"non-inverting" in lines
    assert f"*          2 stages x 1000 um = 2000 um on {r.layer}, " \
           f"{ctx.cfg.pi_per_span} pi sections per stage" in lines
    assert f"*          width {wire.width_um:g} um (x{r.width_factor:g} min), " \
           f"spacing {wire.spacing_um:g} um (x{r.spacing_factor:g} min)" in lines
    assert f"*          neighbors: {r.below_layer} below at " \
           f"{r.below_density * 100:g}% density, {r.above_layer} above at " \
           f"{r.above_density * 100:g}% density" in lines
    assert f"* Wire     per um: R {wire.r_ohm_per_um:.4g} ohm, " \
           f"C {wire.c_f_per_um * 1e15:.4g} fF = " \
           f"{wire.c_ground_f_per_um * 1e15:.4g} fF ground + " \
           f"{wire.c_couple_f_per_um * 1e15:.4g} fF coupling" in lines
    # The multiplier scales ground and coupling alike; the line undoes it on both.
    m = r.cap_multiplier
    assert m != 1
    assert f"*          x {m:g} cap multiplier on both (extracted: " \
           f"{wire.c_ground_f_per_um / m * 1e15:.4g} fF ground + " \
           f"{wire.c_couple_unscaled_f_per_um * 1e15:.4g} fF coupling)" in lines
    assert "* Vias     1 cut: pin up to Metal4 60 ohm, Metal4 down to pin 60 ohm " \
           "(last stage 60 ohm)" in lines
    assert "* Supply   50 ohm in series with every cell's power pin and ground pin" in lines
    assert end.cell is not None
    assert f"* End      restorer {end.cell.name}, driving a fanout load of " \
           f"{end.fanout} copies" in lines
    assert "* Corner   SS, 1.08 V, 125 C" in lines
    ramp_ps = max_tran_ramp_seconds(ctx.th, "rise", 0.5) * 1e12
    assert f"* Input    rise ramp over {ramp_ps:.4g} ps full swing: " \
           f"20-80% takes 0.5 ns," in lines
    assert "*          the max-transition limit (derate 1)" in lines
    assert "* Measure  delay from in at 50% to the target ro at 50%; " \
           "transitions 20-80%" in lines
    rows = _nodes_rows(d.text)
    assert [field for field, _desc in rows] == [
        "in", "o<k>", "w<k>_<i>", "p<k>", "vp<k> vg<k>", "ro eo", "vdd_r vddl_r"]
    assert "i = 0..8" in rows[2][1]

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
    assert before("* Stimulus: in holds 0 V for the 100 ps quiet window (i_init), "
                  "then ramps to 1.08 V.", "VIN in 0 ")
    assert before("* Stage 1 of 2: X1 (sg13cmos5l_buf_4) drives 1000 um of Metal4 "
                  "from in.", "Rvp1 ")
    assert before("* Restorer XR (sg13cmos5l_inv_2) on the route rail restores the "
                  "polarity;", "RvpR ")
    assert before("* Operating-point hints: each cell output at its settled level "
                  "before the edge.", ".nodeset ")
    assert before("* Transient: 10 ps step (auto: the fastest stage's estimated "
                  "transition / 20, clamped to 1-10 ps)", ".tran ")
    assert any(line.startswith("* stop ") for line in lines)
    assert "estimated from the route; longhaul doubles it and reruns if a " \
           "measurement is missing." in flat
    for note, measure in (
            (("* tr_k: transition at each stage end (ro for the restorer), "
              "20-80% of 1.08 V, seconds"), "meas tran tr_1 "),
            (("* delay: in at 50% to the target ro at 50%; d_k: each stage's share, "
              "they sum to delay"), "meas tran delay "),
            ("* t_settle: when the target has covered 99% of its swing",
             "meas tran t_settle "),
            ("* i_init: mean route supply current over the quiet window (leakage), amps",
             "meas tran i_init "),
            (("* q_route: route supply charge from the edge to t_settle, coulombs; "
              "energy = VDD x q_route less leakage"), "meas tran q_route ")):
        assert before(note, measure), note
    assert before("* IR self-drop of cell k: irp_k/irg_k are the mean power/ground pin "
                  "voltages", "meas tran irs_1 ")
    assert before("* One thread per ngspice: longhaul runs several ngspice processes "
                  "at once.", "set num_threads=1")
    assert before("* Load the compiled (OSDI) transistor models.", "pre_osdi ")
    assert before("* Measurements: values in SI units, printed to the log as "
                  "name = value.", "meas tran ")
    assert before("* The waveforms longhaul keeps: in and the delay target, "
                  "undecimated.", "set wr_singlescale")


@pytest.mark.parametrize("variant", [
    "lumped", "restorer", "open", "no-limit", "fixed-step", "inverting"])
def test_comment_lines_are_ascii_and_short(ctx, variant):
    r = ctx.route()
    cfg = ctx.cfg
    kw = {}
    if variant == "lumped":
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
    check(restorer, expect=("o<k>", "w<k>_<i>", "p<k>", "vp<k>", "ro", "eo"),
          forbid=("g<k>",))
    open_deck = ctx.deck(ctx.route(end_load=False), 1)
    check(open_deck, expect=("in", "w<k>_<i>"),
          forbid=("p<k>", "ro", "eo", "g<k>"))
    wire = replace(ctx.wire(r), via_up_ohm=0.0)
    no_up = _comment_deck(ctx, r, 2, wire=wire)
    check(no_up, expect=("w<k>_<i>", "p<k>"), forbid=("o<k>",))
    no_supply = ctx.deck(ctx.route(supply_pin_ohms=0.0), 2)
    check(no_supply, forbid=("vp<k>", "vg<k>"))
    pulled = ctx.deck(ctx.route(), 2, cfg=replace(ctx.cfg, pull_ohms=500.0))
    check(pulled, expect=("g<k>",))


def test_stage_comments_scale_with_stages_not_sections(ctx):
    def count(cfg, n):
        d = _comment_deck(ctx, ctx.route(length_um=2000.0), n, cfg=cfg)
        return sum(1 for line in d.text.splitlines() if line.startswith("*"))

    c8_n2 = count(replace(ctx.cfg, pi_per_span=8), 2)
    c16_n2 = count(replace(ctx.cfg, pi_per_span=16), 2)
    assert c8_n2 == c16_n2
    c8_n3 = count(replace(ctx.cfg, pi_per_span=8), 3)
    c16_n3 = count(replace(ctx.cfg, pi_per_span=16), 3)
    assert c8_n3 - c8_n2 == c16_n3 - c16_n2
    assert c8_n3 > c8_n2


def test_variant_comment_wording(ctx):
    r_open = ctx.route(end_load=False)
    open_text = _comment_deck(ctx, r_open, 2).text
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

    no_limit = _comment_deck(ctx, ctx.route(), 2, max_tran_ns=None).text
    slew_ps = ctx.catalog.get("std", "buf", 4).min_slew_rise_in * \
        ctx.th.time_unit_s * 1e12
    flat_no_limit = " ".join(line.lstrip("*").strip() for line in no_limit.splitlines()
                             if line.startswith("*"))
    assert "the cell's minimum characterized input slew" in flat_no_limit
    assert f"{slew_ps:.4g} ps (20-80%)" in flat_no_limit
    assert "max-transition limit" not in flat_no_limit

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

    pulled = ctx.deck(ctx.route(), 2, cfg=replace(ctx.cfg, pull_ohms=500.0)).text
    assert any("Rpull1" in line and "500 ohm" in line
               for line in pulled.splitlines())

"""The active (cycle) circuit: three wires on a common mesh."""

import itertools
from dataclasses import replace

import pytest
from helpers import fake_cap
from helpers import route as make_route

from longhaul.active_deck import (
    CYCLE,
    CycleTiming,
    build_active_circuit,
    derive_cycle,
    edge_view,
    mesh_positions,
)
from longhaul.deck import QUIET_S, render_ngspice
from longhaul.measure import Signal
from longhaul.model import end_spec, wire_model
from longhaul.sides import Aggressor, SideRoutes


def _circuit(pdk, sides, n=3, length=300.0, layer="Metal4", width_factor=1.0,
             below_scale=1.0, above_scale=1.0, cfg=None, kind=None, max_tran_ns=None,
             vdd_boost_pct=0.0, shielded=False):
    cfg = cfg or pdk.cfg
    route = replace(make_route(pdk), layer=layer, length_um=length,
                    width_factor=width_factor, below_scale=below_scale,
                    above_scale=above_scale, sides=sides, shielded=shielded,
                    vdd_boost_pct=vdd_boost_pct)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    end = end_spec(pdk.cfg, pdk.catalog, route, kind)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    circuit = build_active_circuit(
        cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, n, end=end,
        netlists={c.name: pdk.cfg.netlists[0] for c in cells}, max_tran_ns=max_tran_ns, drive_ohms=1000.0)
    return circuit, wire


def _parts(circuit, prefix):
    return [line.split() for line in circuit.elements
            if line.split()[0].startswith(prefix)]


def _cap_sum(circuit, prefix):
    return sum(float(p[3]) for p in _parts(circuit, prefix) if p[0].startswith("C"))


def _pwl_points(line):
    inside = line[line.index("PWL(") + 4:line.rindex(")")]
    values = [float(x) for x in inside.split()]
    return list(zip(values[0::2], values[1::2]))


def _edge_starts(points):
    return [points[i][0] for i in range(len(points) - 1)
            if points[i][1] != points[i + 1][1]]


def test_timing_windows():
    t = CycleTiming(1e-10, 20e-9)
    assert t.window("rise") == pytest.approx((20.1e-9, 30.1e-9))
    assert t.window("fall") == pytest.approx((30.1e-9, 40.1e-9))
    assert t.tstop_s == pytest.approx(40.1e-9)


@pytest.mark.parametrize("length,stage,staggers,taps,piece,expected", [
    (300.0, 100.0, (0.0,), (), 1000.0, (0, 100, 200, 300)),
    (300.0, 100.0, (0.5,), (), 1000.0, (0, 50, 100, 150, 200, 250, 300)),
    (300.0, 100.0, (0.0,), (0, 50, 100, 150, 200, 250, 300), 1000.0,
     (0, 50, 100, 150, 200, 250, 300)),
    (100.0, 100.0, (0.0,), (0, 100), 30.0, (0, 25, 50, 75, 100)),
])
def test_mesh_positions(length, stage, staggers, taps, piece, expected):
    assert mesh_positions(length, stage, staggers, taps, piece) == pytest.approx(expected)


def test_every_victim_span_keeps_four_pieces(pdk):
    # Stagger marks and shield taps subdivide the mesh further, but no victim
    # span may drop below four pieces with a 25 um max piece on 100 um stages.
    sides = SideRoutes(20.0, mode="opposite", stagger=0.5)
    cfg = replace(pdk.cfg, mesh=25.0)
    circuit, _wire = _circuit(pdk, sides, cfg=cfg, shielded=True)
    taps = tuple(i * cfg.shield_tap_um
                 for i in range(int(300.0 // cfg.shield_tap_um) + 1)) + (300.0,)
    positions = mesh_positions(300.0, 100.0, (0.5,), taps, 100.0 / 4)
    assert len(_parts(circuit, "Rvw")) == len(positions) - 1

    def at(x):
        return min(range(len(positions)), key=lambda i: abs(positions[i] - x))

    for k in range(3):
        assert at((k + 1) * 100.0) - at(k * 100.0) >= 4


def test_capacitance_totals(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    circuit, wire = _circuit(pdk, sides)
    length = 300.0
    couple_half = wire.c_couple_f_per_um / 2
    assert _cap_sum(circuit, "Cgvw") == pytest.approx(
        wire.c_ground_f_per_um * length, rel=1e-9)
    for prefix in ("Cllw", "Clrw", "Cllxw", "Clrxw"):
        assert _cap_sum(circuit, prefix) == pytest.approx(
            couple_half * length, rel=1e-6, abs=0.0)
    # Both neighbors have outer routes, so each neighbor wire's ground cap is
    # the victim's ground cap; each outer route carries the extra couple_half.
    for side in ("l", "r"):
        assert _cap_sum(circuit, f"Cg{side}w") == pytest.approx(
            wire.c_ground_f_per_um * length, rel=1e-6, abs=0.0)
        assert _cap_sum(circuit, f"Cg{side}xw") == pytest.approx(
            (wire.c_ground_f_per_um + couple_half) * length, rel=1e-6, abs=0.0)


def test_below_scale_scales_only_ground_terms(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    plain, _w1 = _circuit(pdk, sides)
    scaled, _w2 = _circuit(pdk, sides, below_scale=1.5)
    for prefix in ("Cllw", "Clrw", "Cllxw"):
        assert _cap_sum(scaled, prefix) == pytest.approx(_cap_sum(plain, prefix), rel=1e-12)
    assert _cap_sum(scaled, "Cgvw") == pytest.approx(1.5 * _cap_sum(plain, "Cgvw"), rel=1e-12)


def test_outer_routes_follow_same_and_opposite_neighbors(pdk):
    for mode in ("same", "opposite"):
        circuit, _wire = _circuit(pdk, SideRoutes(20.0, mode=mode))
        assert any("lxw" in line for line in circuit.elements)
        assert any("rxw" in line for line in circuit.elements)

    quiet = SideRoutes(20.0, mode="static0")
    circuit, _wire = _circuit(pdk, quiet)
    assert not any("xw" in line for line in circuit.elements)
    shielding, _wire = _circuit(pdk, SideRoutes(20.0), shielded=True)
    assert not any("xw" in line for line in shielding.elements)


def test_an_outer_route_copies_the_victim_chain(pdk):
    sides = SideRoutes(20.0, mode="opposite", stagger=0.5)
    circuit, _wire = _circuit(pdk, sides)
    first = next(line.split() for line in circuit.elements
                 if line.split()[0] == "Xlx1")
    assert "in" in first[1:-1]

    positions = mesh_positions(300.0, 100.0, (0.5,), (), 100.0 / 8)
    victim_at = [next(i for i, p in enumerate(positions) if abs(p - k * 100.0) < 1e-9)
                 for k in range(3)]
    ups = _parts(circuit, "Ruplx")
    assert len(ups) == 3
    assert [p[2] for p in ups] == [f"lxw{j}b" for j in victim_at]

    supply = [line.split() for line in circuit.elements
              if line.split()[0] in ("Rvplx1", "Rvplx2", "Rvplx3")]
    assert len(supply) == 3 and all(p[1] == "vddn" for p in supply)


def _outer_cell_lines(circuit, side):
    return [line.split() for line in circuit.elements
            if line.split()[0].startswith((f"X{side}x", f"Rvp{side}x", f"Rvg{side}x"))]


def test_outer_route_copies_the_victim_end(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    loaded, _wire = _circuit(pdk, sides, kind="end_load")
    lines = _outer_cell_lines(loaded, "l")
    assert any(p[0] == "XlxL" for p in lines)
    assert any(p[0] == "RvplxL" and p[1] == "vddn" for p in lines)
    assert not any("vdd_r" in p or "vddl_r" in p for p in lines)

    restored, _wire = _circuit(pdk, sides, kind="restorer")
    lines = _outer_cell_lines(restored, "l")
    assert any(p[0] == "XlxR" and p[1] == "vddn" or p[0] == "RvplxR" and p[1] == "vddn"
               for p in lines)
    fanout = [line for line in restored.elements if line.split()[0].startswith("XlxF_")]
    assert len(fanout) == pdk.cfg.restore_fanout
    assert all(not line.split()[-1].startswith("m=") for line in fanout)
    assert any(p[0] == "RvplxF" and p[1] == "vddn" for p in lines)
    assert not any("vdd_r" in p or "vddl_r" in p for p in lines)


def test_the_outer_end_cell_sits_behind_the_last_via_like_the_victims(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    for kind, tag in (("end_load", "L"), ("restorer", "R")):
        circuit, wire = _circuit(pdk, sides, kind=kind)
        assert wire.via_down_end_ohm > 0
        victim = next(line.split() for line in circuit.elements
                      if line.split()[0] == f"X{tag}")
        outer = next(line.split() for line in circuit.elements
                     if line.split()[0] == f"Xlx{tag}")
        assert "p3" in victim
        assert "lxp3" in outer


def test_the_cycle_waveform_saves_both_outer_far_ends(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    circuit, _wire = _circuit(pdk, sides)
    positions = mesh_positions(300.0, 100.0, (0.0,), (), 100.0 / 8)
    last = len(positions) - 1
    assert circuit.waveform[6] == Signal("v", f"lxw{last}")
    assert circuit.waveform[7] == Signal("v", f"rxw{last}")
    assert any(line.startswith("Vlsrc ") for line in circuit.elements)
    assert any(line.startswith("Vrsrc ") for line in circuit.elements)


def test_aggressor_repeater_positions(pdk):
    sides = SideRoutes(20.0, mode="opposite", stagger=0.5)
    circuit, _wire = _circuit(pdk, sides)
    positions = mesh_positions(300.0, 100.0, (0.5,), (), 100.0 / 8)
    ups = [p for p in _parts(circuit, "Rupl") if p[0] in ("Rupl1", "Rupl2", "Rupl3")]
    assert len(ups) == 3
    landed = [positions[int(p[2][2:].removesuffix("b"))] for p in ups]
    assert landed == pytest.approx([50.0, 150.0, 250.0])
    aligned, _w = _circuit(pdk, SideRoutes(20.0, mode="opposite"))
    assert len([p for p in _parts(aligned, "Rupl")
                if p[0] in ("Rupl1", "Rupl2", "Rupl3")]) == 3
    assert len([p for p in _parts(aligned, "Rupr")
                if p[0] in ("Rupr1", "Rupr2", "Rupr3")]) == 3
    assert not _parts(aligned, "Rdnl1")
    first = next(line.split() for line in aligned.elements
                 if line.split()[0] == "Xl1")
    assert "lsrc" in first[1:-1]


def test_stagger_half_with_one_stage(pdk):
    sides = SideRoutes(20.0, mode="opposite", stagger=0.5)
    circuit, _wire = _circuit(pdk, sides, n=1)
    assert len([l for l in circuit.elements if l.split()[0] == "Xl1"]) == 1
    down = _parts(circuit, "Rdnl1")
    assert len(down) == 1 and down[0][1].startswith("lw")
    up = _parts(circuit, "Rupl1")
    assert len(up) == 1 and up[0][2].endswith("b")


def test_shield_taps(pdk):
    sides = SideRoutes(20.0)
    short, _wire = _circuit(pdk, sides, n=1, length=30.0, shielded=True,
                            cfg=replace(pdk.cfg, shield_tap_um=15.0, mesh=15.0))
    # Shorter than one tap interval: tied at A and B only, nothing between.
    for side in ("l", "r"):
        assert _parts(short, f"R{side}w") == []
        assert all(p[2] == "0" for p in _parts(short, f"C{side}lw"))
        assert f"V{side}src {side}src 0 0" in short.elements
        assert f"V{side}far {side}far 0 0" in short.elements
    cfg = replace(pdk.cfg, mesh=25.0)  # 25 um pieces on a 50 um stage
    long, _w = _circuit(pdk, sides, n=3, length=150.0, shielded=True, cfg=cfg)
    for side in ("l", "r"):
        series = _parts(long, f"R{side}w")
        grounded = [p for p in series if "0" in p[1:3]]
        assert grounded and len(grounded) == 6
        assert all(p[1] != p[2] for p in series)  # no 0-to-0 resistor


def test_static0_source_is_dc_zero(pdk):
    sides = SideRoutes(20.0, mode="static0")
    circuit, _wire = _circuit(pdk, sides)
    assert "Vlsrc lsrc 0 0" in circuit.elements
    assert "Vrsrc rsrc 0 0" in circuit.elements
    assert any(line.split()[0] == "Xl1" for line in circuit.elements)  # still driven
    assert any(line.split()[0] == "Xr1" for line in circuit.elements)


def test_phase_shifts_the_aggressor_edges(pdk):
    plain = SideRoutes(20.0, mode="same", phase_deg=0.0)
    circuit, _wire = _circuit(pdk, plain)
    victim = _edge_starts(_pwl_points(
        next(l for l in circuit.elements if l.startswith("VIN "))))
    for side in ("l", "r"):
        aggressor = _edge_starts(_pwl_points(
            next(l for l in circuit.elements if l.startswith(f"V{side}src "))))
        assert aggressor == pytest.approx(victim)
    shifted = SideRoutes(20.0, mode="same", phase_deg=180.0)
    circuit, _wire = _circuit(pdk, shifted)
    for side in ("l", "r"):
        points = _pwl_points(next(
            l for l in circuit.elements if l.startswith(f"V{side}src ")))
        assert _edge_starts(points) == pytest.approx([s + 10e-9 for s in victim])
        assert _edge_starts(points)[-1] == pytest.approx(QUIET_S + 40e-9)
        times = [t for t, _v in points]
        assert all(b > a for a, b in itertools.pairwise(times))


def test_opposite_polarity_inverts_the_source(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    circuit, _wire = _circuit(pdk, sides)
    victim = _pwl_points(next(l for l in circuit.elements if l.startswith("VIN ")))
    for side in ("l", "r"):
        aggressor = _pwl_points(next(
            l for l in circuit.elements if l.startswith(f"V{side}src ")))
        assert [t for t, _v in aggressor] == pytest.approx([t for t, _v in victim])
        assert [v for _t, v in aggressor] == pytest.approx(
            [pdk.pvt.voltage - v for _t, v in victim])


def test_a_boosted_supply_raises_every_rail_source_and_threshold(pdk):
    from longhaul.model import applied_vdd

    sides = SideRoutes(20.0, mode="opposite")
    plain, _w = _circuit(pdk, sides)
    boosted, _w2 = _circuit(pdk, sides, vdd_boost_pct=6.0)
    applied = applied_vdd(pdk.pvt.voltage, 6.0)
    assert applied == pytest.approx(1.06 * pdk.pvt.voltage)

    def rail_value(circuit, name):
        (line,) = [e for e in circuit.elements if e.split()[0] == name]
        return float(line.split()[-1])

    for name in ("VDD", "VDDL", "VDDN"):
        assert rail_value(boosted, name) == pytest.approx(applied, rel=1e-9)
        assert rail_value(plain, name) == pytest.approx(pdk.pvt.voltage, rel=1e-9)
    # The stimulus and both launched neighbor sources swing to the applied
    # supply (the opposite neighbor inverts, so it starts there).
    for prefix in ("VIN", "Vlsrc", "Vrsrc"):
        line = next(e for e in boosted.elements if e.startswith(prefix + " "))
        levels = [v for _t, v in _pwl_points(line)]
        assert max(levels) == pytest.approx(applied, rel=1e-4)
    # Nodesets sit at the applied levels the arrivals imply.
    plain_levels = {lv for _n, lv in plain.nodesets}
    boosted_levels = {lv for _n, lv in boosted.nodesets}
    assert boosted_levels == {0.0, applied}
    assert plain_levels == {0.0, pdk.pvt.voltage}
    # Every crossing threshold scales with the swing.
    plain_levels_by_name = {m.name: m.targ.level for m in plain.measures
                            if m.targ is not None}
    for m in boosted.measures:
        if m.targ is not None:
            assert m.targ.level == pytest.approx(
                1.06 * plain_levels_by_name[m.name], rel=1e-9)
    # The header says so, with the Liberty voltage beside the applied one
    # (comment-unwrapped: the comment wrapper may break lines).
    header = " ".join(line.lstrip("*").strip() for line in boosted.header)
    assert "boosted 6%" in header
    assert "1.1448 V" in header and "1.08 V" in header
    assert "Liberty tables read directly at 1.08 V" in header
    assert "extrapolat" not in header.lower()


def test_an_unboosted_supply_header_is_unchanged(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    plain, _w = _circuit(pdk, sides)
    assert "boosted" not in "\n".join(plain.header)
    (vdd,) = [e for e in plain.elements if e.split()[0] == "VDD"]
    assert float(vdd.split()[-1]) == pytest.approx(pdk.pvt.voltage, rel=1e-9)


def test_measures_are_windowed_and_optional(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    circuit, _wire = _circuit(pdk, sides)
    assert circuit.edge == CYCLE
    timing = CycleTiming(QUIET_S, 20e-9)
    crossings = [m for m in circuit.measures if m.kind == "when"]
    assert {m.name for m in crossings} <= set(circuit.optional)
    for m in crossings:
        assert m.targ is not None
        if m.name.startswith("pre"):
            # Settling from the first cycle's falling input, before the rise window.
            assert m.targ.after_s == pytest.approx(timing.t0_s + 0.5 * timing.period_s)
            continue
        edge = "rise" if m.name.endswith("_rise") else "fall"
        assert m.targ.after_s == pytest.approx(timing.window(edge)[0])
    assert {m.name for m in crossings if m.name.startswith("pre")} == {
        f"pre{k}" for k in range(1, circuit.n_stages + 1)} | (
        {f"pre{circuit.n_stages + 1}"} if circuit.end.kind == "restorer" else set())
    assert "q_rise" not in circuit.optional and "q_fall" not in circuit.optional
    assert "i_init" not in circuit.optional
    q_rise = next(m for m in circuit.measures if m.name == "q_rise")
    assert (q_rise.start_s, q_rise.stop_s) == pytest.approx(
        (*timing.window("rise"),))
    assert circuit.tstop_s == pytest.approx(timing.tstop_s)



def _cycle_values():
    ns = 1e-9
    return {
        "a_rise": 20.5 * ns, "lo1_rise": 21 * ns, "hi1_rise": 22 * ns, "at1_rise": 21.5 * ns,
        "lo2_rise": 23 * ns, "hi2_rise": 24.5 * ns, "at2_rise": 24 * ns,
        "a_fall": 30.6 * ns, "lo1_fall": 31 * ns, "hi1_fall": 32 * ns, "at1_fall": 31.4 * ns,
        "lo2_fall": 33 * ns, "hi2_fall": 34.2 * ns, "at2_fall": 33.8 * ns,
        "q_rise": 3e-12, "q_fall": 4e-12, "i_init": 5e-9,
    }


def test_derive_cycle_matches_the_lumped_definitions():
    values = derive_cycle(_cycle_values(), CycleTiming(QUIET_S, 20e-9), 2)
    assert values.infeasible is None
    rise = values.edges["rise"]
    assert rise["delay"] == pytest.approx(3.5e-9)
    assert rise["tr_1"] == pytest.approx(1e-9)
    assert rise["tr_2"] == pytest.approx(1.5e-9)
    assert rise["d_1"] == pytest.approx(1e-9)
    assert rise["d_2"] == pytest.approx(2.5e-9)
    assert rise["d_1"] + rise["d_2"] == pytest.approx(rise["delay"])
    fall = values.edges["fall"]
    assert fall["delay"] == pytest.approx(3.2e-9)
    assert fall["tr_1"] == pytest.approx(1e-9)
    assert fall["d_1"] == pytest.approx(0.8e-9)
    assert values.charge_c == {"rise": 3e-12, "fall": 4e-12}
    assert values.i_init_a == pytest.approx(5e-9)


def test_a_missing_crossing_is_infeasible():
    values = _cycle_values()
    del values["at2_fall"]
    derived = derive_cycle(values, CycleTiming(QUIET_S, 20e-9), 2)
    assert derived.edges == {}
    assert derived.infeasible is not None
    assert derived.infeasible.startswith(
        "fall-input window: stage 2 end does not reach the delay target by 40.1 ns")


def test_a_late_crossing_is_infeasible():
    values = _cycle_values()
    values["hi1_rise"] = 31e-9  # after the rise window ends at 30.1 ns
    derived = derive_cycle(values, CycleTiming(QUIET_S, 20e-9), 2)
    assert derived.edges == {}
    assert derived.infeasible is not None
    assert derived.infeasible.startswith(
        "rise-input window: stage 1 end does not reach the slew band by 30.1 ns")


def test_rise_problems_are_reported_first():
    values = _cycle_values()
    del values["at1_rise"]
    del values["at1_fall"]
    derived = derive_cycle(values, CycleTiming(QUIET_S, 20e-9), 2)
    assert derived.infeasible is not None
    assert derived.infeasible.startswith("rise-input window: stage 1 end")
    values = _cycle_values()
    del values["a_rise"]
    derived = derive_cycle(values, CycleTiming(QUIET_S, 20e-9), 2)
    assert derived.infeasible is not None
    assert derived.infeasible.startswith(
        "rise-input window: the input does not reach the input threshold by 30.1 ns")
    values = _cycle_values()  # no stage-3 crossings at all: the restorer is missing
    derived = derive_cycle(values, CycleTiming(QUIET_S, 20e-9), 3, restorer=True)
    assert derived.infeasible is not None
    assert derived.infeasible.startswith("rise-input window: the restorer output")


def test_edge_view_names_match_the_lumped_deck(pdk):
    from longhaul.deck import deck_from_circuit, render_ngspice

    circuit, _wire = _circuit(pdk, SideRoutes())
    view = edge_view(deck_from_circuit(circuit, render_ngspice(circuit, ())), "fall", 3)
    assert view.edge == "fall"
    assert view.names == ("delay", "tr_1", "tr_2", "tr_3", "d_1", "d_2", "d_3")
    assert view.optional == ()


def _element(circuit, name):
    return next(line.split() for line in circuit.elements if line.split()[0] == name)


def test_aligned_neighbor_repeaters_copy_the_victim_stage_inputs(pdk):
    sides = SideRoutes(20.0, mode="opposite", timing="aligned")
    circuit, _wire = _circuit(pdk, sides, kind="end_load")
    # The victim's stage ends 1 and 2: the nodes its X2/X3 repeaters read.
    end1 = _element(circuit, "Rdn1")[2]
    end2 = _element(circuit, "Rdn2")[2]
    assert end1 in _element(circuit, "X2")[1:-1]
    assert end2 in _element(circuit, "X3")[1:-1]
    # Both sides are opposite: each repeater input is the inverted victim input.
    for side in ("l", "r"):
        for k in (1, 2, 3):
            assert f"{side}a{k}" in _element(circuit, f"X{side}{k}")[1:-1]
        assert _element(circuit, f"E{side}a1") == [f"E{side}a1", f"{side}a1", "0",
                                                   "vddn", "in", "1"]
        assert _element(circuit, f"E{side}a2") == [f"E{side}a2", f"{side}a2", "0",
                                                   "vddn", end1, "1"]
        assert _element(circuit, f"E{side}a3") == [f"E{side}a3", f"{side}a3", "0",
                                                   "vddn", end2, "1"]
    # No launched sources remain, and the at-A waveform signals are the copies.
    names = [line.split()[0] for line in circuit.elements]
    assert "Vlsrc" not in names and "Vrsrc" not in names
    assert circuit.waveform[2] == Signal("v", "la1")
    assert circuit.waveform[4] == Signal("v", "ra1")
    # At a restorer end the copies still read the victim's stage ends,
    # never the restorer output.
    restored, _w = _circuit(pdk, sides, kind="restorer")
    rend2 = _element(restored, "Rdn2")[2]
    assert _element(restored, "Ela3") == ["Ela3", "la3", "0", "vddn", rend2, "1"]
    assert not any(" ro " in f" {line} " for line in restored.elements
                   if line.split()[0].startswith("E"))


def test_aligned_same_copies_are_uninverted_on_both_sides(pdk):
    sides = SideRoutes(20.0, mode="same", timing="aligned")
    circuit, _wire = _circuit(pdk, sides, kind="end_load")
    end1 = _element(circuit, "Rdn1")[2]
    for side in ("l", "r"):
        assert _element(circuit, f"E{side}a1") == [f"E{side}a1", f"{side}a1", "0",
                                                   "in", "0", "1"]
        assert _element(circuit, f"E{side}a2") == [f"E{side}a2", f"{side}a2", "0",
                                                   end1, "0", "1"]


def test_aligned_builder_refuses_phase_and_stagger(pdk):
    phased = SideRoutes(20.0, mode="opposite", phase_deg=45.0, timing="aligned")
    with pytest.raises(ValueError, match=r"sides\.phase_deg"):
        _circuit(pdk, phased)
    staggered = SideRoutes(20.0, mode="opposite", stagger=0.5, timing="aligned")
    with pytest.raises(ValueError, match=r"sides\.stagger"):
        _circuit(pdk, staggered)


def test_aligned_leaves_a_static0_neighbor_launched(pdk):
    sides = SideRoutes(20.0, mode="static0", timing="aligned")
    circuit, _wire = _circuit(pdk, sides, kind="end_load")
    names = [line.split()[0] for line in circuit.elements]
    assert "Vlsrc" in names and "Vrsrc" in names  # static0: untouched
    assert "lsrc" in _element(circuit, "Xl1")[1:-1]
    assert "rsrc" in _element(circuit, "Xr1")[1:-1]
    assert not any(name.startswith(("Ela", "Era")) for name in names)
    assert not any(name.startswith(("Cpinl", "Cpinr")) for name in names)
    assert circuit.waveform[2] == Signal("v", "lsrc")
    assert circuit.waveform[4] == Signal("v", "rsrc")


def test_aligned_stage_ends_keep_the_pin_load(pdk):
    sides = SideRoutes(20.0, mode="opposite", timing="aligned")
    circuit, _wire = _circuit(pdk, sides, kind="end_load")
    route = make_route(pdk)
    cell = pdk.catalog.get(route.vth, route.family, route.drive)
    # Neighbor stage ends 1 and 2 (feeding repeaters 2 and 3) keep a pin cap
    # behind their via-down resistor; the far end stays open.
    for side in ("l", "r"):
        for k in (2, 3):
            pin = _element(circuit, f"Cpin{side}{k}")
            assert pin[2] == "0"
            assert float(pin[3]) == pytest.approx(cell.input_cap_f, rel=1e-6)
            assert pin[1] == _element(circuit, f"Rdn{side}{k}")[2]
        assert not any(line.split()[0] == f"Cpin{side}4" for line in circuit.elements)
        # Outer route likewise, indexed by its stage ends.
        for k in (1, 2):
            pin = _element(circuit, f"Cpin{side}x{k}")
            assert pin[2] == "0"
            assert float(pin[3]) == pytest.approx(cell.input_cap_f, rel=1e-6)
            assert pin[1] == _element(circuit, f"Rdn{side}x{k}")[2]
    # The outer end cell is unchanged: behind the last via, no pin cap there.
    assert "lxp3" in _element(circuit, "XlxL")[1:-1]
    assert not any(line.split()[0] == "Cpinlx3" for line in circuit.elements)


def test_launched_decks_are_unchanged(pdk):
    sides = SideRoutes(20.0, mode="opposite")
    circuit, _wire = _circuit(pdk, sides, kind="end_load")
    names = [line.split()[0] for line in circuit.elements]
    assert "Vlsrc" in names and "Vrsrc" in names
    assert not any(name.startswith(("E", "Cpin")) for name in names)
    assert circuit.waveform[2] == Signal("v", "lsrc")
    assert circuit.waveform[4] == Signal("v", "rsrc")


def test_launched_sides_get_copy_predrivers_outside_route_energy(pdk):
    sides = SideRoutes(20.0, mode="same")
    circuit, _wire = _circuit(pdk, sides)
    cell = pdk.catalog.get("std", "buf", 4)
    for side in ("l", "r"):
        pre = _element(circuit, f"V{side}src")
        assert pre[1] == f"{side}pre"
        xp = _element(circuit, f"X{side}P")
        # Output is the side source node rsrc or lsrc (stagger 0).
        assert xp[1] == f"{side}src" and xp[2] == f"{side}pre"
        assert xp[3:] == ["vddn", "0", cell.name]
    # The side pre-driver is not a neighbor repeater (still N repeaters per side).
    import re
    for side in ("l", "r"):
        assert len([line for line in circuit.elements
                    if re.match(rf"^X{side}\d+ ", line)
                    and line.split()[-1] == cell.name]) == 3


def test_static0_sides_get_no_predriver(pdk):
    sides = SideRoutes(20.0, mode="static0")
    circuit, _wire = _circuit(pdk, sides)
    names = [line.split()[0] for line in circuit.elements]
    assert "XlP" not in names and "XrP" not in names
    assert "Vlsrc" in names and "Vrsrc" in names
    assert _element(circuit, "Vlsrc")[1:] == ["lsrc", "0", "0"]
    assert _element(circuit, "Vrsrc")[1:] == ["rsrc", "0", "0"]


@pytest.mark.parametrize("width", [1.0, 4.0])
def test_shield_mesh_resistance_uses_minimum_width_between_taps(pdk, width):
    cfg = replace(pdk.cfg, mesh=25.0, shield_tap_um=50.0)
    circuit, wire = _circuit(pdk, SideRoutes(), cfg=cfg, n=1, length=200,
                             width_factor=width, shielded=True)
    victim = float(_parts(circuit, "Rvw0")[0][3])
    assert victim == pytest.approx(25 * wire.r_ohm_per_um, rel=1e-5)
    for prefix in ("Rlw", "Rrw"):
        resistors = _parts(circuit, prefix)
        assert len(resistors) == 8
        for _, a, b, resistance in resistors:
            assert (a == "0") != (b == "0")
            assert float(resistance) == pytest.approx(width * victim, rel=1e-5)


def test_shielded_sides_get_no_predriver(pdk):
    circuit, _wire = _circuit(pdk, SideRoutes(20.0), shielded=True)
    names = [line.split()[0] for line in circuit.elements]
    assert "XlP" not in names and "XrP" not in names
    assert "Vlsrc" in names and "Vrsrc" in names
    assert _element(circuit, "Vlsrc")[1:] == ["lsrc", "0", "0"]
    assert _element(circuit, "Vrsrc")[1:] == ["rsrc", "0", "0"]


def test_active_deck_ir_measures_victim_only(pdk):
    sides = SideRoutes(period_ns=5.0, mode="same")
    circuit, _wire = _circuit(pdk, sides, n=2)
    by = {m.name: m for m in circuit.measures}
    expected = {f"ir{part}_{k}_{edge}" for part in ("s", "e", "p", "g")
                for k in (1, 2) for edge in ("rise", "fall")}
    assert expected <= set(by)
    period_s = 5e-9
    assert by["irs_1_rise"].targ.after_s == pytest.approx(QUIET_S + period_s)
    assert by["irs_1_fall"].targ.after_s == pytest.approx(QUIET_S + 1.5 * period_s)
    assert by["irp_1_rise"].signal == Signal("v", "vp1")
    # No neighbour node is measured: only the victim's own nodes and rails.
    nodes = set()
    for name in expected:
        m = by[name]
        for crossing in (m.trig, m.targ):
            if crossing is not None:
                nodes.add(crossing.signal.name)
        if m.signal is not None:
            nodes.add(m.signal.name)
    assert nodes <= {"in", "o1", "p1", "o2", "p2", "vp1", "vg1", "vp2", "vg2"}


# --- deck comments ------------------------------------------------------------


_ACTIVE_CASES = [
    ("launched-opposite",
     SideRoutes(20.0, mode="opposite", phase_deg=45.0, stagger=0.25), {}),
    ("launched-same",
     SideRoutes(20.0, mode="same"), {}),
    ("launched-static0",
     SideRoutes(20.0, mode="static0"), {}),
    ("shielded",
     SideRoutes(20.0), {"shielded": True}),
    ("aligned-opposite",
     SideRoutes(20.0, mode="opposite", timing="aligned"), {}),
    ("aligned-static0",
     SideRoutes(20.0, mode="static0", timing="aligned"), {}),
]


def _comment_text(text):
    parts = []
    for line in text.splitlines():
        if line.startswith("*"):
            parts.append(line.lstrip("*").strip())
    return " ".join(" ".join(parts).split())


def _active_deck(pdk, sides, *, n=2, length=300.0, kind=None, route_edit=None,
                 wire_edit=None, cfg=None):
    cfg = cfg or pdk.cfg
    route = replace(make_route(pdk), length_um=length, sides=sides, **(route_edit or {}))
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    if wire_edit:
        wire = replace(wire, **wire_edit)
    end = end_spec(cfg, pdk.catalog, route, kind)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    circuit = build_active_circuit(
        cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, n, end=end,
        netlists={c.name: cfg.netlists[0] for c in cells}, max_tran_ns=0.5, drive_ohms=1000.0)
    return render_ngspice(circuit, ()), route, wire


@pytest.mark.parametrize(("name", "sides", "edit"), _ACTIVE_CASES,
                         ids=[c[0] for c in _ACTIVE_CASES])
def test_an_active_deck_explains_its_sides_and_cycle(pdk, name, sides, edit):
    text, route, wire = _active_deck(pdk, sides, n=3, route_edit=edit)
    flat = _comment_text(text)
    low = flat.lower()
    assert "one probe of a repeated route, cycle input." in flat
    assert "50% duty square wave, period 20 ns: two cycles, measured in the second" in flat
    assert "(rise window 20.1-30.1 ns, fall window 30.1-40.1 ns)" in flat
    if route.shielded:
        aggressor = Aggressor("shield")
        timing = "launched"
    else:
        aggressor = route.sides.aggressor
        timing = route.sides.timing
    for side in ("left", "right"):
        assert f"{side}: {aggressor.mode}" in flat
        if aggressor.mode == "shield":
            assert f"tapped to ground every {pdk.cfg.shield_tap_um:g} um" in flat
        elif aggressor.mode in ("same", "opposite"):
            assert f"phase {aggressor.phase_deg:g} deg" in flat
            assert f"stagger {aggressor.stagger:g}" in flat
        if aggressor.mode == "static0":
            assert "held at 0 V" in flat
        if aggressor.mode == "shield":
            assert "grounded at the taps; zero-volt nodes stand in for its waveform signals" in low
    assert f"timing {timing}" in flat
    assert "victim and neighbor wires share" in flat and "mesh points" in flat
    assert "pieces of at most" in flat
    assert f"coupling {wire.c_couple_f_per_um * 1e15:.4g} fF/um as extracted " \
           f"(never scaled: the neighbors are explicit), split between the two " \
           f"neighbors as lateral caps" in flat
    assert "VDDN" in flat and "the neighbors' rail, kept out of the route's energy" in flat
    assert "square wave" in flat
    assert "Stage 1 of 3:" in flat and "mesh span vw" in flat
    assert "End load: XL" in flat
    assert "Mesh:" in flat and "Piece of length" in flat
    assert "ground cap" in flat and "lateral cap" in flat
    if aggressor.mode in ("same", "opposite"):
        assert "Neighbor repeaters" in flat
        assert "Outer route" in flat
    if timing == "aligned" and aggressor.mode in ("same", "opposite"):
        assert "E source" in flat
    for side in ("left", "right"):
        if aggressor.mode in ("same", "opposite") and timing == "launched":
            assert "side source" in low
        if aggressor.mode == "static0":
            assert "side source" in low


@pytest.mark.parametrize(("name", "sides", "edit"), _ACTIVE_CASES,
                         ids=[c[0] for c in _ACTIVE_CASES])
def test_active_comment_lines_are_ascii_and_short(pdk, name, sides, edit):
    for kind in (None, "restorer", "open"):
        text, _route, _wire = _active_deck(pdk, sides, kind=kind, route_edit=edit)
        comments = [line for line in text.splitlines() if line.lstrip().startswith("*")]
        assert comments
        for line in comments:
            assert line.startswith("*"), line
            assert line.isascii(), line
            assert len(line) <= 100, line


def _active_rows(text):
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("* Nodes"))
    rows = []
    for line in lines[start:]:
        if line == "*":
            break
        assert line.startswith("* ") and line[2:11].strip() in ("", "Nodes"), line
        rows.append((line[11:24].strip(), line[24:]))
    return rows


def _active_element_nodes(text):
    nodes = set()
    for line in text.splitlines():
        if not line.strip() or line.startswith(("*", ".")):
            continue
        for token in line.split()[1:]:
            if token == "0" or token[0].isdigit() or "=" in token or "(" in token:
                continue
            nodes.add(token)
    return nodes


def _matches_family(token, nodes):
    import re

    pattern = re.escape(token)
    pattern = pattern.replace(re.escape("<j>"), r"\d+[a-z]?")
    pattern = pattern.replace(re.escape("<k>"), r"\d+")
    return any(re.fullmatch(pattern, node) for node in nodes)


def test_active_node_rows_list_only_nodes_in_the_deck(pdk):
    def check(text, expect=(), forbid=()):
        rows = _active_rows(text)
        tokens = {token for field, _desc in rows for token in field.split()}
        nodes = _active_element_nodes(text)
        for field, _desc in rows:
            for token in field.split():
                assert _matches_family(token, nodes), (token, field)
        for name in expect:
            assert name in tokens, name
        for name in forbid:
            assert name not in tokens, name

    _text, _route, _wire = _active_deck(pdk, _ACTIVE_CASES[0][1])
    check(_text, expect=("in", "o<k>", "vw<j>", "lw<j>", "rw<j>", "lxw<j>",
                         "rxw<j>", "eo", "vddn"),
          forbid=("la<k>", "ra<k>", "ro"))

    aligned = _active_deck(pdk, _ACTIVE_CASES[4][1])[0]
    check(aligned, expect=("l<k>o", "r<k>o", "la<k>", "ra<k>", "lxw<j>", "rxw<j>",
                           "eo"),
          forbid=("ro",))

    aligned_static = _active_deck(pdk, _ACTIVE_CASES[5][1])[0]
    check(aligned_static, expect=("l<k>o", "r<k>o"), forbid=("la<k>", "ra<k>",
                                                             "lxw<j>", "rxw<j>"))

    shielded = _active_deck(pdk, _ACTIVE_CASES[3][1],
                            route_edit=_ACTIVE_CASES[3][2])[0]
    check(shielded, expect=("in", "vw<j>", "lw<j>", "rw<j>", "eo", "o<k>"),
          forbid=("lxw<j>", "rxw<j>", "la<k>", "ra<k>"))

    open_deck = _active_deck(pdk, _ACTIVE_CASES[0][1], n=1, kind="open")[0]
    check(open_deck, forbid=("p<k>", "ro", "eo"))
    no_supply = _active_deck(
        pdk, _ACTIVE_CASES[0][1], route_edit={"supply_pin_ohms": 0.0})[0]
    check(no_supply, forbid=("vp<k>", "vg<k>"))
    no_up = _active_deck(pdk, _ACTIVE_CASES[0][1],
                         wire_edit={"via_up_ohm": 0.0})[0]
    check(no_up, forbid=("o<k>", "l<k>o", "r<k>o"))
    restorer = _active_deck(pdk, _ACTIVE_CASES[0][1], kind="restorer")[0]
    check(restorer, expect=("ro", "eo"))


def test_long_period_keeps_pwl_ramps_and_measurement_windows():
    from types import SimpleNamespace

    from longhaul.active_deck import _pwl_text
    from longhaul.deck import transient_stop_token
    from longhaul.meas_dialect import _picoseconds

    for period in (1e-9, 1e-5, 1e-3):
        ramp = 10e-12
        start = 1.5 * period
        points = _pwl_text([(0.0, 0.0), (start, 0.0), (start + ramp, 1.08)])
        clocks = [float(token) for token in points[4:-1].split()[::2]]
        assert clocks == sorted(set(clocks))
        assert clocks[-1] - clocks[-2] == pytest.approx(ramp, rel=0.01, abs=0.0)
        circuit = SimpleNamespace(
            tstop_s=2 * period, measures=(SimpleNamespace(stop_s=2 * period + ramp),))
        assert float(transient_stop_token(circuit)) >= circuit.measures[0].stop_s
    assert _picoseconds(100e-6) != _picoseconds(100e-6 + 1e-12)


# --- Issue #57: aliased, out-of-order and backwards crossings are infeasible --


def _one_stage(**changes):
    """One measured stage, non-inverting; period 2 ns from t0 = 1 ns (rise
    window 3-4 ns, fall window 4-5 ns); settled before the rise window."""
    values = {"q_rise": 1e-13, "q_fall": 1e-13, "i_init": 1e-6,
              "a_rise": 3.0e-9, "lo1_rise": 3.1e-9, "hi1_rise": 3.2e-9, "at1_rise": 3.15e-9,
              "a_fall": 4.0e-9, "hi1_fall": 4.1e-9, "lo1_fall": 4.2e-9, "at1_fall": 4.15e-9,
              "pre1": 2.15e-9}
    values.update(changes)
    return values


_ONE_STAGE = {"rise": ("rise",), "fall": ("fall",)}
_TIMING = CycleTiming(t0_s=1e-9, period_s=2e-9)


def test_a_settled_cycle_reads_signed_slews_for_both_edges():
    values = derive_cycle(_one_stage(), _TIMING, 1, arrivals=_ONE_STAGE)
    assert values.infeasible is None
    assert values.edges["rise"]["tr_1"] == pytest.approx(0.1e-9)
    # A falling node crosses its upper level first: still a positive slew.
    assert values.edges["fall"]["tr_1"] == pytest.approx(0.1e-9)


def test_a_delay_longer_than_the_period_is_not_aliased_into_the_window():
    # The issue's case: a real 2.3 ns delay. The first cycle's rise lands at
    # 3.3 ns, inside the second cycle's rise window, and its fall (input fall
    # at 2 ns) only at 4.3 ns: the node had not settled when the window opened.
    aliased = _one_stage(lo1_rise=3.25e-9, hi1_rise=3.35e-9, at1_rise=3.3e-9,
                         hi1_fall=4.25e-9, lo1_fall=4.35e-9, at1_fall=4.3e-9,
                         pre1=4.3e-9)
    values = derive_cycle(aliased, _TIMING, 1, arrivals=_ONE_STAGE)
    assert values.edges == {}
    assert "has not settled from the previous edge" in (values.infeasible or "")
    missing = dict(aliased)
    del missing["pre1"]
    assert "has not settled" in (derive_cycle(
        missing, _TIMING, 1, arrivals=_ONE_STAGE).infeasible or "")


def test_out_of_order_stage_arrivals_are_infeasible():
    values = dict(_cycle_values())
    values["at2_rise"] = values["at1_rise"] - 0.3e-9
    derived = derive_cycle(values, CycleTiming(QUIET_S, 20e-9), 2)
    assert derived.edges == {}
    assert "stage 2 end crosses its delay target before stage 1 end" in (
        derived.infeasible or "")


def test_a_backwards_slew_band_is_infeasible():
    backwards = _one_stage(lo1_rise=3.2e-9, hi1_rise=3.1e-9)
    derived = derive_cycle(backwards, _TIMING, 1, arrivals=_ONE_STAGE)
    assert derived.edges == {}
    assert "crosses its slew band backwards" in (derived.infeasible or "")


def test_stage_one_may_lead_the_input_threshold():
    # The input threshold and the delay target can be unlike levels, so a
    # first stage reaching its target before the input reaches its own is a
    # measurement, not an error.
    early = _one_stage(a_rise=3.16e-9)
    derived = derive_cycle(early, _TIMING, 1, arrivals=_ONE_STAGE)
    assert derived.infeasible is None
    assert derived.edges["rise"]["d_1"] == pytest.approx(-0.01e-9)


def test_cycle_arrivals_read_each_windows_edge_from_the_deck(pdk):
    from longhaul.active_deck import cycle_arrivals

    circuit, _wire = _circuit(pdk, SideRoutes(20.0, mode="opposite"))
    arrivals = cycle_arrivals(circuit.measures)
    assert set(arrivals) == {"rise", "fall"}
    for rise, fall in zip(arrivals["rise"], arrivals["fall"]):
        assert {rise, fall} == {"rise", "fall"}

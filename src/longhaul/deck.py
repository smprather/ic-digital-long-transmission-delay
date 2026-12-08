"""Build ngspice decks for N repeated stages with a rising or falling input."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from longhaul.catalog import Catalog, Cell
from longhaul.config import Config, spice_include, spice_token
from longhaul.liberty import Pvt, Thresholds
from longhaul.model import EndSpec, RouteInputs, WireModel, end_spec

QUIET_S = 100e-12
# How `q_route` refers to the settle time measured just above it: ngspice's
# control language substitutes `$&vector` before the integ command runs.
SETTLE_REF = "$&t_settle"


@dataclass(frozen=True)
class Deck:
    text: str
    edge: str  # input edge, "rise" or "fall"
    n_stages: int
    tstop_s: float
    names: tuple[str, ...]  # ("delay", tr_1..tr_M, d_1..d_M, t_settle, i_init, q_route); M = N, or N+1 at a restorer
    derate: float
    includes: tuple[Path, ...] = ()  # the netlist files the deck includes
    tran_step_ps: float | None = None  # the step written into the .tran line
    end: EndSpec | None = None  # the structure at point B


def _check_edge(edge: str) -> None:
    if edge not in ("rise", "fall"):
        raise ValueError(f"edge must be 'rise' or 'fall', not {edge!r}")


# The auto step's floor and cap, in ps.
MIN_STEP_PS = 1.0
MAX_STEP_PS = 10.0
# A step of a twentieth of the transition resolves an edge cleanly.
STEPS_PER_TRANSITION = 20.0


def stage_transition_estimates(wire: WireModel, route: RouteInputs, n_stages: int,
                               cell: Cell, end_cap_f: float) -> tuple[float, ...]:
    """Rough transition time at the end of each stage, in seconds.

    The same driver and wire RC terms that size the first stop time: the driver
    charging the stage's wire plus the next input pin, over the wire's own
    time constant. The last stage drives `end_cap_f` instead of a repeater's pin.
    """
    seg = route.length_um / n_stages
    r_stage = wire.r_ohm_per_um * seg + wire.via_up_ohm + wire.via_down_ohm
    c_stage = wire.c_f_per_um * seg
    estimates = []
    for k in range(1, n_stages + 1):
        load = end_cap_f if k == n_stages else cell.input_cap_f
        estimates.append(cell.drive_ohms * (c_stage + load) + 0.5 * r_stage * c_stage)
    return tuple(estimates)


def auto_tran_step_ps(wire: WireModel, route: RouteInputs, n_stages: int, cell: Cell,
                      end_cap_f: float) -> float:
    """The "auto" transient step in ps, from the fastest stage's estimated transition.

    `clamp(fastest / 20, 1 ps, 10 ps)`. The estimate depends only on the route and
    N, never on the max-transition limit. The limit is separate in the probe key.

    The addendum writes this as `min(ramp, est) / 20`, but the input ramp is a
    constant (31 ps for SG13CMOS5L) while the estimate spans 39 ps to 398 ps, so
    that form sits on the ramp for every route and never reaches the cap —
    contradicting its own stated 1-3 ps short / 10 ps long behaviour. This uses
    the estimate alone, which reproduces that behaviour.
    """
    fastest = min(stage_transition_estimates(wire, route, n_stages, cell, end_cap_f))
    # The estimate is in seconds; the floor and cap are in ps.
    fastest_ps = fastest * 1e12
    return min(max(fastest_ps / STEPS_PER_TRANSITION, MIN_STEP_PS), MAX_STEP_PS)


def tran_step_ps(cfg: Config, wire: WireModel | None = None, route: RouteInputs | None = None,
                 n_stages: int | None = None, cell: Cell | None = None,
                 end_cap_f: float = 0.0) -> float:
    """The transient step in ps: a fixed number, or the auto policy scaled by
    `tran_step_scale`. The scale is applied after the clamp, so halving a 1 ps
    step is not a no-op."""
    if not cfg.tran_step_auto:
        return cfg.tran_step_ps
    return auto_tran_step_ps(wire, route, n_stages, cell, end_cap_f) * cfg.tran_step_scale


def delay_target_level(cfg: Config, vdd: float, arrival: str) -> float:
    """The voltage at which a node's delay is read for its own arrival edge: the
    `delay_target_swing_pct` of the swing for a rise, its complement for a fall.
    `delay` and every `d_k` use this one function, so they cannot drift apart."""
    x = cfg.delay_target_swing_pct
    return (x if arrival == "rise" else 100 - x) / 100 * vdd


def initial_level(arrival: str, vdd: float) -> float:
    """The settled level of a node before the input edge: 0 V when its edge
    arrives as a rise, VDD when it arrives as a fall."""
    return 0.0 if arrival == "rise" else vdd


def _flip(edge: str) -> str:
    return "fall" if edge == "rise" else "rise"


def _slew_pcts(th: Thresholds, edge: str) -> tuple[float, float]:
    if edge == "rise":
        return th.slew_lower_rise, th.slew_upper_rise
    return th.slew_lower_fall, th.slew_upper_fall


def ramp_seconds(cell: Cell, th: Thresholds, edge: str) -> float:
    _check_edge(edge)
    lower, upper = _slew_pcts(th, edge)
    slew = cell.min_slew_rise_in if edge == "rise" else cell.min_slew_fall_in
    return slew * th.time_unit_s * th.slew_derate / ((upper - lower) / 100)


def max_tran_ramp_seconds(th: Thresholds, edge: str, max_tran_ns: float) -> float:
    """The full-swing input ramp whose derated threshold crossing is the limit.

    `max_tran_ns` is in Liberty table units: solve compares it with the measured
    transition divided by `slew_derate`. The physical crossing is therefore the
    limit times the derate, and the PWL ramp spans the whole swing around it.
    """
    _check_edge(edge)
    lower, upper = _slew_pcts(th, edge)
    return max_tran_ns * 1e-9 * th.slew_derate / ((upper - lower) / 100)


def stage_edges(cell: Cell, n_stages: int, edge: str) -> tuple[str, ...]:
    _check_edge(edge)
    flip = {"rise": "fall", "fall": "rise"}
    out = []
    current = edge
    for _ in range(n_stages):
        if cell.inverting:
            current = flip[current]
        out.append(current)
    return tuple(out)


def measured_arrivals(cell: Cell, n_stages: int, edge: str,
                      restorer: Cell | None = None) -> tuple[str, ...]:
    """The arrival edge at every measured node: each stage's output, then the
    restorer's output when there is one (the deck measures it flipped)."""
    arrivals = stage_edges(cell, n_stages, edge)
    if restorer is not None:
        last = arrivals[-1]
        arrivals += ({"rise": "fall", "fall": "rise"}[last] if restorer.inverting
                     else last,)
    return arrivals


# The 99%-versus-50% tail of an RC step: a settle term is SETTLE_TAIL times the
# stage's own driver-plus-wire transition estimate, on top of the delay allowance.
SETTLE_TAIL = 4.0


def initial_tstop(wire: WireModel, route: RouteInputs, n_stages: int, ramp_s: float,
                  cell: Cell, end_cap_f: float) -> float:
    """Estimated stop time: the wire's own RC and a fixed per-stage allowance, plus the
    driver's resistance charging each stage's wire and the next input pin (`end_cap_f` is
    the end load's pin, or 0). Each earlier stage gets about Rd*C; the last gets 5*Rd*C so
    its edge completes. Weak drivers on low-RC wires depend on the driver term.

    A settle term covers the end-of-line node reaching 99% of its swing, so the energy
    measurement does not force a retry: 1.2 tau of the route is about a third of the
    total delay to 99% of swing, hence SETTLE_TAIL times the fastest stage's estimate.
    The terms are summed rather than maxed (ruling R16): avoiding a retry costs more
    than the extra simulated time.
    """
    seg = route.length_um / n_stages
    r_stage = wire.r_ohm_per_um * seg + wire.via_up_ohm + wire.via_down_ohm
    c_stage = wire.c_f_per_um * seg
    driven = (n_stages - 1) * (c_stage + cell.input_cap_f) + 5 * (c_stage + end_cap_f)
    settle = SETTLE_TAIL * min(
        stage_transition_estimates(wire, route, n_stages, cell, end_cap_f))
    return (200e-12 + ramp_s + 3 * n_stages * (0.5 * r_stage * c_stage + 200e-12)
            + cell.drive_ohms * driven + settle)


def _cell_lines(cell: Cell, tag: str, inp: str, out: str, supply_ohms: float,
                rail: str, m: int | None = None) -> list[str]:
    """One cell instance, its supply resistors and its pin mapping.

    `rail` is the ideal supply it draws from: "vdd_r" for a route cell, "vddl_r"
    for a load cell. A 0 V sense source sits between the supply and each rail, so
    the route's charge can be integrated on its own.
    """
    lines = []
    if supply_ohms > 0:
        vp, vg = f"vp{tag}", f"vg{tag}"
        lines.append(f"Rvp{tag} {rail} {vp} {supply_ohms:.6g}")
        lines.append(f"Rvg{tag} {vg} 0 {supply_ohms:.6g}")
    else:
        vp, vg = rail, "0"
    nodes = {cell.input_pin: inp, cell.output_pin: out, cell.power_pin: vp, cell.ground_pin: vg}
    line = f"X{tag} " + " ".join(nodes[p] for p in cell.subckt_ports) + f" {cell.name}"
    if m is not None:
        line += f" m={m}"
    lines.append(line)
    return lines


def build_deck(cfg: Config, pvt: Pvt, th: Thresholds, catalog: Catalog, route: RouteInputs,
               wire: WireModel, n_stages: int, edge: str,
               tstop_s: float | None = None,
               end: EndSpec | None = None,
               *, netlists: Mapping[str, Path],
               max_tran_ns: float | None = None) -> Deck:
    _check_edge(edge)
    if n_stages < 1:
        raise ValueError("n_stages must be at least 1")
    cell = catalog.get(route.vth, route.family, route.drive)
    resolved_end = end if end is not None else end_spec(cfg, catalog, route)
    load = resolved_end.cell if resolved_end.kind == "end_load" else None
    restorer = resolved_end.cell if resolved_end.kind == "restorer" else None
    # The last stage drives the restorer's input at a restorer end, the end-load
    # pin at an end-load end, and nothing at an open end.
    last_cap = 0.0 if resolved_end.kind == "open" else resolved_end.cell.input_cap_f
    vdd = pvt.voltage
    # The first stage sees the run's worst allowed input transition; without a
    # limit, the cell's own minimum slew still sizes the ramp.
    ramp = (ramp_seconds(cell, th, edge) if max_tran_ns is None
            else max_tran_ramp_seconds(th, edge, max_tran_ns))
    if tstop_s is None:
        tstop_s = initial_tstop(wire, route, n_stages, ramp, cell, last_cap)

    seg_total = route.length_um / n_stages
    m = max(1, math.ceil(seg_total / cfg.max_pi_segment_um - 1e-9))
    seg = seg_total / m
    r_seg = wire.r_ohm_per_um * seg
    c_half = wire.c_f_per_um * seg / 2

    cells = [cell] if resolved_end.cell is None else [cell, resolved_end.cell]
    for c in cells:
        if c.name not in netlists:
            raise ValueError(f"no netlist for cell {c.name}")
    includes = tuple(dict.fromkeys(netlists[c.name] for c in cells))

    L = [f"* longhaul {cell.name} x{n_stages} L={route.length_um:g}um {edge} input"]
    # Parallelism is across ngspice processes, but the installed spinit asks for 8 OpenMP
    # threads per process (OMP_NUM_THREADS is overridden), so concurrent runs thrash.
    L += [".control", "set num_threads=1"] + [f"pre_osdi {spice_token(p)}" for p in cfg.osdi] \
        + [".endc"]
    L.append(f".option TEMP={pvt.temperature:g}")
    for lib in cfg.models:
        L.append(f".lib {spice_token(lib.path)} "
                 f"{lib.section.format(corner=pvt.corner.lower())}")
    L += [f".include {spice_include(n)}" for n in includes]
    # Two ideal supplies, each with a 0 V sense source: the route rail feeds the
    # drive cell, the repeaters and the restorer; the load rail feeds the end-load
    # cell or the restorer's fanout load, which belong to the receiver.
    L.append(f"VDD vdd 0 {vdd:.6g}")
    L.append("VSENSE vdd vdd_r 0")
    L.append(f"VDDL vddl 0 {vdd:.6g}")
    L.append("VSENSEL vddl vddl_r 0")
    v0, v1 = (0.0, vdd) if edge == "rise" else (vdd, 0.0)
    L.append(f"VIN in 0 PWL(0 {v0:.6g} {QUIET_S:.6g} {v0:.6g} {QUIET_S + ramp:.6g} {v1:.6g})")

    ends = []
    drivers = []  # each route stage's cell output node
    node_in = "in"
    for k in range(1, n_stages + 1):
        last = k == n_stages
        # without an up-via the cell output node is w{k}_0 itself
        out = f"o{k}" if wire.via_up_ohm > 0 else f"w{k}_0"
        L += _cell_lines(cell, str(k), node_in, out, route.supply_pin_ohms, "vdd_r")
        drivers.append(out)
        gnd = f"g{k}" if cfg.pull_ohms > 0 else "0"
        if wire.via_up_ohm > 0:
            L.append(f"Rup{k} o{k} w{k}_0 {wire.via_up_ohm:.6g}")
        names = [f"w{k}_{i}" for i in range(m + 1)]
        for i in range(m):
            L.append(f"Ca{k}_{i} {names[i]} {gnd} {c_half:.6e}")
            L.append(f"Cb{k}_{i} {names[i + 1]} {gnd} {c_half:.6e}")
            L.append(f"R{k}_{i} {names[i]} {names[i + 1]} {r_seg:.6g}")
        wend = names[-1]
        via = wire.via_down_end_ohm if last else wire.via_down_ohm
        if (not last or resolved_end.kind != "open") and via > 0:
            L.append(f"Rdn{k} {wend} p{k} {via:.6g}")
            end = f"p{k}"
        else:
            end = wend
        if cfg.pull_ohms > 0:
            L.append(f"Rpull{k} g{k} 0 {cfg.pull_ohms:.6g}")
        ends.append(end)
        node_in = end

    # The restorer is a route cell, so it draws from the route rail; its fanout
    # load is the receiver's, so it draws from the load rail. The delay and the
    # last transition are measured at the restorer's output.
    target = ends[-1]
    arrivals = list(measured_arrivals(cell, n_stages, edge))
    # Every standard-cell output gets its settled pre-edge level as a starting value, to help the
    # operating point converge: (node, arrival edge).
    nodeset_nodes = list(zip(drivers, arrivals))
    if load is not None:
        L += _cell_lines(load, "L", ends[-1], "eo", route.supply_pin_ohms, "vddl_r")
        nodeset_nodes.append(("eo", _flip(arrivals[-1]) if load.inverting else arrivals[-1]))
    elif restorer is not None:
        L += _cell_lines(restorer, "R", ends[-1], "ro", route.supply_pin_ohms, "vdd_r")
        L += _cell_lines(restorer, "F", "ro", "eo", route.supply_pin_ohms, "vddl_r",
                         m=resolved_end.fanout)
        target = "ro"
        arrivals = list(measured_arrivals(cell, n_stages, edge, restorer))
        nodeset_nodes.append(("ro", arrivals[-1]))
        nodeset_nodes.append(("eo", _flip(arrivals[-1]) if restorer.inverting else arrivals[-1]))

    # `.nodeset` only guides the operating-point solve and leaves its solution
    # unbiased; `.ic` would hold the nodes through it and bias i_init. No `uic`.
    L += [f".nodeset v({node})={initial_level(arr, vdd):.6g}" for node, arr in nodeset_nodes]
    step = tran_step_ps(cfg, wire, route, n_stages, cell, last_cap)
    L += [".control", f"tran {step:g}p {tstop_s:.6g} 0 {step:g}p"]
    measured = list(zip(ends, arrivals))
    if restorer is not None:
        measured.append((target, arrivals[-1]))
    for k, (node, arr) in enumerate(measured, start=1):
        lo, hi = (x / 100 * vdd for x in _slew_pcts(th, arr))
        if arr == "rise":
            L.append(f"meas tran tr_{k} trig v({node}) val={lo:.6g} rise=1 "
                     f"targ v({node}) val={hi:.6g} rise=1")
        else:
            L.append(f"meas tran tr_{k} trig v({node}) val={hi:.6g} fall=1 "
                     f"targ v({node}) val={lo:.6g} fall=1")
    in_pct = th.input_rise if edge == "rise" else th.input_fall
    final = arrivals[-1]
    L.append(f"meas tran delay trig v(in) val={in_pct / 100 * vdd:.6g} {edge}=1 "
             f"targ v({target}) val={delay_target_level(cfg, vdd, final):.6g} {final}=1")
    # Each stage's own delay: d_1 from the input threshold, d_k from stage end k-1,
    # each end read at the delay-target level for its own arrival edge. They share
    # delay's trig, its targ and every intermediate crossing, so they sum to delay.
    trig = f"v(in) val={in_pct / 100 * vdd:.6g} {edge}=1"
    for k, (node, arr) in enumerate(measured, start=1):
        targ = f"v({node}) val={delay_target_level(cfg, vdd, arr):.6g} {arr}=1"
        L.append(f"meas tran d_{k} trig {trig} targ {targ}")
        trig = targ

    # Energy: settle time at 99% of the swing, the route supply's mean current
    # over the quiet interval before the edge (the DC operating point), and the
    # charge it delivers from the edge to settle. `$&t_settle` resolves the
    # earlier measurement inside the control block.
    settle = (0.99 if final == "rise" else 0.01) * vdd
    quiet_ps = QUIET_S * 1e12
    L.append(f"meas tran t_settle when v({target})={settle:.6g} {final}=1")
    L.append(f"meas tran i_init avg i(vsense) from=0 to={quiet_ps:g}p")
    L.append(f"meas tran q_route integ i(vsense) from={quiet_ps:g}p to={SETTLE_REF}")

    # The waveform is written undecimated: probe reads it and writes the
    # decimated copy, so decimation can never affect a measurement.
    L += ["set wr_singlescale", "set wr_vecnames"]
    L.append(f"wrdata {edge}_wave_full.dat v(in) v({target})")
    L += [".endc", ".end"]

    names = ("delay",) + tuple(f"tr_{k}" for k in range(1, len(measured) + 1))
    names += tuple(f"d_{k}" for k in range(1, len(measured) + 1))
    names += ("t_settle", "i_init", "q_route")
    return Deck("\n".join(L) + "\n", edge, n_stages, tstop_s, names, th.slew_derate,
                includes, step, resolved_end)

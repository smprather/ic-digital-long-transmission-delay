"""Build ngspice decks for N repeated stages with a rising or falling input."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from longhaul.catalog import Catalog, Cell
from longhaul.config import Config
from longhaul.liberty import Pvt, Thresholds
from longhaul.model import EndSpec, RouteInputs, WireModel, end_spec

QUIET_S = 100e-12


@dataclass(frozen=True)
class Deck:
    text: str
    edge: str  # input edge, "rise" or "fall"
    n_stages: int
    tstop_s: float
    names: tuple[str, ...]  # ("delay", "tr_1", ..., "tr_N")
    derate: float
    includes: tuple[Path, ...] = ()  # the netlist files the deck includes
    tran_step_ps: float | None = None  # the step written into the .tran line
    end: EndSpec | None = None  # the structure at point B


def _check_edge(edge: str) -> None:
    if edge not in ("rise", "fall"):
        raise ValueError(f"edge must be 'rise' or 'fall', not {edge!r}")


def tran_step_ps(cfg: Config) -> float:
    """The transient step in ps.

    Placeholder for the auto policy: until `auto_tran_step_ps` lands, "auto"
    uses the 10 ps cap, which is what this config did before `[solve]
    tran_step` replaced `tran_step_ps`. A numeric `tran_step` is used as given.
    """
    return 10.0 if cfg.tran_step_auto else cfg.tran_step_ps


def _slew_pcts(th: Thresholds, edge: str) -> tuple[float, float]:
    if edge == "rise":
        return th.slew_lower_rise, th.slew_upper_rise
    return th.slew_lower_fall, th.slew_upper_fall


def ramp_seconds(cell: Cell, th: Thresholds, edge: str) -> float:
    _check_edge(edge)
    lower, upper = _slew_pcts(th, edge)
    slew = cell.min_slew_rise_in if edge == "rise" else cell.min_slew_fall_in
    return slew * th.time_unit_s * th.slew_derate / ((upper - lower) / 100)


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


def initial_tstop(wire: WireModel, route: RouteInputs, n_stages: int, ramp_s: float,
                  cell: Cell, end_cap_f: float) -> float:
    """Estimated stop time: the wire's own RC and a fixed per-stage allowance, plus the
    driver's resistance charging each stage's wire and the next input pin (`end_cap_f` is
    the end load's pin, or 0). Each earlier stage gets about Rd*C; the last gets 5*Rd*C so
    its edge completes. Weak drivers on low-RC wires depend on the driver term."""
    seg = route.length_um / n_stages
    r_stage = wire.r_ohm_per_um * seg + wire.via_up_ohm + wire.via_down_ohm
    c_stage = wire.c_f_per_um * seg
    driven = (n_stages - 1) * (c_stage + cell.input_cap_f) + 5 * (c_stage + end_cap_f)
    return (200e-12 + ramp_s + 3 * n_stages * (0.5 * r_stage * c_stage + 200e-12)
            + cell.drive_ohms * driven)


def _cell_lines(cell: Cell, tag: str, inp: str, out: str, supply_ohms: float) -> list[str]:
    lines = []
    if supply_ohms > 0:
        vp, vg = f"vp{tag}", f"vg{tag}"
        lines.append(f"Rvp{tag} vdd {vp} {supply_ohms:.6g}")
        lines.append(f"Rvg{tag} {vg} 0 {supply_ohms:.6g}")
    else:
        vp, vg = "vdd", "0"
    nodes = {cell.input_pin: inp, cell.output_pin: out, cell.power_pin: vp, cell.ground_pin: vg}
    lines.append(f"X{tag} " + " ".join(nodes[p] for p in cell.subckt_ports) + f" {cell.name}")
    return lines


def build_deck(cfg: Config, pvt: Pvt, th: Thresholds, catalog: Catalog, route: RouteInputs,
               wire: WireModel, n_stages: int, edge: str,
               tstop_s: float | None = None,
               end: EndSpec | None = None,
               netlists: Mapping[str, Path] | None = None) -> Deck:
    _check_edge(edge)
    if n_stages < 1:
        raise ValueError("n_stages must be at least 1")
    cell = catalog.get(route.vth, route.family, route.drive)
    resolved_end = end if end is not None else end_spec(cfg, catalog, route)
    if resolved_end.kind == "restorer":
        # The restorer end structure lands with the polarity work; refuse it
        # rather than silently building an end-load deck for a restorer probe.
        raise NotImplementedError("the restorer end structure is not implemented yet")
    load = resolved_end.cell if resolved_end.kind == "end_load" else None
    vdd = pvt.voltage
    ramp = ramp_seconds(cell, th, edge)
    if tstop_s is None:
        tstop_s = initial_tstop(wire, route, n_stages, ramp, cell,
                                0.0 if load is None else load.input_cap_f)

    seg_total = route.length_um / n_stages
    m = max(1, math.ceil(seg_total / cfg.max_pi_segment_um - 1e-9))
    seg = seg_total / m
    r_seg = wire.r_ohm_per_um * seg
    c_half = wire.c_f_per_um * seg / 2

    includes = tuple(dict.fromkeys(netlists.values())) if netlists else tuple(cfg.netlists)

    L = [f"* longhaul {cell.name} x{n_stages} L={route.length_um:g}um {edge} input"]
    # Parallelism is across ngspice processes, but the installed spinit asks for 8 OpenMP
    # threads per process (OMP_NUM_THREADS is overridden), so concurrent runs thrash.
    L += [".control", "set num_threads=1"] + [f"pre_osdi {p}" for p in cfg.osdi] + [".endc"]
    L.append(f".option TEMP={pvt.temperature:g}")
    for lib in cfg.models:
        L.append(f".lib {lib.path} {lib.section.format(corner=pvt.corner.lower())}")
    L += [f".include {n}" for n in includes]
    L.append(f"VDD vdd 0 {vdd:.6g}")
    v0, v1 = (0.0, vdd) if edge == "rise" else (vdd, 0.0)
    L.append(f"VIN in 0 PWL(0 {v0:.6g} {QUIET_S:.6g} {v0:.6g} {QUIET_S + ramp:.6g} {v1:.6g})")

    ends = []
    node_in = "in"
    for k in range(1, n_stages + 1):
        last = k == n_stages
        # without an up-via the cell output node is w{k}_0 itself
        out = f"o{k}" if wire.via_up_ohm > 0 else f"w{k}_0"
        L += _cell_lines(cell, str(k), node_in, out, route.supply_pin_ohms)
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
        if (not last or load is not None) and via > 0:
            L.append(f"Rdn{k} {wend} p{k} {via:.6g}")
            end = f"p{k}"
        else:
            end = wend
        if cfg.pull_ohms > 0:
            L.append(f"Rpull{k} g{k} 0 {cfg.pull_ohms:.6g}")
        ends.append(end)
        node_in = end

    if load is not None:
        L += _cell_lines(load, "L", ends[-1], "eo", route.supply_pin_ohms)

    step = tran_step_ps(cfg)
    L += [".control", f"tran {step:g}p {tstop_s:.6g} 0 {step:g}p"]
    arrivals = stage_edges(cell, n_stages, edge)
    for k, (node, arr) in enumerate(zip(ends, arrivals), start=1):
        lo, hi = (x / 100 * vdd for x in _slew_pcts(th, arr))
        if arr == "rise":
            L.append(f"meas tran tr_{k} trig v({node}) val={lo:.6g} rise=1 "
                     f"targ v({node}) val={hi:.6g} rise=1")
        else:
            L.append(f"meas tran tr_{k} trig v({node}) val={hi:.6g} fall=1 "
                     f"targ v({node}) val={lo:.6g} fall=1")
    in_pct = th.input_rise if edge == "rise" else th.input_fall
    x = cfg.delay_target_swing_pct
    final = arrivals[-1]
    target = (x if final == "rise" else 100 - x) / 100 * vdd
    L.append(f"meas tran delay trig v(in) val={in_pct / 100 * vdd:.6g} {edge}=1 "
             f"targ v({ends[-1]}) val={target:.6g} {final}=1")
    L += [".endc", ".end"]

    names = ("delay",) + tuple(f"tr_{k}" for k in range(1, n_stages + 1))
    return Deck("\n".join(L) + "\n", edge, n_stages, tstop_s, names, th.slew_derate,
                includes, step, resolved_end)

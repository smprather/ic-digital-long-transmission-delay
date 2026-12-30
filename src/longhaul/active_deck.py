"""The active (cycle) circuit: victim and neighbor wires on a common mesh."""

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from longhaul.catalog import Catalog
from longhaul.config import Config, resolve_models
from longhaul.deck import (
    QUIET_S,
    Deck,
    _active_input_header,
    _cell_lines,
    _corner_header,
    _end_header,
    _end_section_comment,
    _flip,
    _fmt_cap,
    _fmt_g,
    _fmt_res,
    _fmt_time,
    _header_block,
    _include_notes,
    _measure_header,
    _model_note,
    _node_block,
    _nodeset_note,
    _route_header,
    _slew_pcts,
    _supply_header,
    _supply_section_comments,
    _top_header,
    _tran_note,
    _vias_header,
    _wire_header,
    _wrap_comment,
    delay_target_level,
    initial_level,
    ir_measures,
    max_tran_ramp_seconds,
    measured_arrivals,
    mesh_rule,
    tran_step_rule,
)
from longhaul.errors import RouteError
from longhaul.liberty import Pvt, Thresholds
from longhaul.measure import Crossing, Measure, Signal, check_measure_names
from longhaul.model import (
    GRID_PER_UM,
    EndSpec,
    RouteInputs,
    WireModel,
    applied_vdd,
    end_spec,
)
from longhaul.sides import Aggressor, SideRoutes

CYCLE = "cycle"


def check_period(tech, route: RouteInputs, max_tran_ns: float | None) -> None:
    """Refuse a period whose half-cycle cannot contain the input ramp.

    With a transition limit the slower of the two limit ramps must fit in
    half a period; without one it is the pre-driver's configured stimulus ramp.
    """
    if max_tran_ns is None:
        slower_s = tech.cfg.stimulus_ramp_ns * 1e-9
    else:
        slower_s = max(max_tran_ramp_seconds(tech.th, "rise", max_tran_ns),
                       max_tran_ramp_seconds(tech.th, "fall", max_tran_ns))
    half_ns = route.sides.period_ns / 2
    if not half_ns * 1e-9 > slower_s:
        raise RouteError(
            f"sides.period_ns: half the period ({half_ns:.4g} ns) must exceed "
            f"the input ramp ({slower_s * 1e9:.4g} ns)")


@dataclass(frozen=True)
class CycleTiming:
    """The two measured windows of the second cycle, and the fixed stop time."""

    t0_s: float
    period_s: float

    def window(self, edge: str) -> tuple[float, float]:
        if edge == "rise":
            return (self.t0_s + self.period_s, self.t0_s + 1.5 * self.period_s)
        if edge == "fall":
            return (self.t0_s + 1.5 * self.period_s, self.t0_s + 2 * self.period_s)
        raise ValueError(f"unknown edge {edge!r}")

    @property
    def tstop_s(self) -> float:
        return self.t0_s + 2 * self.period_s


def mesh_positions(length_um: float, stage_um: float, staggers: Sequence[float],
                   taps_um: Sequence[float], max_piece_um: float) -> tuple[float, ...]:
    """Common mesh positions in µm, from 0 to `length_um`, on the 1e-6 grid.

    Landmarks are the ends, every victim stage boundary, every aggressor
    repeater position for the given staggers, and every tap. Each interval
    between consecutive landmarks is split into equal pieces of at most
    `max_piece_um`.
    """
    def grid(um: float) -> int:
        return round(um * GRID_PER_UM)

    n_stages = round(length_um / stage_um) if stage_um > 0 else 0
    marks = {0, grid(length_um)}
    for k in range(1, n_stages):
        marks.add(grid(k * stage_um))
    for stagger in staggers:
        for k in range(n_stages):
            marks.add(grid((k + stagger) * stage_um))
    for tap in taps_um:
        marks.add(grid(tap))
    positions: set[int] = set()
    ordered = sorted(marks)
    for start, stop in itertools.pairwise(ordered):
        span = stop - start
        if max_piece_um > 0:
            span_um = span / GRID_PER_UM
            pieces = max(1, math.ceil(span_um / max_piece_um - 1e-9))
        else:
            pieces = 1
        for i in range(pieces):
            positions.add(start + i * span // pieces)
    positions.add(grid(length_um))
    return tuple(p / GRID_PER_UM for p in sorted(positions))


def _square_wave_points(t0_s: float, period_s: float, delay_s: float, inverted: bool,
                        ramp_rise_s: float, ramp_fall_s: float,
                        vdd: float) -> list[tuple[float, float]]:
    """PWL points for a 50%-duty wave: the victim's edges, optionally inverted
    and delayed. Inverts by swapping each edge's direction, so an opposite
    aggressor's first edge is a fall from VDD."""
    first_level = vdd if inverted else 0.0
    points: list[tuple[float, float]] = [(0.0, first_level)]
    level = first_level
    for fraction, edge in ((0.0, "rise"), (0.5, "fall"), (1.0, "rise"), (1.5, "fall")):
        own_edge = _flip(edge) if inverted else edge
        to_level = vdd if own_edge == "rise" else 0.0
        ramp = ramp_rise_s if own_edge == "rise" else ramp_fall_s
        start = t0_s + delay_s + fraction * period_s
        points.append((start, level))
        points.append((start + ramp, to_level))
        level = to_level
    return points


def _pwl_text(points: Sequence[tuple[float, float]]) -> str:
    tokens = []
    previous = -math.inf
    for seconds, volts in points:
        if seconds <= previous:
            seconds = math.nextafter(previous, math.inf)
        stamp = f"{seconds:.12g}"
        if float(stamp) <= previous:
            stamp = repr(seconds)
        previous = float(stamp)
        tokens.append(f"{stamp} {volts:.6g}")
    return "PWL(" + " ".join(tokens) + ")"


def _side_header_text(cfg: Config, aggressor: Aggressor) -> str:
    if aggressor.mode == "shield":
        return f"shield, tapped to ground every {_fmt_g(cfg.shield_tap_um)} um"
    if aggressor.mode == "static0":
        return f"static0, stagger {_fmt_g(aggressor.stagger)}"
    return (f"{aggressor.mode}, phase {_fmt_g(aggressor.phase_deg)} deg, "
            f"stagger {_fmt_g(aggressor.stagger)}")


def _active_node_rows(cfg: Config, route: RouteInputs, wire: WireModel, end: EndSpec,
                      sides: SideRoutes, driven: Mapping[str, Aggressor],
                      outer_sides: set[str], has_p: bool,
                      predriver: bool = False) -> list[tuple[str, str]]:
    if predriver:
        rows = [
            ("pre", "ideal stimulus ramp into the pre-driver"),
            ("in", "stage 1 input (the pre-driver output)"),
        ]
    else:
        rows = [("in", "drive cell input (the stimulus)")]
    if wire.via_up_ohm > 0:
        rows.append(("o<k>", "stage k cell output, before its up-via"))
    rows.append(("vw<j>", "victim wire mesh node"))
    if has_p:
        rows.append(("p<k>", "stage k far end after its down-via: the next cell's input"))
    rows.append(("lw<j> rw<j>", "left/right neighbor mesh nodes"))
    for side in ("l", "r"):
        if side in outer_sides:
            rows.append((f"{side}xw<j>",
                         f"{'left' if side == 'l' else 'right'} outer route mesh node"))
    outputs = [f"{side}<k>o" for side in ("l", "r")
               if wire.via_up_ohm > 0 and side in driven]
    if outputs:
        rows.append((" ".join(outputs), "neighbor repeater outputs"))
    aligned = []
    if sides.timing == "aligned":
        for side in ("l", "r"):
            aggressor = sides.aggressor
            if aggressor.mode in ("same", "opposite"):
                aligned.append(f"{side}a<k>")
    if aligned:
        rows.append((" ".join(aligned), "aligned copy inputs"))
    if route.supply_pin_ohms > 0:
        rows.append(("vp<k> vg<k>",
                     "stage k cell power and ground pins, behind the supply resistors"))
    launched_pre = [f"{side}pre" for side in ("l", "r")
                    if predriver and side in driven and sides.timing != "aligned"
                    and sides.aggressor.mode in ("same", "opposite")]
    if launched_pre:
        rows.append((" ".join(launched_pre),
                     "launched side pre-driver inputs (ideal ramps)"))
    if end.kind == "restorer":
        rows.append(("ro eo", "restorer output, fanout load output"))
    elif end.kind == "end_load":
        rows.append(("eo", "end load output, unloaded"))
    rows.append(("vddn", "the neighbors' own rail"))
    rows.append(("vdd_r vddl_r", "route and load rails, behind their 0 V sense sources"))
    return rows


def _active_measure_notes(cfg: Config, th: Thresholds,
                          has_ir: bool) -> tuple[tuple[str, tuple[str, ...]], ...]:
    lo, hi = _slew_pcts(th, "rise")
    notes = [
        ("a_rise", tuple(_wrap_comment(
            f"a_<edge>: in at {_fmt_g(th.input_rise)}% in the measured window; "
            f"lo/hi/at<k>_<edge>: stage end k at {_fmt_g(lo)}%, {_fmt_g(hi)}% and the "
            f"delay level. Every crossing is optional: a missing one means the stage "
            f"did not switch in the window."))),
        ("q_rise", tuple(_wrap_comment(
            "q_rise/q_fall: route supply charge over each half-cycle window"))),
        ("i_init", tuple(_wrap_comment(
            "i_init: mean route supply current over the quiet window (leakage), amps"))),
    ]
    if has_ir:
        for edge in ("rise", "fall"):
            notes.append((f"irs_1_{edge}", tuple(_wrap_comment(
                f"IR self-drop of cell k: irp_k_{edge}/irg_k_{edge} are the mean "
                f"power/ground pin voltages from its input at "
                f"{_fmt_g(cfg.ir_window_start_pct)}% (irs_k_{edge}) to its output at "
                f"{_fmt_g(cfg.ir_window_end_pct)}% (ire_k_{edge}) of the swing"))))
    return tuple(notes)


def build_active_circuit(cfg: Config, pvt: Pvt, th: Thresholds, catalog: Catalog,
                         route: RouteInputs, wire: WireModel, n_stages: int,
                         end: EndSpec | None = None, *,
                         netlists: Mapping[str, Path],
                         drive_ohms: float,
                         max_tran_ns: float | None = None,
                         coarse_tran_s: Mapping[int, float] | None = None):
    """The cycle circuit: victim plus both neighbor wires on one common mesh.

    A same/opposite neighbor also carries an outer route the shields never
    see: a copy of the victim chain (repeaters, vias, end) on its own mesh,
    driven from `in` and laterally coupled to the neighbor.

    With aligned timing, each same/opposite neighbor and outer repeater is
    instead triggered by an E-source copy of the victim's same-stage input
    (inverted for an opposite neighbor); a static0 or shield side is untouched.

    Returns a `Circuit` with `edge == CYCLE`; every crossing measure is
    optional and windowed to the second cycle, so a missing crossing comes
    back absent instead of failing the run.
    """
    from longhaul.deck import Circuit

    if n_stages < 1:
        raise ValueError("n_stages must be at least 1")
    sides = route.sides
    shielded = route.shielded
    if not shielded and sides.timing == "aligned" and sides.mode in ("same", "opposite"):
        # Validation refuses these too; a direct call must not build a deck
        # whose copies read stage inputs its repeaters do not sit on.
        if sides.phase_deg != 0.0:
            raise ValueError(
                f"sides.phase_deg: must be 0 when sides.timing "
                f"is aligned, got {sides.phase_deg!r}")
        if sides.stagger != 0.0:
            raise ValueError(
                f"sides.stagger: must be 0 when sides.timing "
                f"is aligned, got {sides.stagger!r}")

    def side_aggressor(side: str) -> Aggressor:
        return Aggressor("shield") if shielded else sides.aggressor
    timing = CycleTiming(QUIET_S, sides.period_ns * 1e-9)
    cell = catalog.get(route.vth, route.family, route.drive)
    resolved_end = end if end is not None else end_spec(cfg, catalog, route)
    load = resolved_end.cell if resolved_end.kind == "end_load" else None
    restorer = resolved_end.cell if resolved_end.kind == "restorer" else None
    end_cell = resolved_end.cell
    last_cap = 0.0 if end_cell is None else end_cell.input_cap_f
    # Every rail follows the applied supply, not the Liberty voltage: the
    # boost models the operating rail raised above the library's characterized
    # voltage, all cells share the same supply_pin_ohms drop, and aligned
    # opposite mode copies the victim through `E{side}a ... vddn {victim_in} 1`,
    # which needs vddn == vdd. Liberty delay/capacitance tables stay read at
    # pvt.voltage (they are not re-characterized); only the stimulus, rails,
    # nodesets and thresholds (percentages of the swing) use the applied vdd.
    vdd = applied_vdd(pvt.voltage, route.vdd_boost_pct)
    predriver = True
    predriver_cell = catalog.resolve_predriver(
        route.predriver or cfg.predriver,
        route.vth,
        cfg.end_load_family,
        cfg.end_load_drive,
    )
    stimulus_ramp_s = cfg.stimulus_ramp_ns * 1e-9
    if max_tran_ns is None:
        ramp_rise = ramp_fall = stimulus_ramp_s
    else:
        ramp_rise = max_tran_ramp_seconds(th, "rise", max_tran_ns)
        ramp_fall = max_tran_ramp_seconds(th, "fall", max_tran_ns)
    decap = (catalog.resolve_decap(route.decap_cell)
             if route.decap_count > 0 and catalog.decaps else None)
    neighbor_decap = decap if route.decap_neighbors else None
    neighbor_decap_count = route.decap_count if route.decap_neighbors else 0
    cells: list = [cell]
    if predriver_cell.name not in {c.name for c in cells}:
        cells.append(predriver_cell)
    if resolved_end.cell is not None and resolved_end.cell.name not in {c.name for c in cells}:
        cells.append(resolved_end.cell)
    if decap is not None and decap.name not in {c.name for c in cells}:
        cells.append(decap)
    for c in cells:
        if c.name not in netlists:
            raise ValueError(f"no netlist for cell {c.name}")
    includes = tuple(dict.fromkeys(netlists[c.name] for c in cells))
    include_notes = _include_notes(cells, netlists, includes)
    model_note = _model_note(pvt)

    length = route.length_um
    stage_um = length / n_stages
    driven = {side: side_aggressor(side) for side in ("l", "r")}
    driven = {s: a for s, a in driven.items() if a.mode != "shield"}
    tap_um = cfg.shield_tap_um
    taps = ([i * tap_um for i in range(int(length // tap_um) + 1)] + [length]
            if shielded else [])
    mesh = mesh_rule(cfg, route, wire, n_stages, coarse_tran_s=coarse_tran_s)
    max_piece_um = mesh.max_piece_um
    positions = mesh_positions(length, stage_um,
                               [a.stagger for a in driven.values()], taps,
                               max_piece_um)

    def grid(um: float) -> int:
        return round(um * GRID_PER_UM)

    index_of = {grid(p): j for j, p in enumerate(positions)}
    victim_repeaters = {index_of[grid(k * stage_um)] for k in range(n_stages)}
    repeater_at: dict[str, set[int]] = {"vw": victim_repeaters}
    repeater_order: dict[str, list[int]] = {}
    for side, aggressor in driven.items():
        prefix = f"{side}w"
        order = [index_of[grid((k + aggressor.stagger) * stage_um)]
                 for k in range(n_stages)]
        repeater_order[prefix] = order
        repeater_at[prefix] = set(order)
    outer_sides = {side for side, a in driven.items() if a.mode in ("same", "opposite")}
    for side in outer_sides:
        repeater_at[f"{side}xw"] = set(victim_repeaters)
    tap_at: dict[str, set[int]] = {}
    for side in ("l", "r"):
        if side_aggressor(side).mode == "shield":
            tap_at[f"{side}w"] = {index_of[grid(t)] for t in taps}

    def start_node(prefix: str, j: int) -> str:
        if j in tap_at.get(prefix, set()):
            return "0"
        return f"{prefix}{j}b" if j in repeater_at.get(prefix, set()) else f"{prefix}{j}"

    def end_node(prefix: str, j: int) -> str:
        return "0" if j in tap_at.get(prefix, set()) else f"{prefix}{j}"

    elements: list[str] = []
    elements += _supply_section_comments(active=True,
                                         receiver=resolved_end.kind != "open",
                                         predriver=predriver)
    elements.append(f"VDD vdd 0 {vdd:.6g}")
    elements.append("VSENSE vdd vdd_r 0")
    elements.append(f"VDDL vddl 0 {vdd:.6g}")
    elements.append("VSENSEL vddl vddl_r 0")
    elements.append(f"VDDN vddn 0 {vdd:.6g}")
    if predriver:
        if max_tran_ns is None:
            ramp_note = f"an ideal full-swing ramp of {_fmt_time(ramp_rise)}"
        else:
            ramp_note = (f"rise ramp {_fmt_time(ramp_rise)}, "
                         f"fall ramp {_fmt_time(ramp_fall)}")
        stimulus = (f"Stimulus: pre holds its initial level for the {_fmt_time(QUIET_S)} "
                    f"quiet window (i_init), then {ramp_note} feeds a 50% duty square "
                    f"wave between 0 V and {_fmt_g(vdd)} V, period {_fmt_g(sides.period_ns)} ns; "
                    f"the pre-driver XP ({predriver_cell.name}) drives stage 1 input in directly.")
        elements += _wrap_comment(stimulus)
        elements.append("VIN pre 0 " + _pwl_text(_square_wave_points(
            timing.t0_s, timing.period_s, 0.0, predriver_cell.inverting,
            ramp_rise, ramp_fall, vdd)))
        elements.append(f"* Pre-driver: {predriver_cell.name}, outside the route supply sense.")
        elements += _cell_lines(predriver_cell, "P", "pre", "in", 0.0, "vdd")
    else:
        stimulus = (f"Stimulus: in holds 0 V for the {_fmt_time(QUIET_S)} quiet window "
                    f"(i_init), then a 50% duty square wave between 0 V and {_fmt_g(vdd)} V, "
                    f"period {_fmt_g(sides.period_ns)} ns; rise ramp "
                    f"{_fmt_time(ramp_rise)}, fall ramp {_fmt_time(ramp_fall)}.")
        elements += _wrap_comment(stimulus)
        elements.append("VIN in 0 " + _pwl_text(_square_wave_points(
            timing.t0_s, timing.period_s, 0.0, False, ramp_rise, ramp_fall, vdd)))
    for side in ("l", "r"):
        aggressor = side_aggressor(side)
        prefix = f"{side}w"
        side_name = "Left" if side == "l" else "Right"
        if aggressor.mode == "shield":
            elements.append(
                f"* {side_name} side (shield): grounded at the taps; zero-volt nodes "
                f"stand in for its waveform signals.")
            # A shield's terminals are ground itself, which neither simulator
            # can save; give its waveform signals constant-zero nodes instead.
            elements.append(f"V{side}src {side}src 0 0")
            elements.append(f"V{side}far {side}far 0 0")
            elements.append(f"V{side}xfar {side}xfar 0 0")
            continue
        if sides.timing == "aligned" and aggressor.mode in ("same", "opposite"):
            # Driven by E copies of the victim's stage inputs; no launched source.
            continue
        # A staggered source drives the lead-in mesh node at A directly.
        source_node = prefix + "0" if aggressor.stagger > 0 else f"{side}src"
        if aggressor.mode == "static0":
            elements.append(f"* {side_name} side source (static0): held at 0 V.")
            elements.append(f"V{side}src {source_node} 0 0")
        elif predriver:
            elements += _wrap_comment(
                f"{side_name} side source ({aggressor.mode}, phase "
                f"{_fmt_g(aggressor.phase_deg)} deg, stagger "
                f"{_fmt_g(aggressor.stagger)}): ideal ramp into pre-driver "
                f"{predriver_cell.name}.")
            delay = aggressor.phase_deg / 360 * timing.period_s
            source_inverted = predriver_cell.inverting != (aggressor.mode == "opposite")
            elements.append(f"V{side}src {side}pre 0 " + _pwl_text(
                _square_wave_points(timing.t0_s, timing.period_s, delay,
                                    source_inverted, ramp_rise,
                                    ramp_fall, vdd)))
            elements += _cell_lines(predriver_cell, f"{side}P", f"{side}pre", source_node,
                                    0.0, "vddn")
        else:
            elements.append(
                f"* {side_name} side source ({aggressor.mode}, phase "
                f"{_fmt_g(aggressor.phase_deg)} deg, stagger "
                f"{_fmt_g(aggressor.stagger)}): square wave.")
            delay = aggressor.phase_deg / 360 * timing.period_s
            elements.append(f"V{side}src {source_node} 0 " + _pwl_text(
                _square_wave_points(timing.t0_s, timing.period_s, delay,
                                    aggressor.mode == "opposite",
                                    ramp_rise, ramp_fall, vdd)))
        if side not in outer_sides:
            elements.append(f"V{side}xfar {side}xfar 0 0")

    def boundary_index(k: int) -> int:
        return index_of[grid(k * stage_um)]

    ends: list[str] = []
    drivers: list[str] = []
    node_in = "in"
    for k in range(1, n_stages + 1):
        last = k == n_stages
        start_idx = boundary_index(k - 1)
        end_idx = boundary_index(k)
        start = start_node("vw", start_idx)
        out = f"o{k}" if wire.via_up_ohm > 0 else start
        arrive = end_node("vw", end_idx)
        via = wire.via_down_end_ohm if last else wire.via_down_ohm
        has_down = (not last or resolved_end.kind != "open") and via > 0
        stage_end = f"p{k}" if has_down else arrive
        elements += _wrap_comment(
            f"Stage {k} of {n_stages}: X{k} ({cell.name}) drives {_fmt_g(stage_um)} "
            f"um of {route.layer} from {node_in}.")
        if wire.via_up_ohm > 0:
            via_part = f"up-via Rup{k} {_fmt_res(wire.via_up_ohm)}; "
        else:
            via_part = "no up-via; "
        if last and resolved_end.kind == "open":
            stage_via = "last stage ends at the open wire end"
        elif has_down:
            stage_via = f"down-via Rdn{k} {_fmt_res(via)} to {stage_end}"
        else:
            stage_via = f"no down-via; ends at {stage_end}"
        elements += _wrap_comment(
            f"mesh span vw{start_idx}..vw{end_idx} ({end_idx - start_idx} pieces); "
            f"{via_part}span total R {_fmt_res(wire.r_ohm_per_um * stage_um)}, "
            f"C {_fmt_cap(wire.c_f_per_um * stage_um)}; {stage_via}",
            first="*   ", cont="*   ")
        elements += _cell_lines(cell, str(k), node_in, out,
                                route.supply_pin_ohms, "vdd_r",
                                decap=decap, decap_count=route.decap_count,
                                decap_ohms=route.decap_pin_ohms)
        drivers.append(out)
        if wire.via_up_ohm > 0:
            elements.append(f"Rup{k} {out} {start} {wire.via_up_ohm:.6g}")
        if has_down:
            elements.append(f"Rdn{k} {arrive} p{k} {via:.6g}")
        ends.append(stage_end)
        node_in = stage_end

    target = ends[-1]
    arrivals_rise = list(measured_arrivals(cell, n_stages, "rise"))
    elements += _end_section_comment(resolved_end)
    nodeset_nodes: list[tuple[str, str]] = list(zip(drivers, arrivals_rise))
    if load is not None:
        elements += _cell_lines(load, "L", ends[-1], "eo",
                                route.supply_pin_ohms, "vddl_r")
        nodeset_nodes.append(("eo", _flip(arrivals_rise[-1])
                              if load.inverting else arrivals_rise[-1]))
    elif restorer is not None:
        elements += _cell_lines(restorer, "R", ends[-1], "ro",
                                route.supply_pin_ohms, "vdd_r",
                                decap=decap, decap_count=route.decap_count,
                                decap_ohms=route.decap_pin_ohms)
        elements += _cell_lines(restorer, "F", "ro", "eo",
                                route.supply_pin_ohms, "vddl_r",
                                m=resolved_end.fanout)
        target = "ro"
        arrivals_rise = list(measured_arrivals(cell, n_stages, "rise", restorer))
        nodeset_nodes.append(("ro", arrivals_rise[-1]))
        nodeset_nodes.append(("eo", _flip(arrivals_rise[-1])
                              if restorer.inverting else arrivals_rise[-1]))

    # The common mesh: series R and pi ground caps per wire, lateral caps to
    # each neighbor at corresponding nodes.
    couple_half = wire.c_couple_f_per_um / 2
    lateral_per_um = couple_half / 2
    cg_plain = wire.c_ground_f_per_um
    cg_both = wire.c_ground_f_per_um + couple_half
    shield_r = wire.neighbor_r_ohm_per_um if shielded else None
    if shielded and shield_r is None and wire.neighbor_width_um > 0:
        # Legacy wire models supply geometry and a single sheet resistance.
        shield_r = wire.r_ohm_per_um * wire.width_um / wire.neighbor_width_um
    mesh_texts = [
        "Mesh: one R/C chain per wire on the shared mesh breakpoints.",
        (f"Piece of length L: R = {wire.r_ohm_per_um:.4g} ohm/um x L; node ground cap "
         f"= cg x L / 2"),
        (f"with cg = {cg_plain * 1e15:.4g} fF/um (victim and a side with an outer route) "
         f"or {cg_both * 1e15:.4g} fF/um (an outer route, or a side without one)."),
        (f"lateral cap to each neighbor at each mesh node = "
         f"{wire.c_couple_f_per_um * 1e15:.4g}/4 fF/um x L = "
         f"{lateral_per_um * 1e15:.4g} fF/um x L;"),
        ("the unscaled coupling is split between the two neighbors and the two ends "
         "of the piece."),
    ]
    if shield_r is not None:
        mesh_texts.append(f"Shield R = {shield_r:.4g} ohm/um x L between ground taps.")
    for text in mesh_texts:
        elements += _wrap_comment(text)
    mesh_prefixes = ("vw", "lw", "rw") + tuple(
        f"{side}xw" for side in ("l", "r") if side in outer_sides)
    for j in range(len(positions) - 1):
        piece_um = positions[j + 1] - positions[j]
        for prefix in mesh_prefixes:
            a, b = start_node(prefix, j), end_node(prefix, j + 1)
            if not (a == "0" and b == "0"):
                r_per_um = (shield_r if prefix != "vw" and shield_r is not None
                            else wire.r_ohm_per_um)
                elements.append(f"R{prefix}{j} {a} {b} {r_per_um * piece_um:.6g}")
            if prefix == "vw":
                ground = wire.c_ground_f_per_um
            elif prefix.endswith("xw"):
                ground = wire.c_ground_f_per_um + couple_half
            elif prefix[0] in outer_sides:
                ground = wire.c_ground_f_per_um
            else:
                ground = wire.c_ground_f_per_um + couple_half
            half = ground * piece_um / 2
            if a != "0":
                elements.append(f"Cg{prefix}{j}a {a} 0 {half:.6g}")
            if b != "0":
                elements.append(f"Cg{prefix}{j}b {b} 0 {half:.6g}")
        lateral = couple_half * piece_um / 2
        for prefix in ("lw", "rw"):
            elements.append(f"Cl{prefix}{j}a {start_node('vw', j)} "
                            f"{start_node(prefix, j)} {lateral:.6g}")
            elements.append(f"Cl{prefix}{j}b {end_node('vw', j + 1)} "
                            f"{end_node(prefix, j + 1)} {lateral:.6g}")
        for side in ("l", "r"):
            if side in outer_sides:
                elements.append(f"Cl{side}xw{j}a {start_node(f'{side}w', j)} "
                                f"{start_node(f'{side}xw', j)} {lateral:.6g}")
                elements.append(f"Cl{side}xw{j}b {end_node(f'{side}w', j + 1)} "
                                f"{end_node(f'{side}xw', j + 1)} {lateral:.6g}")

    # The victim's own stage inputs: `in`, then each stage end but the last.
    # Aligned copies read these, never a restorer output.
    victim_inputs = ["in", *ends[:-1]]

    # Driven aggressor repeaters on the neighbor rail.
    for side, aggressor in driven.items():
        prefix = f"{side}w"
        first_edge = "fall" if aggressor.mode == "opposite" else "rise"
        arrivals = measured_arrivals(cell, n_stages, first_edge)
        aligned_side = sides.timing == "aligned" and aggressor.mode in ("same", "opposite")
        side_name = "Left" if side == "l" else "Right"
        side_lower = "left" if side == "l" else "right"
        if aligned_side:
            inverted = ", inverted" if aggressor.mode == "opposite" else ""
            text = (f"Neighbor repeaters {side_name} ({aggressor.mode}, aligned): "
                    f"X{side}1..X{side}{n_stages} on vddn; each stage input "
                    f"{side}a<k> is an E source copy of the victim stage input"
                    f"{inverted}.")
        elif aggressor.mode == "static0":
            text = (f"Neighbor repeaters {side_name} (static0): X{side}1.."
                    f"X{side}{n_stages} on vddn, driven from the {side_lower} side source "
                    f"held at 0 V.")
        else:
            text = (f"Neighbor repeaters {side_name} ({aggressor.mode}, launched): "
                    f"X{side}1..X{side}{n_stages} on vddn, driven by the {side_lower} side "
                    f"source.")
        elements += _wrap_comment(text)
        for k in range(n_stages):
            j = repeater_order[prefix][k]
            if aligned_side:
                victim_in = victim_inputs[k]
                if aggressor.mode == "opposite":
                    elements.append(f"E{side}a{k + 1} {side}a{k + 1} 0 vddn {victim_in} 1")
                else:
                    elements.append(f"E{side}a{k + 1} {side}a{k + 1} 0 {victim_in} 0 1")
                node_in = f"{side}a{k + 1}"
                if k > 0:
                    # The stage end that fed this repeater keeps its pin load.
                    if wire.via_down_ohm > 0:
                        i_node = f"{side}{k + 1}i"
                        elements.append(f"Rdn{side}{k + 1} {end_node(prefix, j)} {i_node} "
                                        f"{wire.via_down_ohm:.6g}")
                        elements.append(f"Cpin{side}{k + 1} {i_node} 0 {cell.input_cap_f:.6g}")
                    else:
                        elements.append(f"Cpin{side}{k + 1} {end_node(prefix, j)} 0 "
                                        f"{cell.input_cap_f:.6g}")
            elif k == 0 and aggressor.stagger == 0:
                node_in = f"{side}src"
            elif wire.via_down_ohm > 0:
                node_in = f"{side}{k + 1}i"
                elements.append(f"Rdn{side}{k + 1} {end_node(prefix, j)} {node_in} "
                                f"{wire.via_down_ohm:.6g}")
            else:
                node_in = end_node(prefix, j)
            out = f"{side}{k + 1}o" if wire.via_up_ohm > 0 else start_node(prefix, j)
            elements += _cell_lines(cell, f"{side}{k + 1}", node_in, out,
                                    route.supply_pin_ohms, "vddn",
                                    decap=neighbor_decap,
                                    decap_count=neighbor_decap_count,
                                    decap_ohms=route.decap_pin_ohms)
            nodeset_nodes.append((out, arrivals[k]))
            if wire.via_up_ohm > 0:
                elements.append(f"Rup{side}{k + 1} {out} {start_node(prefix, j)} "
                                f"{wire.via_up_ohm:.6g}")
        # Terminate active/static0 neighbor far ends with the same end structure.
        if load is not None or restorer is not None:
            far_arrive = end_node(prefix, len(positions) - 1)
            if wire.via_down_end_ohm > 0:
                far_pin = f"{side}ep"
                elements.append(f"Rdn{side}L {far_arrive} {far_pin} "
                                f"{wire.via_down_end_ohm:.6g}")
            else:
                far_pin = far_arrive
            if load is not None:
                elements += _cell_lines(load, f"{side}L", far_pin, f"{side}eo",
                                        route.supply_pin_ohms, "vddn")
                nodeset_nodes.append((f"{side}eo", _flip(arrivals[-1])
                                      if load.inverting else arrivals[-1]))
            elif restorer is not None:
                elements += _cell_lines(restorer, f"{side}R", far_pin, f"{side}ro",
                                        route.supply_pin_ohms, "vddn",
                                        decap=neighbor_decap,
                                        decap_count=neighbor_decap_count,
                                        decap_ohms=route.decap_pin_ohms)
                elements += _cell_lines(restorer, f"{side}F", f"{side}ro",
                                        f"{side}eo", route.supply_pin_ohms, "vddn",
                                        m=resolved_end.fanout)
                nodeset_nodes.append((f"{side}ro", arrivals[-1]))
                nodeset_nodes.append((f"{side}eo", _flip(arrivals[-1])
                                      if restorer.inverting else arrivals[-1]))

    # Outer routes: a copy of the victim chain on the neighbor rail, driven
    # from `in` and coupled only to its neighbor.
    for side in ("l", "r"):
        if side not in outer_sides:
            continue
        prefix = f"{side}xw"
        outer_in = outer_end = "in"
        aligned_outer = sides.timing == "aligned"
        side_name = "Left" if side == "l" else "Right"
        outer_aggressor = side_aggressor(side)
        if aligned_outer:
            text = (f"Outer route {side_name} ({outer_aggressor.mode}, aligned): a copy "
                    f"of the victim chain on vddn, each cell input {side}xa<k> an E "
                    f"source copy of the victim stage input, coupled laterally to "
                    f"{side}w through {side}xw mesh.")
        else:
            text = (f"Outer route {side_name} ({outer_aggressor.mode}): a copy of the "
                    f"victim chain on vddn from in, coupled laterally to {side}w "
                    f"through {side}xw mesh.")
        elements += _wrap_comment(text)
        for k in range(1, n_stages + 1):
            last = k == n_stages
            start = start_node(prefix, boundary_index(k - 1))
            out = f"{side}x{k}o" if wire.via_up_ohm > 0 else start
            if aligned_outer:
                victim_in = victim_inputs[k - 1]
                elements.append(f"E{side}xa{k} {side}xa{k} 0 {victim_in} 0 1")
                cell_in = f"{side}xa{k}"
            else:
                cell_in = outer_in
            elements += _cell_lines(cell, f"{side}x{k}", cell_in, out,
                                    route.supply_pin_ohms, "vddn",
                                    decap=neighbor_decap,
                                    decap_count=neighbor_decap_count,
                                    decap_ohms=route.decap_pin_ohms)
            nodeset_nodes.append((out, arrivals_rise[k - 1]))
            if wire.via_up_ohm > 0:
                elements.append(f"Rup{side}x{k} {out} {start} {wire.via_up_ohm:.6g}")
            arrive = end_node(prefix, boundary_index(k))
            via = wire.via_down_end_ohm if last else wire.via_down_ohm
            if (not last or resolved_end.kind != "open") and via > 0:
                elements.append(f"Rdn{side}x{k} {arrive} {side}xp{k} {via:.6g}")
                outer_end = f"{side}xp{k}"
            else:
                outer_end = arrive
            if aligned_outer and not last:
                # The stage end that fed the next repeater keeps its pin load.
                elements.append(f"Cpin{side}x{k} {outer_end} 0 {cell.input_cap_f:.6g}")
            outer_in = outer_end
        # The end cell sits behind the last via, as the victim's does.
        if load is not None:
            elements += _cell_lines(load, f"{side}xL", outer_end, f"{side}xeo",
                                    route.supply_pin_ohms, "vddn")
            nodeset_nodes.append((f"{side}xeo", _flip(arrivals_rise[-1])
                                  if load.inverting else arrivals_rise[-1]))
        elif restorer is not None:
            elements += _cell_lines(restorer, f"{side}xR", outer_end, f"{side}xro",
                                    route.supply_pin_ohms, "vddn",
                                    decap=neighbor_decap,
                                    decap_count=neighbor_decap_count,
                                    decap_ohms=route.decap_pin_ohms)
            elements += _cell_lines(restorer, f"{side}xF", f"{side}xro",
                                    f"{side}xeo", route.supply_pin_ohms, "vddn",
                                    m=resolved_end.fanout)
            nodeset_nodes.append((f"{side}xro", arrivals_rise[-1]))
            nodeset_nodes.append((f"{side}xeo", _flip(arrivals_rise[-1])
                                  if restorer.inverting else arrivals_rise[-1]))
    nodesets = tuple((node, initial_level(arr, vdd)) for node, arr in nodeset_nodes)

    measured_nodes = list(ends) + ([target] if restorer is not None else [])
    measures: list[Measure] = []
    crossing_names: list[str] = []
    for edge in ("rise", "fall"):
        start_s = timing.window(edge)[0]
        arrivals = measured_arrivals(cell, n_stages, edge, restorer)
        in_pct = th.input_rise if edge == "rise" else th.input_fall
        measures.append(Measure(
            f"a_{edge}", "when",
            targ=Crossing(Signal("v", "in"), in_pct / 100 * vdd, edge, after_s=start_s)))
        crossing_names.append(f"a_{edge}")
        if predriver:
            lo_in, hi_in = (x / 100 * vdd for x in _slew_pcts(th, edge))
            for prefix, level in (("inlo", lo_in), ("inhi", hi_in)):
                name = f"{prefix}_{edge}"
                measures.append(Measure(
                    name, "when",
                    targ=Crossing(Signal("v", "in"), level, edge, after_s=start_s)))
                crossing_names.append(name)
        for k, (node, arr) in enumerate(zip(measured_nodes, arrivals), start=1):
            lo, hi = (x / 100 * vdd for x in _slew_pcts(th, arr))
            at = delay_target_level(cfg, vdd, arr)
            signal = Signal("v", node)
            for name, level in ((f"lo{k}_{edge}", lo), (f"hi{k}_{edge}", hi),
                                (f"at{k}_{edge}", at)):
                measures.append(Measure(
                    name, "when", targ=Crossing(signal, level, arr, after_s=start_s)))
                crossing_names.append(name)
            if edge == "rise":
                # The node's previous transition (answering the first cycle's
                # falling input) must finish before the rise window opens.
                # Otherwise a first-cycle edge could land inside the second
                # cycle's window and be measured as if it answered that cycle.
                back = _flip(arr)
                measures.append(Measure(
                    f"pre{k}", "when",
                    targ=Crossing(signal, delay_target_level(cfg, vdd, back), back,
                                  after_s=timing.t0_s + 0.5 * timing.period_s)))
                crossing_names.append(f"pre{k}")
    sense = Signal("i", "VSENSE")
    measures.append(Measure("q_rise", "integ", signal=sense,
                            start_s=timing.window("rise")[0],
                            stop_s=timing.window("rise")[1]))
    measures.append(Measure("q_fall", "integ", signal=sense,
                            start_s=timing.window("fall")[0],
                            stop_s=timing.window("fall")[1]))
    measures.append(Measure("i_init", "avg", signal=sense, start_s=0.0,
                            stop_s=timing.t0_s))
    optional_names = list(crossing_names)
    if route.supply_pin_ohms > 0:
        # Both windows of every victim cell come from this one deck. Neighbour
        # cells and the load-rail cells are not route cells and are skipped.
        for edge in ("rise", "fall"):
            edge_arrivals = measured_arrivals(cell, n_stages, edge, restorer)
            specs = []
            for k in range(1, n_stages + 1):
                specs.append((
                    k, "in" if k == 1 else ends[k - 2],
                    edge if k == 1 else edge_arrivals[k - 2],
                    drivers[k - 1], edge_arrivals[k - 1], str(k)))
            if restorer is not None:
                specs.append((n_stages + 1, ends[-1], edge_arrivals[n_stages - 1],
                              "ro", edge_arrivals[n_stages], "R"))
            ir, ir_names = ir_measures(cfg, vdd, specs, suffix=f"_{edge}",
                                       after_s=timing.window(edge)[0])
            measures += ir
            optional_names += ir_names
    check_measure_names(measures)
    names = tuple(m.name for m in measures)

    def source_signal(side: str, aggressor: Aggressor) -> Signal:
        if aggressor.mode == "shield":
            return Signal("v", f"{side}src")
        if sides.timing == "aligned" and aggressor.mode in ("same", "opposite"):
            return Signal("v", f"{side}a1")
        if aggressor.stagger > 0:
            return Signal("v", f"{side}w0")
        return Signal("v", f"{side}src")

    def far_signal(side: str, aggressor: Aggressor) -> Signal:
        if aggressor.mode == "shield":
            return Signal("v", f"{side}far")
        return Signal("v", f"{side}w{len(positions) - 1}")

    def outer_far_signal(side: str) -> Signal:
        if side in outer_sides:
            return Signal("v", f"{side}xw{len(positions) - 1}")
        return Signal("v", f"{side}xfar")

    title = f"* longhaul {cell.name} x{n_stages} L={route.length_um:g}um cycle input"
    step_rule = tran_step_rule(cfg, wire, route, n_stages, cell, last_cap, drive_ohms,
                               coarse_tran_s=coarse_tran_s, max_tran_ns=max_tran_ns,
                               slew_derate=th.slew_derate)
    step = step_rule.step_ps
    rise_window = timing.window("rise")
    fall_window = timing.window("fall")
    cycle_texts = [
        (f"50% duty square wave, period {_fmt_g(sides.period_ns)} ns: two cycles, "
         f"measured in the second"),
        (f"(rise window {_fmt_g(rise_window[0] * 1e9)}-"
         f"{_fmt_g(rise_window[1] * 1e9)} ns, fall window "
         f"{_fmt_g(fall_window[0] * 1e9)}-{_fmt_g(fall_window[1] * 1e9)} ns)"),
    ]
    timing_text = (
        "timing launched (neighbors driven by their own sources)"
        if sides.timing == "launched"
        else "timing aligned (each neighbor repeater copies the victim stage input "
             "through an E source)")
    sides_texts = [
        (f"left: {_side_header_text(cfg, side_aggressor('l'))}; "
         f"right: {_side_header_text(cfg, side_aggressor('r'))}"),
        timing_text,
    ]
    if mesh.kind == "auto":
        assert mesh.l_max_um is not None and mesh.fraction is not None
        assert mesh.t_worst_s is not None
        mesh_rule_text = (
            f"auto mesh: L_max {_fmt_g(mesh.l_max_um)} um from "
            f"{_fmt_g(mesh.fraction)} x t_worst {_fmt_g(mesh.t_worst_s * 1e12)} ps / "
            f"(R {wire.r_ohm_per_um:.4g} ohm/um x C {wire.c_f_per_um * 1e15:.4g} fF/um)")
    elif mesh.kind == "fallback":
        mesh_rule_text = (
            "auto mesh fallback: no coarse measurement, 8 pieces per stage")
    elif mesh.kind == "explicit":
        mesh_rule_text = (
            f"explicit mesh: max piece {_fmt_g(float(cfg.mesh))} um")
    else:
        mesh_rule_text = f"mesh: {mesh.pieces_per_stage} pieces per stage"
    if cfg.accurate_mesh and mesh.pieces_per_stage >= 10:
        mesh_rule_text += ", at least 10 pieces per stage (accurate)"
    mesh_header_texts = [
        (f"victim and neighbor wires share {len(positions)} mesh points "
         f"({mesh.pieces_per_stage} pieces per stage, pieces of at most "
         f"{_fmt_g(max_piece_um)} um);"),
        mesh_rule_text + ";",
        (f"coupling {wire.c_couple_f_per_um * 1e15:.4g} fF/um as extracted "
         f"(never scaled: the neighbors are explicit), split between "
         f"the two neighbors as lateral caps"),
    ]
    has_p = any(node.startswith("p") for node in ends)
    header = [
        *_top_header("cycle input"),
        *_route_header(route, wire, cfg, cell, n_stages,
                       pieces_per_stage=mesh.pieces_per_stage,
                       max_piece_um=max_piece_um),
        *_wire_header(route, wire),
        *_vias_header(route, wire, resolved_end, n_stages),
        *_supply_header(route, pvt, decap=decap),
        *_end_header(resolved_end),
        *_corner_header(pvt),
        *_active_input_header(cell, th, ramp_rise, ramp_fall, max_tran_ns),
        *_measure_header(cfg, th, target, active=True),
        *_header_block("Cycle", cycle_texts),
        *_header_block("Sides", sides_texts),
        *_header_block("Mesh", mesh_header_texts),
        "*",
        *_node_block(_active_node_rows(
            cfg, route, wire, resolved_end, sides, driven, outer_sides, has_p,
            predriver=predriver)),
        "*",
    ]
    return Circuit(
        title=title, temperature_c=pvt.temperature, models=resolve_models(
            cfg.models, pvt.corner, [c.vth for c in cells if getattr(c, "vth", None)]),
        includes=includes, elements=tuple(elements), nodesets=nodesets,
        step_ps=step,
        tstop_s=timing.tstop_s, measures=tuple(measures),
        waveform=(Signal("v", "in"), Signal("v", target),
                  source_signal("l", side_aggressor("l")),
                  far_signal("l", side_aggressor("l")),
                  source_signal("r", side_aggressor("r")),
                  far_signal("r", side_aggressor("r")),
                  outer_far_signal("l"), outer_far_signal("r")),
        edge=CYCLE, n_stages=n_stages, names=names, derate=th.slew_derate,
        end=resolved_end, optional=tuple(optional_names),
        header=tuple(header), include_notes=include_notes, model_note=model_note,
        nodeset_note=_nodeset_note(),
        tran_note=_tran_note(cfg, step, timing.tstop_s, period_ns=sides.period_ns,
                             measured_s=step_rule.measured_s,
                             divisor=step_rule.divisor, input_s=step_rule.input_s),
        measure_notes=_active_measure_notes(cfg, th, route.supply_pin_ohms > 0),
        deck_lines=cfg.deck_lines)


@dataclass(frozen=True)
class CycleValues:
    """Per-edge values derived from one cycle run's crossing times."""

    edges: dict[str, dict[str, float]]
    infeasible: str | None
    charge_c: dict[str, float]
    i_init_a: float


def cycle_arrivals(measures: Sequence[Measure]) -> dict[str, tuple[str, ...]]:
    """Each window's arrival edge at every measured node, read from a cycle
    deck's `at<k>_<edge>` crossings: alternating along an inverter chain."""
    found: dict[str, dict[int, str]] = {"rise": {}, "fall": {}}
    for measure in measures:
        name, _, edge = measure.name.partition("_")
        if (name.startswith("at") and name[2:].isdigit() and edge in found
                and measure.targ is not None):
            found[edge][int(name[2:])] = measure.targ.edge
    return {edge: tuple(by_k[k] for k in sorted(by_k)) for edge, by_k in found.items()}


def transition(values: Mapping[str, float], edge: str, k: int,
               arrivals: Mapping[str, Sequence[str]] | None) -> float:
    """Node k's slew-band time in the `edge` window. A falling node crosses its
    upper level first, so with `arrivals` the result is signed: negative means
    the band was crossed backwards. Without them only the magnitude is known."""
    lo, hi = float(values[f"lo{k}_{edge}"]), float(values[f"hi{k}_{edge}"])
    if arrivals is None:
        return abs(hi - lo)
    return hi - lo if arrivals[edge][k - 1] == "rise" else lo - hi


def _subject(k: int, measured: int, restorer: bool) -> str:
    if k == 0:
        return "the input"
    if restorer and k == measured:
        return "the restorer output"
    return f"stage {k} end"


def _first_problem(values: Mapping[str, float], timing: CycleTiming, measured: int,
                   restorer: bool,
                   arrivals: Mapping[str, Sequence[str]] | None = None) -> str | None:
    """Why the crossings cannot describe the second cycle, or None.

    Every crossing must exist inside its window, and the stage arrivals must
    come in order (stage 1 is measured against the input's own threshold,
    which may differ from the delay target, so only later stages are
    ordered). With `arrivals` (from `cycle_arrivals`), every node must also
    have settled from the previous edge before the rise window opens, and
    every slew band must be crossed forwards.
    """
    for edge in ("rise", "fall"):
        end_s = timing.window(edge)[1]
        checks = [(f"a_{edge}", 0, "the input threshold")]
        for k in range(1, measured + 1):
            checks += [(f"lo{k}_{edge}", k, "the slew band"),
                       (f"hi{k}_{edge}", k, "the slew band"),
                       (f"at{k}_{edge}", k, "the delay target")]
        for name, k, what in checks:
            at = values.get(name)
            if at is None or at > end_s:
                return (f"{edge}-input window: {_subject(k, measured, restorer)} does not "
                        f"reach {what} by {end_s * 1e9:.4g} ns")
    if arrivals is not None:
        start_s = timing.window("rise")[0]
        for k in range(1, measured + 1):
            settled = values.get(f"pre{k}")
            if settled is None or settled > start_s:
                return (f"rise-input window: {_subject(k, measured, restorer)} has not "
                        f"settled from the previous edge by {start_s * 1e9:.4g} ns "
                        f"(its delay exceeds half the period, so a crossing in the "
                        f"window could belong to an earlier cycle)")
    for edge in ("rise", "fall"):
        for k in range(2, measured + 1):
            if values[f"at{k}_{edge}"] < values[f"at{k - 1}_{edge}"]:
                return (f"{edge}-input window: {_subject(k, measured, restorer)} crosses "
                        f"its delay target before stage {k - 1} end does")
        if arrivals is not None:
            for k in range(1, measured + 1):
                if transition(values, edge, k, arrivals) < 0:
                    return (f"{edge}-input window: {_subject(k, measured, restorer)} "
                            f"crosses its slew band backwards")
    return None


def derive_cycle(values: Mapping[str, float], timing: CycleTiming, measured: int,
                 *, restorer: bool = False,
                 arrivals: Mapping[str, Sequence[str]] | None = None) -> CycleValues:
    """Delay, transitions and stage delays per edge from crossing times.

    A missing or out-of-order crossing, one later than its window's end, or
    (with `arrivals`) a node not settled before the window makes the cycle
    infeasible at this period: `edges` is empty and `infeasible` names the
    first problem. The charges and leakage current are still reported.
    `restorer` only changes how the last measured node's problem is worded.
    Production callers pass `arrivals=cycle_arrivals(deck.measures)`.
    """
    charge = {"rise": float(values["q_rise"]), "fall": float(values["q_fall"])}
    i_init = float(values["i_init"])
    problem = _first_problem(values, timing, measured, restorer, arrivals)
    if problem is not None:
        return CycleValues(edges={}, infeasible=problem, charge_c=charge, i_init_a=i_init)
    edges: dict[str, dict[str, float]] = {}
    for edge in ("rise", "fall"):
        origin = float(values[f"a_{edge}"])
        derived = {"delay": float(values[f"at{measured}_{edge}"]) - origin}
        previous = origin
        for k in range(1, measured + 1):
            derived[f"tr_{k}"] = transition(values, edge, k, arrivals)
            at = float(values[f"at{k}_{edge}"])
            derived[f"d_{k}"] = at - previous
            previous = at
        edges[edge] = derived
    return CycleValues(edges=edges, infeasible=None, charge_c=charge, i_init_a=i_init)


def edge_view(deck: Deck, edge: str, measured: int) -> Deck:
    """The cycle deck seen as one lumped edge deck: its edge and lumped names,
    for the per-edge consumers (`stage_sigmas`, transitions, stage delays)."""
    names = (("delay",) + tuple(f"tr_{k}" for k in range(1, measured + 1))
             + tuple(f"d_{k}" for k in range(1, measured + 1)))
    return replace(deck, edge=edge, names=names, optional=())

"""Build ngspice decks for N repeated stages with a rising or falling input."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import longhaul
from longhaul.catalog import Catalog, Cell
from longhaul.config import (
    Config,
    ModelInclude,
    resolve_models,
    spice_include,
    spice_token,
)
from longhaul.errors import ConfigError
from longhaul.liberty import Pvt, Thresholds
from longhaul.meas_dialect import NGSPICE
from longhaul.measure import Crossing, Measure, Signal, check_measure_names
from longhaul.model import EndSpec, RouteInputs, WireModel, end_spec

QUIET_S = 100e-12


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
    models: tuple[ModelInclude, ...] = ()  # resolved model includes, in deck order
    measures: tuple[Measure, ...] = ()  # simulator-neutral specs, in meas-line order
    waveform: tuple[Signal, ...] = ()  # (v(in), v(target)) written by wrdata
    optional: tuple[str, ...] = ()  # measurement names that may be absent


@dataclass(frozen=True)
class Circuit:
    """A deck's simulator-neutral circuit: shared by every dialect renderer."""

    title: str
    temperature_c: float
    models: tuple[ModelInclude, ...]
    includes: tuple[Path, ...]
    elements: tuple[str, ...]  # the V, R, C and X lines, exactly as written today
    nodesets: tuple[tuple[str, float], ...]
    step_ps: float
    tstop_s: float
    measures: tuple[Measure, ...]
    waveform: tuple[Signal, ...]
    edge: str
    n_stages: int
    names: tuple[str, ...]
    derate: float
    end: EndSpec
    optional: tuple[str, ...] = ()  # measurement names that may be absent
    header: tuple[str, ...] = ()
    include_notes: tuple[str, ...] = ()
    model_note: str = ""
    nodeset_note: tuple[str, ...] = ()
    tran_note: tuple[str, ...] = ()
    measure_notes: tuple[tuple[str, tuple[str, ...]], ...] = ()


def deck_from_circuit(circuit: Circuit, text: str) -> Deck:
    """A Deck carrying `text` (one dialect's rendering) and the circuit's identity."""
    return Deck(text, circuit.edge, circuit.n_stages, circuit.tstop_s, circuit.names,
                circuit.derate, circuit.includes, circuit.step_ps, circuit.end,
                models=circuit.models, measures=circuit.measures,
                waveform=circuit.waveform, optional=circuit.optional)


def _check_edge(edge: str) -> None:
    if edge not in ("rise", "fall"):
        raise ValueError(f"edge must be 'rise' or 'fall', not {edge!r}")


def _fmt_g(value: float) -> str:
    return f"{value:g}"


def _fmt_res(ohms: float) -> str:
    if abs(ohms) >= 1000.0:
        return f"{ohms / 1000.0:.4g} kohm"
    return f"{ohms:.4g} ohm"


def _fmt_cap(farads: float) -> str:
    if abs(farads) >= 1e-12:
        return f"{farads * 1e12:.4g} pF"
    return f"{farads * 1e15:.4g} fF"


def _fmt_time(seconds: float) -> str:
    if abs(seconds) >= 1e-9:
        return f"{seconds * 1e9:.4g} ns"
    return f"{seconds * 1e12:.4g} ps"


def _wrap_comment(text: str, *, first: str = "* ", cont: str = "* ",
                  width: int = 100) -> list[str]:
    lines: list[str] = []
    prefix = first
    current = prefix
    for word in text.split():
        candidate = current + word if current == prefix else f"{current} {word}"
        if len(candidate) <= width:
            current = candidate
        else:
            if current != prefix:
                lines.append(current)
            prefix = cont
            current = prefix + word
    if current != prefix:
        lines.append(current)
    return lines


def _header_block(label: str, texts: Sequence[str]) -> list[str]:
    out: list[str] = []
    for i, text in enumerate(texts):
        prefix = f"* {(label if i == 0 else ''):<9}"
        out += _wrap_comment(text, first=prefix, cont="* " + " " * 9)
    return out


def _node_block(rows: Sequence[tuple[str, str]]) -> list[str]:
    out: list[str] = []
    cont = "* " + " " * 9 + " " * 13
    for i, (name, desc) in enumerate(rows):
        label = "Nodes" if i == 0 else ""
        current = f"* {label:<9}{name:<13}"
        first_word = True
        for word in desc.split():
            candidate = current + word if first_word else f"{current} {word}"
            first_word = False
            if len(candidate) <= 100:
                current = candidate
            else:
                out.append(current.rstrip())
                current = cont + word
        out.append(current.rstrip())
    return out


def _top_header(route_desc: str) -> list[str]:
    return [
        "*",
        (f"* Generated by longhaul {longhaul.__version__}: one probe of a repeated "
         f"route, {route_desc}."),
        "* Comment lines are documentation only; the probe cache key ignores them.",
        "*",
    ]


def _model_note(pvt: Pvt) -> str:
    return ("* Temperature and transistor models: the "
            f"{pvt.corner.lower()} corner section of the PDK library")


def _include_notes(cells: Sequence[Cell], netlists: Mapping[str, Path],
                   includes: Sequence[Path]) -> tuple[str, ...]:
    notes = []
    for path in includes:
        names = list(dict.fromkeys(c.name for c in cells if netlists[c.name] == path))
        notes.append("* Cell netlist for " + ", ".join(names))
    return tuple(notes)


def _route_header(route: RouteInputs, wire: WireModel, cfg: Config, cell: Cell,
                  n_stages: int) -> list[str]:
    station = "stage" if n_stages == 1 else "stages"
    polarity = ("inverting: stage outputs alternate" if cell.inverting
                else "non-inverting")
    return _header_block("Route", [
        f"{cell.name} ({route.family}, drive {route.drive}, vth {route.vth}), {polarity}",
        (f"{n_stages} {station} x {_fmt_g(route.length_um / n_stages)} um = "
         f"{_fmt_g(route.length_um)} um on {route.layer}, {cfg.pi_per_span} pi sections "
         f"per stage"),
        (f"width {_fmt_g(wire.width_um)} um (x{_fmt_g(route.width_factor)} min), "
         f"spacing {_fmt_g(wire.spacing_um)} um (x{_fmt_g(route.spacing_factor)} min)"),
        (f"neighbors: {route.below_layer} below at "
         f"{_fmt_g(route.below_density * 100)}% density, {route.above_layer} above at "
         f"{_fmt_g(route.above_density * 100)}% density"),
    ])


def _wire_header(route: RouteInputs, wire: WireModel) -> list[str]:
    texts = [
        (f"per um: R {wire.r_ohm_per_um:.4g} ohm, C {wire.c_f_per_um * 1e15:.4g} fF = "
         f"{wire.c_ground_f_per_um * 1e15:.4g} fF ground + "
         f"{wire.c_couple_f_per_um * 1e15:.4g} fF coupling"),
    ]
    scaled = []
    if wire.below_scale != 1:
        scaled.append(f"x {_fmt_g(wire.below_scale)} on the cap to "
                      f"{route.below_layer} below")
    if wire.above_scale != 1:
        scaled.append(f"x {_fmt_g(wire.above_scale)} on the cap to "
                      f"{route.above_layer} above")
    if scaled:
        texts.append(
            "; ".join(scaled) +
            f" (extracted: {wire.c_ground_raw_f_per_um * 1e15:.4g} fF ground + "
            f"{wire.c_couple_f_per_um * 1e15:.4g} fF coupling)")
    return _header_block("Wire", texts)


def _vias_header(route: RouteInputs, wire: WireModel, end: EndSpec,
                 n_stages: int) -> list[str]:
    up = wire.via_up_ohm > 0
    mid_down = wire.via_down_ohm > 0 and n_stages > 1
    last_down = end.kind != "open" and wire.via_down_end_ohm > 0
    if not (up or mid_down or last_down):
        return []
    parts = []
    if up:
        parts.append(f"pin up to {route.layer} {_fmt_res(wire.via_up_ohm)}")
    if mid_down:
        parts.append(f"{route.layer} down to pin {_fmt_res(wire.via_down_ohm)}")
    suffix = ""
    if last_down:
        if mid_down:
            suffix = f" (last stage {_fmt_res(wire.via_down_end_ohm)})"
        else:
            parts.append(f"last stage {route.layer} down to pin "
                         f"{_fmt_res(wire.via_down_end_ohm)}")
    elif end.kind == "open":
        suffix = " (no last-stage down-via at the open end)"
    plural = "cut" if wire.cuts == 1 else "cuts"
    text = f"{wire.cuts} {plural}: " + ", ".join(parts) + suffix
    return _header_block("Vias", [text])


def _supply_header(route: RouteInputs) -> list[str]:
    if route.supply_pin_ohms > 0:
        text = (f"{_fmt_res(route.supply_pin_ohms)} in series with every cell's power "
                f"pin and ground pin")
    else:
        text = "cell supply pins tied straight to the rails"
    return _header_block("Supply", [text])


def _end_cell_name(end: EndSpec) -> str:
    if end.cell is None:
        raise ValueError(f"{end.kind} end has no cell")
    return end.cell.name


def _end_header(end: EndSpec) -> list[str]:
    if end.kind == "end_load":
        text = f"end load {_end_cell_name(end)} at the far end"
    elif end.kind == "restorer":
        copies = "copy" if end.fanout == 1 else "copies"
        text = f"restorer {_end_cell_name(end)}, driving a fanout load of " \
               f"{end.fanout} {copies}"
    else:
        text = "open: nothing at the far end"
    return _header_block("End", [text])


def _corner_header(pvt: Pvt) -> list[str]:
    return _header_block("Corner", [
        f"{pvt.corner}, {_fmt_g(pvt.voltage)} V, {_fmt_g(pvt.temperature)} C"])


def _lumped_input_header(cell: Cell, th: Thresholds, edge: str,
                         max_tran_ns: float | None) -> list[str]:
    lower, upper = _slew_pcts(th, edge)
    if max_tran_ns is not None:
        ramp = max_tran_ramp_seconds(th, edge, max_tran_ns)
        crossing_ns = max_tran_ns * th.slew_derate
        return _header_block("Input", [
            (f"{edge} ramp over {_fmt_time(ramp)} full swing: {_fmt_g(lower)}-"
             f"{_fmt_g(upper)}% takes {_fmt_g(crossing_ns)} ns,"),
            f"the max-transition limit (derate {_fmt_g(th.slew_derate)})",
        ])
    slew = (cell.min_slew_rise_in if edge == "rise" else cell.min_slew_fall_in) \
        * th.time_unit_s
    return _header_block("Input", [
        (f"{edge} ramp over {_fmt_time(ramp_seconds(cell, th, edge))} full swing: "
         f"the cell's minimum characterized input slew {_fmt_time(slew)} "
         f"({_fmt_g(lower)}-{_fmt_g(upper)}%)"),
    ])


def _active_input_header(cell: Cell, th: Thresholds, ramp_rise: float,
                         ramp_fall: float, max_tran_ns: float | None) -> list[str]:
    lo_r, hi_r = _slew_pcts(th, "rise")
    lo_f, hi_f = _slew_pcts(th, "fall")
    if max_tran_ns is not None:
        crossing_ns = max_tran_ns * th.slew_derate
        return _header_block("Input", [
            (f"rise ramp over {_fmt_time(ramp_rise)} full swing, fall ramp over "
             f"{_fmt_time(ramp_fall)} full swing:"),
            (f"rise {_fmt_g(lo_r)}-{_fmt_g(hi_r)}% and fall {_fmt_g(lo_f)}-"
             f"{_fmt_g(hi_f)}% each take {_fmt_g(crossing_ns)} ns, the max-transition "
             f"limit (derate {_fmt_g(th.slew_derate)})"),
        ])
    slew_r = cell.min_slew_rise_in * th.time_unit_s
    slew_f = cell.min_slew_fall_in * th.time_unit_s
    return _header_block("Input", [
        (f"rise ramp over {_fmt_time(ramp_rise)} full swing: the cell's minimum "
         f"characterized input slew {_fmt_time(slew_r)} "
         f"({_fmt_g(lo_r)}-{_fmt_g(hi_r)}%)"),
        (f"fall ramp over {_fmt_time(ramp_fall)} full swing: the cell's minimum "
         f"characterized input slew {_fmt_time(slew_f)} "
         f"({_fmt_g(lo_f)}-{_fmt_g(hi_f)}%)"),
    ])


def _measure_header(cfg: Config, th: Thresholds, target: str, *,
                    active: bool = False) -> list[str]:
    in_pct = th.input_rise
    lo, hi = _slew_pcts(th, "rise")
    window = " in each window" if active else ""
    return _header_block("Measure", [
        (f"delay from in at {_fmt_g(in_pct)}% to the target {target} at "
         f"{_fmt_g(cfg.delay_target_swing_pct)}%{window}; transitions "
         f"{_fmt_g(lo)}-{_fmt_g(hi)}%"),
    ])


def _supply_section_comments(*, active: bool, receiver: bool = True) -> list[str]:
    lines = [
        "* Supplies. VDD feeds the route cells (drive cell, repeaters, restorer) through",
        ("* VSENSE, a 0 V source whose current is the route's supply current "
         "(energy, i_init)."),
    ]
    if receiver:
        lines += [
            "* VDDL feeds the receiver's cells (end load, restorer fanout) through VSENSEL,",
            "* so their charge stays out of the route's energy.",
        ]
    else:
        lines.append("* VDDL is the receiver's rail; the route ends open, so no cell sits on it.")
    if active:
        lines += [
            "* VDDN feeds the neighbor repeaters and outer routes through vddn, the",
            "* neighbors' rail, kept out of the route's energy.",
        ]
    return lines


def _nodeset_note() -> tuple[str, ...]:
    return (
        "* Operating-point hints: each cell output at its settled level before the edge.",
        "* .nodeset only guides the DC solve (.ic would hold the nodes and bias i_init).",
    )


def _tran_note(cfg: Config, step_ps: float, tstop_s: float,
               period_ns: float | None = None) -> tuple[str, ...]:
    if cfg.tran_step_auto:
        scale = ("" if cfg.tran_step_scale == 1
                 else f", x {_fmt_g(cfg.tran_step_scale)}")
        first = (f"Transient: {_fmt_g(step_ps)} ps step (auto: the fastest stage's "
                 f"estimated transition / 20, clamped to 1-10 ps{scale})")
    else:
        first = f"Transient: {_fmt_g(step_ps)} ps step (fixed by solve.tran_step)"
    if period_ns is not None:
        second = (f"stop {_fmt_time(tstop_s)}: the {_fmt_time(QUIET_S)} quiet window "
                  f"plus two cycles at {_fmt_g(period_ns)} ns.")
    else:
        second = (f"stop {_fmt_time(tstop_s)}: estimated from the route; longhaul "
                  f"doubles it and reruns if a measurement is missing.")
    return tuple(_wrap_comment(first) + _wrap_comment(second))


def _stage_span_note(*, k: int, n_stages: int, cell: Cell, route: RouteInputs,
                     wire: WireModel, cfg: Config, node_in: str, seg_total: float,
                     seg: float, m: int, r_seg: float, c_half: float,
                     stage_end: str, end_kind: str) -> list[str]:
    last = k == n_stages
    lines = _wrap_comment(
        f"Stage {k} of {n_stages}: X{k} ({cell.name}) drives {_fmt_g(seg_total)} um "
        f"of {route.layer} from {node_in}.")
    if wire.via_up_ohm > 0:
        via_part = f"up-via Rup{k} {_fmt_res(wire.via_up_ohm)}; "
    else:
        via_part = "no up-via; "
    line2 = (f"{via_part}{m} pi sections of {_fmt_g(seg)} um, each R "
             f"{_fmt_res(r_seg)} with {_fmt_cap(c_half)} at both ends")
    lines += _wrap_comment(line2, first="*   ", cont="*   ")
    r_total = wire.r_ohm_per_um * seg_total
    c_total = wire.c_f_per_um * seg_total
    if last and end_kind == "open":
        via_text = "last stage ends at the open wire end"
    else:
        via_ohm = wire.via_down_end_ohm if last else wire.via_down_ohm
        if via_ohm > 0:
            via_text = f"down-via Rdn{k} {_fmt_res(via_ohm)} to {stage_end}"
        else:
            via_text = f"no down-via; ends at {stage_end}"
    line3 = f"span total R {_fmt_res(r_total)}, C {_fmt_cap(c_total)}; {via_text}"
    if cfg.pull_ohms > 0:
        line3 += (f"; Rpull{k} {_fmt_res(cfg.pull_ohms)} from g{k} to ground "
                  f"(wire caps return to g{k})")
    lines += _wrap_comment(line3, first="*   ", cont="*   ")
    return lines


def _lumped_node_rows(cfg: Config, route: RouteInputs, wire: WireModel, end: EndSpec,
                      has_p: bool) -> list[tuple[str, str]]:
    rows = [("in", "drive cell input (the stimulus)")]
    if wire.via_up_ohm > 0:
        rows.append(("o<k>", "stage k cell output, before its up-via"))
    last_down = end.kind != "open" and wire.via_down_end_ohm > 0
    if wire.via_up_ohm > 0 and last_down:
        wire_desc = (f"stage k wire, i = 0..{cfg.pi_per_span} from the up-via to "
                     f"the down-via")
    elif wire.via_up_ohm > 0:
        wire_desc = (f"stage k wire, i = 0..{cfg.pi_per_span} from the up-via to "
                     f"the stage end")
    elif last_down:
        wire_desc = (f"stage k wire, i = 0..{cfg.pi_per_span} from the cell output "
                     f"to the down-via")
    else:
        wire_desc = (f"stage k wire, i = 0..{cfg.pi_per_span} from the cell output "
                     f"to the stage end")
    rows.append(("w<k>_<i>", wire_desc))
    if has_p:
        rows.append(("p<k>", "stage k far end after its down-via: the next cell's input"))
    if route.supply_pin_ohms > 0:
        rows.append(("vp<k> vg<k>",
                     "stage k cell power and ground pins, behind the supply resistors"))
    if cfg.pull_ohms > 0:
        rows.append(("g<k>",
                     "stage k wire cap ground return, pulled to ground through Rpull<k>"))
    if end.kind == "restorer":
        rows.append(("ro eo", "restorer output, fanout load output"))
    elif end.kind == "end_load":
        rows.append(("eo", "end load output, unloaded"))
    rows.append(("vdd_r vddl_r", "route and load rails, behind their 0 V sense sources"))
    return rows


def _end_section_comment(end: EndSpec) -> list[str]:
    if end.kind == "end_load":
        text = f"End load: XL ({_end_cell_name(end)}) at the far end on the load " \
               f"rail; its output eo is unloaded."
    elif end.kind == "restorer":
        text = (f"Restorer XR ({_end_cell_name(end)}) on the route rail restores the "
                f"polarity; delay and the last transition are read at its output ro. "
                f"Its fanout load XF (m={end.fanout}) sits on the load rail.")
    else:
        text = "Open end: the last span ends in nothing."
    return _wrap_comment(text)


def _lumped_measures_note(cfg: Config, th: Thresholds, edge: str, vdd: float,
                          target: str, restorer: bool,
                          has_ir: bool) -> tuple[tuple[str, tuple[str, ...]], ...]:
    lo, hi = _slew_pcts(th, "rise")
    tr_text = ("tr_k: transition at each stage end"
               + (" (ro for the restorer)" if restorer else "")
               + f", {_fmt_g(lo)}-{_fmt_g(hi)}% of {_fmt_g(vdd)} V, seconds")
    in_pct = th.input_rise if edge == "rise" else th.input_fall
    notes = [
        ("tr_1", tuple(_wrap_comment(tr_text))),
        ("delay", tuple(_wrap_comment(
            f"delay: in at {_fmt_g(in_pct)}% to the target {target} at "
            f"{_fmt_g(cfg.delay_target_swing_pct)}%; d_k: each stage's share, "
            f"they sum to delay"))),
        ("t_settle", tuple(_wrap_comment(
            "t_settle: when the target has covered 99% of its swing"))),
        ("i_init", tuple(_wrap_comment(
            "i_init: mean route supply current over the quiet window (leakage), amps"))),
        ("q_route", tuple(_wrap_comment(
            "q_route: route supply charge from the edge to t_settle, coulombs; "
            "energy = VDD x q_route less leakage"))),
    ]
    if has_ir:
        notes.append(("irs_1", tuple(_wrap_comment(
            "IR self-drop of cell k: irp_k/irg_k are the mean power/ground pin "
            "voltages from its input at "
            f"{_fmt_g(cfg.ir_window_start_pct)}% (irs_k) to its output at "
            f"{_fmt_g(cfg.ir_window_end_pct)}% (ire_k) of the swing"))))
    return tuple(notes)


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


def ir_cells(n_stages: int, restorer: bool) -> int:
    """The measured route cells: the N stages, plus the restorer as N+1."""
    return n_stages + (1 if restorer else 0)


def _ir_level(pct: float, arrival: str, vdd: float) -> float:
    return (pct if arrival == "rise" else 100 - pct) / 100 * vdd


def ir_measures(cfg: Config, vdd: float,
                cells: Sequence[tuple[int, str, str, str, str, str]],
                *, suffix: str = "", after_s: float = 0.0
                ) -> tuple[list[Measure], list[str]]:
    """Four IR measurements per route cell: window start, window end, both rails.

    `cells` tuples are (k, input node, input arrival edge, output node, output
    arrival edge, rail tag). The start crossing is the input's arrival edge at
    `ir_window_start_pct`; the end crossing is the output's arrival edge at
    `ir_window_end_pct`. A falling arrival mirrors each percentage. The
    averages use two plain `avg` specs, one per rail, because ngspice cannot
    average a difference.
    """
    measures: list[Measure] = []
    names: list[str] = []
    for k, input_node, input_arrival, output_node, output_arrival, tag in cells:
        start = f"irs_{k}{suffix}"
        end = f"ire_{k}{suffix}"
        measures.append(Measure(start, "when", targ=Crossing(
            Signal("v", input_node),
            _ir_level(cfg.ir_window_start_pct, input_arrival, vdd),
            input_arrival, after_s=after_s)))
        measures.append(Measure(end, "when", targ=Crossing(
            Signal("v", output_node),
            _ir_level(cfg.ir_window_end_pct, output_arrival, vdd),
            output_arrival, after_s=after_s)))
        names.extend((start, end))
        for name, node in ((f"irp_{k}{suffix}", f"vp{tag}"),
                           (f"irg_{k}{suffix}", f"vg{tag}")):
            measures.append(Measure(name, "avg", signal=Signal("v", node),
                                    start_at=start, stop_at=end))
            names.append(name)
    return measures, names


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


def port_nodes(cell: Cell, inp: str, out: str, power: str, ground: str) -> tuple[str, ...]:
    """One node per `.subckt` port, in the subckt's own order.

    An auxiliary rail pin gets the same node as the primary pin of its rail:
    the cell's own supply node, after its supply resistor, so the sense
    source sees the tap current.
    """
    aux = dict(cell.aux_rails)
    nodes = []
    for port in cell.subckt_ports:
        if port == cell.input_pin:
            nodes.append(inp)
        elif port == cell.output_pin:
            nodes.append(out)
        elif port == cell.power_pin:
            nodes.append(power)
        elif port == cell.ground_pin:
            nodes.append(ground)
        elif aux.get(port) == "power":
            nodes.append(power)
        elif aux.get(port) == "ground":
            nodes.append(ground)
        else:
            raise ConfigError(
                f"{cell.name}: .subckt port {port} has no rail mapping in "
                f"[cells.rail_pins]")
    return tuple(nodes)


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
    nodes = port_nodes(cell, inp, out, vp, vg)
    line = f"X{tag} " + " ".join(nodes) + f" {cell.name}"
    if m is not None:
        line += f" m={m}"
    lines.append(line)
    return lines


def spice_signal(signal: Signal) -> str:
    """The SPICE spelling of a signal: `v(<node>)`, or `i(<name lower-cased>)`."""
    return f"v({signal.name})" if signal.kind == "v" else f"i({signal.name.lower()})"


def ngspice_meas_line(measure: Measure) -> str:
    """One ngspice `meas tran` line for a simulator-neutral Measure.

    An `integ` end written `$&<stop_at>` refers to the settle time measured
    just above it: ngspice's control language substitutes `$&vector` before
    the integ command runs. Both windows and their names live in the
    `NGSPICE` dialect; this stays as its delegate for existing callers.
    """
    return NGSPICE.render(measure)


def build_circuit(cfg: Config, pvt: Pvt, th: Thresholds, catalog: Catalog, route: RouteInputs,
                  wire: WireModel, n_stages: int, edge: str,
                  tstop_s: float | None = None,
                  end: EndSpec | None = None,
                  *, netlists: Mapping[str, Path],
                  max_tran_ns: float | None = None) -> Circuit:
    if route.sides.active:
        from longhaul.active_deck import build_active_circuit

        return build_active_circuit(cfg, pvt, th, catalog, route, wire, n_stages,
                                    end=end, netlists=netlists,
                                    max_tran_ns=max_tran_ns)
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
    m = cfg.pi_per_span
    seg = seg_total / m
    r_seg = wire.r_ohm_per_um * seg
    c_half = wire.c_f_per_um * seg / 2

    cells = [cell] if resolved_end.cell is None else [cell, resolved_end.cell]
    for c in cells:
        if c.name not in netlists:
            raise ValueError(f"no netlist for cell {c.name}")
    includes = tuple(dict.fromkeys(netlists[c.name] for c in cells))
    include_notes = _include_notes(cells, netlists, includes)
    model_note = _model_note(pvt)

    title = f"* longhaul {cell.name} x{n_stages} L={route.length_um:g}um {edge} input"
    models = resolve_models(cfg.models, pvt.corner, [c.vth for c in cells])
    elements: list[str] = []
    # Two ideal supplies, each with a 0 V sense source: the route rail feeds the
    # drive cell, the repeaters and the restorer; the load rail feeds the end-load
    # cell or the restorer's fanout load, which belong to the receiver.
    elements += _supply_section_comments(active=False,
                                         receiver=resolved_end.kind != "open")
    elements.append(f"VDD vdd 0 {vdd:.6g}")
    elements.append("VSENSE vdd vdd_r 0")
    elements.append(f"VDDL vddl 0 {vdd:.6g}")
    elements.append("VSENSEL vddl vddl_r 0")
    v0, v1 = (0.0, vdd) if edge == "rise" else (vdd, 0.0)
    elements.append(
        f"* Stimulus: in holds {_fmt_g(v0)} V for the {_fmt_time(QUIET_S)} quiet "
        f"window (i_init), then ramps to {_fmt_g(v1)} V.")
    elements.append(
        f"VIN in 0 PWL(0 {v0:.6g} {QUIET_S:.6g} {v0:.6g} {QUIET_S + ramp:.6g} {v1:.6g})")

    ends: list[str] = []
    drivers = []  # each route stage's cell output node
    node_in = "in"
    for k in range(1, n_stages + 1):
        last = k == n_stages
        # without an up-via the cell output node is w{k}_0 itself
        out = f"o{k}" if wire.via_up_ohm > 0 else f"w{k}_0"
        wend = f"w{k}_{m}"
        via = wire.via_down_end_ohm if last else wire.via_down_ohm
        has_down = (not last or resolved_end.kind != "open") and via > 0
        stage_end = f"p{k}" if has_down else wend
        elements += _stage_span_note(
            k=k, n_stages=n_stages, cell=cell, route=route, wire=wire, cfg=cfg,
            node_in=node_in, seg_total=seg_total, seg=seg, m=m, r_seg=r_seg,
            c_half=c_half, stage_end=stage_end, end_kind=resolved_end.kind)
        elements += _cell_lines(cell, str(k), node_in, out, route.supply_pin_ohms, "vdd_r")
        drivers.append(out)
        gnd = f"g{k}" if cfg.pull_ohms > 0 else "0"
        if wire.via_up_ohm > 0:
            elements.append(f"Rup{k} o{k} w{k}_0 {wire.via_up_ohm:.6g}")
        names = [f"w{k}_{i}" for i in range(m + 1)]
        for i in range(m):
            elements.append(f"Ca{k}_{i} {names[i]} {gnd} {c_half:.6e}")
            elements.append(f"Cb{k}_{i} {names[i + 1]} {gnd} {c_half:.6e}")
            elements.append(f"R{k}_{i} {names[i]} {names[i + 1]} {r_seg:.6g}")
        if has_down:
            elements.append(f"Rdn{k} {wend} p{k} {via:.6g}")
        if cfg.pull_ohms > 0:
            elements.append(f"Rpull{k} g{k} 0 {cfg.pull_ohms:.6g}")
        ends.append(stage_end)
        node_in = stage_end

    # The restorer is a route cell, so it draws from the route rail; its fanout
    # load is the receiver's, so it draws from the load rail. The delay and the
    # last transition are measured at the restorer's output.
    target = ends[-1]
    arrivals = list(measured_arrivals(cell, n_stages, edge))
    elements += _end_section_comment(resolved_end)
    # Every standard-cell output gets its settled pre-edge level as a starting value, to help the
    # operating point converge: (node, arrival edge).
    nodeset_nodes = list(zip(drivers, arrivals))
    if load is not None:
        elements += _cell_lines(load, "L", ends[-1], "eo", route.supply_pin_ohms, "vddl_r")
        nodeset_nodes.append(("eo", _flip(arrivals[-1]) if load.inverting else arrivals[-1]))
    elif restorer is not None:
        elements += _cell_lines(restorer, "R", ends[-1], "ro", route.supply_pin_ohms, "vdd_r")
        elements += _cell_lines(restorer, "F", "ro", "eo", route.supply_pin_ohms, "vddl_r",
                                m=resolved_end.fanout)
        target = "ro"
        arrivals = list(measured_arrivals(cell, n_stages, edge, restorer))
        nodeset_nodes.append(("ro", arrivals[-1]))
        nodeset_nodes.append(("eo", _flip(arrivals[-1]) if restorer.inverting else arrivals[-1]))

    # `.nodeset` only guides the operating-point solve and leaves its solution
    # unbiased; `.ic` would hold the nodes through it and bias i_init. No `uic`.
    nodesets = tuple((node, initial_level(arr, vdd)) for node, arr in nodeset_nodes)
    step = tran_step_ps(cfg, wire, route, n_stages, cell, last_cap)
    measured = list(zip(ends, arrivals))
    if restorer is not None:
        measured.append((target, arrivals[-1]))
    measures: list[Measure] = []
    for k, (node, arr) in enumerate(measured, start=1):
        lo, hi = (x / 100 * vdd for x in _slew_pcts(th, arr))
        trig_level, targ_level = (lo, hi) if arr == "rise" else (hi, lo)
        node_signal = Signal("v", node)
        measures.append(Measure(
            f"tr_{k}", "trig_targ",
            trig=Crossing(node_signal, trig_level, arr),
            targ=Crossing(node_signal, targ_level, arr)))
    in_pct = th.input_rise if edge == "rise" else th.input_fall
    final = arrivals[-1]
    delay_trig = Crossing(Signal("v", "in"), in_pct / 100 * vdd, edge)
    measures.append(Measure(
        "delay", "trig_targ", trig=delay_trig,
        targ=Crossing(Signal("v", target), delay_target_level(cfg, vdd, final), final)))
    # Each stage's own delay: d_1 from the input threshold, d_k from stage end k-1,
    # each end read at the delay-target level for its own arrival edge. They share
    # delay's trig, its targ and every intermediate crossing, so they sum to delay.
    trig = delay_trig
    for k, (node, arr) in enumerate(measured, start=1):
        targ = Crossing(Signal("v", node), delay_target_level(cfg, vdd, arr), arr)
        measures.append(Measure(f"d_{k}", "trig_targ", trig=trig, targ=targ))
        trig = targ

    # Energy: settle time at 99% of the swing, the route supply's mean current
    # over the quiet interval before the edge (the DC operating point), and the
    # charge it delivers from the edge to settle.
    settle = (0.99 if final == "rise" else 0.01) * vdd
    sense = Signal("i", "VSENSE")
    measures.append(Measure(
        "t_settle", "when", targ=Crossing(Signal("v", target), settle, final)))
    measures.append(Measure("i_init", "avg", signal=sense, start_s=0.0, stop_s=QUIET_S))
    measures.append(Measure("q_route", "integ", signal=sense, start_s=QUIET_S,
                            stop_at="t_settle"))
    optional: list[str] = []
    if route.supply_pin_ohms > 0:
        # Only the route cells: the drive cell, every repeater, and the restorer.
        # The end-load cell and the restorer's fanout load are the receiver's.
        ir_cells_spec = []
        for k in range(1, n_stages + 1):
            ir_cells_spec.append((
                k, "in" if k == 1 else ends[k - 2],
                edge if k == 1 else arrivals[k - 2],
                drivers[k - 1], arrivals[k - 1], str(k)))
        if restorer is not None:
            ir_cells_spec.append((n_stages + 1, ends[-1], arrivals[n_stages - 1],
                                  "ro", arrivals[n_stages], "R"))
        ir, ir_names = ir_measures(cfg, vdd, ir_cells_spec)
        measures += ir
        optional += ir_names
    check_measure_names(measures)
    names = ("delay",) + tuple(f"tr_{k}" for k in range(1, len(measured) + 1))
    names += tuple(f"d_{k}" for k in range(1, len(measured) + 1))
    names += ("t_settle", "i_init", "q_route")
    names += tuple(optional)
    has_p = any(node.startswith("p") for node in ends)
    header = [
        *_top_header(f"{edge} input edge"),
        *_route_header(route, wire, cfg, cell, n_stages),
        *_wire_header(route, wire),
        *_vias_header(route, wire, resolved_end, n_stages),
        *_supply_header(route),
        *_end_header(resolved_end),
        *_corner_header(pvt),
        *_lumped_input_header(cell, th, edge, max_tran_ns),
        *_measure_header(cfg, th, target),
        "*",
        *_node_block(_lumped_node_rows(cfg, route, wire, resolved_end, has_p)),
        "*",
    ]
    notes = _lumped_measures_note(
        cfg, th, edge, vdd, target, restorer is not None,
        route.supply_pin_ohms > 0)
    return Circuit(
        title=title, temperature_c=pvt.temperature, models=models, includes=includes,
        elements=tuple(elements), nodesets=nodesets, step_ps=step, tstop_s=tstop_s,
        measures=tuple(measures),
        waveform=(Signal("v", "in"), Signal("v", target)),
        edge=edge, n_stages=n_stages, names=names, derate=th.slew_derate,
        end=resolved_end, optional=tuple(optional),
        header=tuple(header), include_notes=include_notes, model_note=model_note,
        nodeset_note=_nodeset_note(), tran_note=_tran_note(cfg, step, tstop_s),
        measure_notes=notes)


def render_shared(circuit: Circuit, *, header: bool = True) -> list[str]:
    """The SPICE cards both simulators read, in deck order, `.tran` card last."""
    lines: list[str] = list(circuit.header) if header else []
    if circuit.model_note:
        lines.append(circuit.model_note)
    lines.append(f".option TEMP={circuit.temperature_c:g}")
    for model in circuit.models:
        lines.append(f".lib {spice_token(model.path)} {model.section}")
    for i, include in enumerate(circuit.includes):
        if i < len(circuit.include_notes) and circuit.include_notes[i]:
            lines.append(circuit.include_notes[i])
        lines.append(f".include {spice_include(include)}")
    lines += circuit.elements
    lines += list(circuit.nodeset_note)
    lines += [f".nodeset v({node})={level:.6g}" for node, level in circuit.nodesets]
    lines += list(circuit.tran_note)
    lines.append(f".tran {circuit.step_ps:g}p {circuit.tstop_s:.6g} 0 {circuit.step_ps:g}p")
    return lines


def render_ngspice(circuit: Circuit, osdi: Sequence[Path]) -> str:
    """The ngspice deck text for a circuit.

    The shared `.tran` card is executed by `run` at the head of the second
    control block; everything else is as before the circuit split.
    """
    # The header follows the title; the OSDI control block comes before the shared cards.
    lines = [circuit.title, *circuit.header]
    shared = render_shared(circuit, header=False)
    # Parallelism is across ngspice processes, but the installed spinit asks for 8 OpenMP
    # threads per process (OMP_NUM_THREADS is overridden), so concurrent runs thrash.
    lines += [".control",
              "* One thread per ngspice: longhaul runs several ngspice processes at once.",
              "set num_threads=1"]
    if osdi:
        lines.append("* Load the compiled (OSDI) transistor models.")
        lines += [f"pre_osdi {spice_token(p)}" for p in osdi]
    lines.append(".endc")
    lines += shared
    lines += [".control", "run",
              "* Measurements: values in SI units, printed to the log as name = value."]
    note_map = dict(circuit.measure_notes)
    for measure in circuit.measures:
        lines += list(note_map.get(measure.name, ()))
        lines.append(ngspice_meas_line(measure))
    # The waveform is written undecimated: probe reads it and writes the
    # decimated copy, so decimation can never affect a measurement.
    if len(circuit.waveform) > 2:
        lines.append("* The waveforms longhaul keeps: in, the delay target and the "
                     "neighbor waveforms, undecimated.")
    else:
        lines.append("* The waveforms longhaul keeps: in and the delay target, "
                     "undecimated.")
    lines += ["set wr_singlescale", "set wr_vecnames",
              f"wrdata {circuit.edge}_wave_full.dat "
              + " ".join(spice_signal(s) for s in circuit.waveform),
              ".endc", ".end"]
    return "\n".join(lines) + "\n"


def build_deck(cfg: Config, pvt: Pvt, th: Thresholds, catalog: Catalog, route: RouteInputs,
               wire: WireModel, n_stages: int, edge: str,
               tstop_s: float | None = None,
               end: EndSpec | None = None,
               *, netlists: Mapping[str, Path],
               max_tran_ns: float | None = None) -> Deck:
    """The ngspice deck for a route: `render_ngspice` over `build_circuit`."""
    circuit = build_circuit(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s,
                            end=end, netlists=netlists, max_tran_ns=max_tran_ns)
    return deck_from_circuit(circuit, render_ngspice(circuit, cfg.osdi))

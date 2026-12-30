"""Shared deck helpers and renderers. The circuit is the cycle deck
(`active_deck.build_active_circuit`): victim and neighbors on one mesh."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import longhaul
from longhaul.catalog import Catalog, Cell, DecapCell
from longhaul.config import (
    ACCURATE_MESH_PIECES,
    DEFAULT_MESH,
    DEFAULT_MESH_PIECES,
    DEFAULT_MESH_RC_FRACTION,
    DEFAULT_TRAN_STEP_DIVISOR,
    Config,
    ModelInclude,
    spice_include,
    spice_token,
)
from longhaul.errors import ConfigError
from longhaul.liberty import Pvt, Thresholds
from longhaul.meas_dialect import NGSPICE
from longhaul.measure import Crossing, Measure, Signal
from longhaul.model import EndSpec, RouteInputs, WireModel, applied_vdd

QUIET_S = 100e-12


class AccuracyMode(StrEnum):
    CONFIGURED = "configured"
    VERY_LOW = "very_low"


@dataclass(frozen=True)
class Deck:
    text: str
    edge: str  # "cycle": the one deck of a probe
    n_stages: int
    tstop_s: float
    names: tuple[str, ...]  # cycle-measure names (a_<edge>, lo/hi/at<k>_<edge>, q_*, i_init, IR)
    derate: float
    includes: tuple[Path, ...] = ()  # the netlist files the deck includes
    tran_step_ps: float | None = None  # the step written into the .tran line
    end: EndSpec | None = None  # the structure at point B
    models: tuple[ModelInclude, ...] = ()  # resolved model includes, in deck order
    measures: tuple[Measure, ...] = ()  # simulator-neutral specs, in meas-line order
    waveform: tuple[Signal, ...] = ()  # (v(in), v(target)) written by wrdata
    optional: tuple[str, ...] = ()  # measurement names that may be absent
    accuracy: AccuracyMode = AccuracyMode.CONFIGURED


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
    end: EndSpec | None
    optional: tuple[str, ...] = ()  # measurement names that may be absent
    header: tuple[str, ...] = ()
    include_notes: tuple[str, ...] = ()
    model_note: str = ""
    nodeset_note: tuple[str, ...] = ()
    tran_note: tuple[str, ...] = ()
    measure_notes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    deck_lines: tuple[str, ...] = ()


def deck_from_circuit(circuit: Circuit, text: str, *,
                      accuracy: AccuracyMode = AccuracyMode.CONFIGURED) -> Deck:
    """A Deck carrying `text` (one dialect's rendering) and the circuit's identity."""
    return Deck(text, circuit.edge, circuit.n_stages, circuit.tstop_s, circuit.names,
                circuit.derate, circuit.includes, circuit.step_ps, circuit.end,
                models=circuit.models, measures=circuit.measures,
                waveform=circuit.waveform, optional=circuit.optional, accuracy=accuracy)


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
                  n_stages: int, *, pieces_per_stage: int | None = None,
                  max_piece_um: float | None = None) -> list[str]:
    station = "stage" if n_stages == 1 else "stages"
    polarity = ("inverting: stage outputs alternate" if cell.inverting
                else "non-inverting")
    mesh_text = ""
    if pieces_per_stage is not None and max_piece_um is not None:
        mesh_text = (f", {pieces_per_stage} mesh pieces per stage "
                     f"(max {_fmt_g(max_piece_um)} um)")
    return _header_block("Route", [
        f"{cell.name} ({route.family}, drive {route.drive}, vth {route.vth}), {polarity}",
        (f"{n_stages} {station} x {_fmt_g(route.length_um / n_stages)} um = "
         f"{_fmt_g(route.length_um)} um on {route.layer}{mesh_text}"),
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


def _supply_header(
    route: RouteInputs,
    pvt: Pvt | None = None,
    *,
    decap: DecapCell | None = None,
) -> list[str]:
    if route.supply_pin_ohms > 0:
        text = (f"{_fmt_res(route.supply_pin_ohms)} in series with every cell's power "
                f"pin and ground pin")
    else:
        text = "cell supply pins tied straight to the rails"
    lines = [text]
    if route.vdd_boost_pct != 0.0:
        # Only a boosted route gets this line: at 0% the header (and the
        # whole deck) stays byte-for-byte what it was before the boost.
        pct = route.vdd_boost_pct
        if pct > 0:
            headline = f"supply boosted {_fmt_g(pct)}% above the Liberty voltage"
        else:
            headline = f"supply drooped {_fmt_g(abs(pct))}% below the Liberty voltage"
        if pvt is not None:
            lines.append(
                f"{headline}: applied "
                f"{_fmt_g(applied_vdd(pvt.voltage, pct))} V "
                f"(Liberty tables read directly at {_fmt_g(pvt.voltage)} V)")
        else:
            lines.append(f"{headline} (Liberty tables read directly at library voltage)")
    if route.decap_count > 0:
        decap_name = decap.name if decap is not None else route.decap_cell
        if decap_name:
            decap_line = (
                f"{route.decap_count}x {decap_name} decap per stage driver "
                f"on instance supply nodes"
            )
            if route.decap_pin_ohms > 0:
                decap_line += f" ({_fmt_g(route.decap_pin_ohms)} ohm per rail/instance)"
            if route.decap_neighbors:
                decap_line += " (victim and neighbors)"
            lines.append(decap_line)
    return _header_block("Supply", lines)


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
    return _header_block("Input", [
        (f"pre-driver {cell.name} (same cell) drives stage 1 input in directly; "
         f"its own input is an ideal ramp over {_fmt_time(ramp_rise)} full swing:"),
        (f"in follows the cell's driven input slew across rise {_fmt_g(lo_r)}-"
         f"{_fmt_g(hi_r)}% and fall {_fmt_g(lo_f)}-{_fmt_g(hi_f)}%; the pre-driver is "
         f"not a stage and is outside the route supply energy"),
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


def _supply_section_comments(*, active: bool, receiver: bool = True,
                             predriver: bool = False) -> list[str]:
    lines = [
        "* Supplies. VDD feeds the route cells (drive cell, repeaters, restorer) through",
        ("* VSENSE, a 0 V source whose current is the route's supply current "
         "(energy, i_init)" + (";" if predriver else ".")),
    ]
    if predriver:
        lines.append("* the pre-driver draws outside VSENSE, so its charge is not route energy.")
    if receiver:
        lines += [
            "* VDDL feeds the receiver's cells (end load, restorer fanout) through VSENSEL,",
            "* so their charge stays out of the route's energy.",
        ]
    else:
        lines.append("* VDDL is the receiver's rail; the route ends open, so no cell sits on it.")
    if active:
        if predriver:
            lines += [
                "* VDDN feeds the neighbor repeaters, outer routes and side pre-drivers through",
                "* vddn, the neighbors' rail, kept out of the route's energy.",
            ]
        else:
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
               period_ns: float | None = None, *, measured_s: float | None = None,
               divisor: float | None = None,
               input_s: float | None = None) -> tuple[str, ...]:
    if cfg.tran_step_auto:
        scale = ("" if cfg.tran_step_scale == 1
                 else f", x {_fmt_g(cfg.tran_step_scale)}")
        div = _fmt_g(DEFAULT_TRAN_STEP_DIVISOR if divisor is None else divisor)
        if measured_s is not None:
            if input_s is not None and measured_s > input_s:
                first = (f"Transient: {_fmt_g(step_ps)} ps step (auto: min(coarse "
                         f"worst transition {_fmt_time(measured_s)}, stage-1 input "
                         f"{_fmt_time(input_s)}) / {div}{scale})")
            else:
                first = (f"Transient: {_fmt_g(step_ps)} ps step (auto: coarse worst "
                         f"transition {_fmt_time(measured_s)} / {div}{scale})")
        else:
            first = (f"Transient: {_fmt_g(step_ps)} ps step (auto fallback: fastest "
                     f"stage estimate / {div}, clamped to 1-10 ps{scale})")
    else:
        first = f"Transient: {_fmt_g(step_ps)} ps step (fixed by solve.tran_step)"
    if period_ns is not None:
        second = (f"stop {_fmt_time(tstop_s)}: the {_fmt_time(QUIET_S)} quiet window "
                  f"plus two cycles at {_fmt_g(period_ns)} ns.")
    else:
        second = (f"stop {_fmt_time(tstop_s)}: estimated from the route; longhaul "
                  f"doubles it and reruns if a measurement is missing.")
    return tuple(_wrap_comment(first) + _wrap_comment(second))


def _end_section_comment(end: EndSpec) -> list[str]:
    if end.kind == "end_load":
        text = f"End load: XL ({_end_cell_name(end)}) at the far end on the load " \
               f"rail; its output eo is unloaded."
    elif end.kind == "restorer":
        text = (f"Restorer XR ({_end_cell_name(end)}) on the route rail restores the "
                f"polarity; delay and the last transition are read at its output ro. "
                f"Its fanout load XF_1..XF_{end.fanout} ({end.fanout} copies) sits on the load rail.")
    else:
        text = "Open end: the last span ends in nothing."
    return _wrap_comment(text)


# The fallback auto step's floor and cap, in ps. They apply only when no
# coarse measurement exists; the measured auto rule is
# min(t_worst, stage-1 input transition) / divisor.
MIN_STEP_PS = 1.0
MAX_STEP_PS = 10.0
# The mesh RC fraction default is MESH_RC_FRACTION, a config key now;
# DEFAULT_MESH_RC_FRACTION is its default value.
MESH_RC_FRACTION = DEFAULT_MESH_RC_FRACTION


def stage_transition_estimates(wire: WireModel, route: RouteInputs, n_stages: int,
                               cell: Cell, end_cap_f: float,
                               drive_ohms: float) -> tuple[float, ...]:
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
        estimates.append(drive_ohms * (c_stage + load) + 0.5 * r_stage * c_stage)
    return tuple(estimates)


def nearest_coarse_tran(coarse_tran_s: Mapping[int, float] | None,
                        n_stages: int) -> float | None:
    """The measured worst transition used for N: same N, else the nearest coarse N.

    Ties resolve to the larger N. Non-finite or non-positive entries are ignored;
    None means no coarse measurement exists and the estimate fallback applies.
    """
    if not coarse_tran_s:
        return None
    usable: list[tuple[int, float]] = []
    for key, raw in coarse_tran_s.items():
        if isinstance(raw, bool):
            continue
        try:
            value = float(raw)
            n = int(key)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            usable.append((n, value))
    if not usable:
        return None
    for n, value in usable:
        if n == n_stages:
            return value
    _n, value = min(usable, key=lambda item: (abs(item[0] - n_stages), -item[0]))
    return value


def auto_tran_step_ps(wire: WireModel, route: RouteInputs, n_stages: int, cell: Cell,
                      end_cap_f: float, drive_ohms: float, *,
                      divisor: float = DEFAULT_TRAN_STEP_DIVISOR) -> float:
    """Fallback "auto" step in ps from the fastest stage's estimated transition.

    `clamp(fastest / divisor, 1 ps, 10 ps)`, used only when no coarse
    measurement exists. The estimate depends only on the route and N, never on
    the max-transition limit. The limit is separate in the probe key.
    """
    fastest = min(stage_transition_estimates(wire, route, n_stages, cell, end_cap_f,
                                             drive_ohms))
    # The estimate is in seconds; the floor and cap are in ps.
    fastest_ps = fastest * 1e12
    return min(max(fastest_ps / divisor, MIN_STEP_PS), MAX_STEP_PS)


@dataclass(frozen=True)
class StepRule:
    """The resolved transient step and which rule supplied it."""

    step_ps: float
    measured_s: float | None  # coarse worst transition, None on the estimate fallback
    divisor: float
    input_s: float | None = None  # stage-1 input transition cap, measured rule only


def stage1_input_transition_s(cfg: Config, slew_derate: float,
                              max_tran_ns: float | None) -> float:
    """The stage-1 input's transition between the slew thresholds, in seconds.

    With a limit the direct ideal ramp crosses that band in
    `max_tran_ns * slew_derate` ns. Without one the deck drives stage 1 from a
    pre-driver cell fed by `solve.stimulus_ramp_ns`; that configured ramp is the
    deck's transition estimate for the pre-driver output.
    """
    if max_tran_ns is not None:
        return max_tran_ns * 1e-9 * slew_derate
    return cfg.stimulus_ramp_ns * 1e-9


def tran_step_rule(cfg: Config, wire: WireModel | None = None,
                   route: RouteInputs | None = None, n_stages: int | None = None,
                   cell: Cell | None = None, end_cap_f: float = 0.0,
                   drive_ohms: float = 0.0, *,
                   coarse_tran_s: Mapping[int, float] | None = None,
                   max_tran_ns: float | None = None,
                   slew_derate: float = 1.0) -> StepRule:
    """Resolve the transient step in ps and its source.

    A fixed number ignores scaling. Auto uses the coarse deck's worst measured
    transition for this N (or the nearest coarse N), capped by the stage-1
    input's transition `t_in`, divided by the layer's solve.tran_step_divisor:
    `min(t_worst, t_in) / divisor`. `t_in` is the limit ramp
    (`max_tran_ns * 1e-9 * slew_derate`) when a limit is set, else the no-limit
    deck's pre-driver stimulus ramp (`solve.stimulus_ramp_ns`). The cap keeps
    the step fine enough to resolve the forced input edge; without it a slow
    deck's measured step can exceed the input edge and abort the transient.
    Only when no coarse measurement exists does it use the estimate rule and
    its 1-10 ps clamps. Both auto paths multiply by solve.tran_step_scale.
    """
    if not cfg.tran_step_auto:
        if cfg.tran_step_ps is None:
            raise TypeError("tran_step_ps needs a fixed number when tran_step is not auto")
        return StepRule(float(cfg.tran_step_ps), None, 0.0)
    if wire is None or route is None or n_stages is None or cell is None:
        raise TypeError(
            "tran_step_ps needs wire, route, n_stages and cell when tran_step is auto")
    divisor = cfg.tran_step_divisor.for_layer(route.layer)
    measured = nearest_coarse_tran(coarse_tran_s, n_stages)
    if measured is not None:
        input_s = stage1_input_transition_s(cfg, slew_derate, max_tran_ns)
        step_ps = min(measured, input_s) * 1e12 / divisor * cfg.tran_step_scale
        return StepRule(step_ps, measured, divisor, input_s)
    step_ps = (auto_tran_step_ps(wire, route, n_stages, cell, end_cap_f,
                                 drive_ohms, divisor=divisor)
               * cfg.tran_step_scale)
    return StepRule(step_ps, None, divisor)


def tran_step_ps(cfg: Config, wire: WireModel | None = None, route: RouteInputs | None = None,
                 n_stages: int | None = None, cell: Cell | None = None,
                 end_cap_f: float = 0.0, drive_ohms: float = 0.0, *,
                 coarse_tran_s: Mapping[int, float] | None = None,
                 max_tran_ns: float | None = None,
                 slew_derate: float = 1.0) -> float:
    """The transient step in ps: a fixed number or the auto/Scaled rule."""
    return tran_step_rule(cfg, wire, route, n_stages, cell, end_cap_f, drive_ohms,
                          coarse_tran_s=coarse_tran_s, max_tran_ns=max_tran_ns,
                          slew_derate=slew_derate).step_ps


@dataclass(frozen=True)
class MeshRule:
    """The resolved mesh piece count per stage and its source."""

    pieces_per_stage: int
    max_piece_um: float
    kind: str  # "auto", "fallback", "explicit" or "override"
    l_max_um: float | None = None
    fraction: float | None = None
    t_worst_s: float | None = None


def mesh_rule(cfg: Config, route: RouteInputs, wire: WireModel, n_stages: int, *,
              coarse_tran_s: Mapping[int, float] | None = None) -> MeshRule:
    """Resolve path.mesh to pieces per stage and the effective max piece length.

    "auto": L_max = sqrt(fraction * t_worst / (r_ohm_per_um * c_f_per_um)) in um,
    with t_worst from the coarse measurement at N (else nearest coarse N) and
    pieces = max(2, ceil(stage_um / L_max)). Without a coarse measurement the
    fallback is today's 8 pieces per stage. An explicit number is a max piece
    length in um with the same max(2, ceil(stage_um / number)) count. Accurate
    solve keeps at least ACCURATE_MESH_PIECES (10) pieces per stage.
    """
    if n_stages < 1:
        raise ValueError("n_stages must be at least 1")
    stage_um = route.length_um / n_stages
    if cfg.mesh_pieces is not None:
        pieces = max(1, int(cfg.mesh_pieces))
        return MeshRule(pieces, stage_um / pieces, "override")
    fraction = cfg.mesh_rc_fraction.for_layer(route.layer)
    l_max = None
    t_worst = None
    if cfg.mesh == DEFAULT_MESH:
        t_worst = nearest_coarse_tran(coarse_tran_s, n_stages)
        denom = wire.r_ohm_per_um * wire.c_f_per_um
        if t_worst is not None and denom > 0 and math.isfinite(denom):
            l_max = math.sqrt(fraction * t_worst / denom)
            pieces = max(2, math.ceil(stage_um / l_max - 1e-9))
            kind = "auto"
        else:
            pieces = DEFAULT_MESH_PIECES
            kind = "fallback"
    else:
        l_max = float(cfg.mesh)
        pieces = max(2, math.ceil(stage_um / l_max - 1e-9))
        kind = "explicit"
    if cfg.accurate_mesh:
        pieces = max(pieces, ACCURATE_MESH_PIECES)
    return MeshRule(pieces, stage_um / pieces, kind, l_max_um=l_max,
                    fraction=fraction, t_worst_s=t_worst)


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


def decap_port_nodes(decap: DecapCell, power: str, ground: str) -> tuple[str, ...]:
    """One node per decap `.subckt` port, tying primary and auxiliary rails."""
    aux = dict(decap.aux_rails)
    nodes = []
    for port in decap.subckt_ports:
        if port == decap.power_pin or aux.get(port) == "power":
            nodes.append(power)
        elif port == decap.ground_pin or aux.get(port) == "ground":
            nodes.append(ground)
        else:
            raise ConfigError(
                f"{decap.name}: .subckt port {port} has no rail mapping in "
                f"[cells.rail_pins]")
    return tuple(nodes)


def _cell_lines(cell: Cell, tag: str, inp: str, out: str, supply_ohms: float,
                rail: str, m: int | None = None,
                decap: DecapCell | None = None, decap_count: int = 0,
                decap_ohms: float = 0.0) -> list[str]:
    """One cell instance, its supply resistors, optional local decaps, and pin mapping.

    `rail` is the ideal supply it draws from: "vdd_r" for a route cell, "vddl_r"
    for a load cell. A 0 V sense source sits between the supply and each rail, so
    the route's charge can be integrated on its own. When `decap_ohms > 0`, each
    of the `decap_count` decap instances sits behind `decap_ohms` on VDD and VSS
    from `(vp, vg)`; as `N` identical parallel branches, that equals `decap_ohms / N`
    on each rail in series with `N` parallel decap instances. Multiplied subcircuit
    calls are expanded explicitly rather than using `m=`, because ngspice-47 overwrites
    inner `m=` values on merged PDK MOS subcircuits instead of multiplying them.
    """
    lines = []
    if supply_ohms > 0:
        vp, vg = f"vp{tag}", f"vg{tag}"
        effective_ohms = supply_ohms / (m if m is not None and m > 1 else 1)
        lines.append(f"Rvp{tag} {rail} {vp} {effective_ohms:.6g}")
        lines.append(f"Rvg{tag} {vg} 0 {effective_ohms:.6g}")
    else:
        vp, vg = rail, "0"
    nodes = port_nodes(cell, inp, out, vp, vg)
    if m is not None and m > 1:
        for i in range(1, m + 1):
            lines.append(f"X{tag}_{i} " + " ".join(nodes) + f" {cell.name}")
    else:
        lines.append(f"X{tag} " + " ".join(nodes) + f" {cell.name}")
    if decap is not None and decap_count > 0:
        if decap_ohms > 0:
            vdp, vdg = f"vdp{tag}", f"vdg{tag}"
            r_decap = decap_ohms / decap_count
            lines.append(f"Rvdp{tag} {vp} {vdp} {r_decap:.6g}")
            lines.append(f"Rvdg{tag} {vdg} {vg} {r_decap:.6g}")
        else:
            vdp, vdg = vp, vg
        d_nodes = decap_port_nodes(decap, vdp, vdg)
        if decap_count > 1:
            for i in range(1, decap_count + 1):
                lines.append(f"Xd{tag}_{i} " + " ".join(d_nodes) + f" {decap.name}")
        else:
            lines.append(f"Xd{tag} " + " ".join(d_nodes) + f" {decap.name}")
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
                  max_tran_ns: float | None = None,
                  drive_ohms: float,
                  coarse_tran_s: Mapping[int, float] | None = None) -> Circuit:
    """The one circuit: victim plus neighbor routes on a common mesh.

    `edge` is "cycle" and `tstop_s` is ignored (the cycle timing fixes the
    stop time); both stay in the signature for the site backends that call
    this builder with a named deck.
    """
    from longhaul.active_deck import build_active_circuit

    return build_active_circuit(cfg, pvt, th, catalog, route, wire, n_stages,
                                end=end, netlists=netlists, max_tran_ns=max_tran_ns,
                                drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)


def transient_stop_token(circuit: Circuit) -> str:
    """Render a transient stop at or beyond every fixed measurement window."""
    stop = max(circuit.tstop_s,
               max((m.stop_s for m in circuit.measures if m.stop_s is not None), default=0.0))
    text = f"{stop:.12g}"
    return text if float(text) >= stop else repr(stop)


def render_shared(circuit: Circuit, *, header: bool = True,
                  transient: bool = True) -> list[str]:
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
    if transient:
        lines.append(f".tran {circuit.step_ps:g}p {transient_stop_token(circuit)} 0 {circuit.step_ps:g}p")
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
    if circuit.deck_lines:
        lines.append("* User-configured deck lines (spice.deck_lines).")
        lines += list(circuit.deck_lines)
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
               max_tran_ns: float | None = None,
               drive_ohms: float,
               coarse_tran_s: Mapping[int, float] | None = None) -> Deck:
    """The ngspice deck for a route: `render_ngspice` over `build_circuit`."""
    circuit = build_circuit(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s,
                            end=end, netlists=netlists, max_tran_ns=max_tran_ns,
                            drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)
    return deck_from_circuit(circuit, render_ngspice(circuit, cfg.osdi))

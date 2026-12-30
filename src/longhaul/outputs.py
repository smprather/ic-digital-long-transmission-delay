"""The output registry: one vocabulary for the results panel, the CLI summary,
the sweep CSV, the sweep file's `outputs` list and the plot titles.

Every entry is a name, a label, a unit, a group and a function from a
`SolveResult` to a value. Derived values are computed here, so the panel, the
CLI and the JSON can never disagree about what a number means.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from longhaul import variation

if TYPE_CHECKING:
    from longhaul.solve import SolveResult

EM_DASH = "\u2014"

# Prefix ladder with "" at index 8, so a prefix index of -8..8 maps to y..Y.
_PREFIXES = ("q", "r", "y", "z", "a", "f", "p", "n", "u", "m", "",
             "k", "M", "G", "T", "P", "E", "Z", "Y", "R", "Q")
_UNPREFIXED_INDEX = _PREFIXES.index("")

# Leading unit token -> (canonical symbol, scale to that symbol's base unit).
_CANONICAL = {
    "s": ("s", 1.0),
    "m": ("m", 1.0),
    "J": ("J", 1.0),
    "W": ("W", 1.0),
    "F": ("F", 1.0),
    "V": ("V", 1.0),
    "A": ("A", 1.0),
    "ohm": ("ohm", 1.0),
    "um": ("m", 1e-6),
}  # No squared units: a prefix scales the metre before squaring (um2 is not 1e-6 m2).

SIG_DIGITS = 3

GROUP_TITLES = {"rc": "RC"}


def group_title(group: str) -> str:
    return GROUP_TITLES.get(group, group.capitalize())


@dataclass(frozen=True)
class Output:
    name: str
    label: str
    unit: str
    group: str
    derive: Callable[["SolveResult"], Any]
    kind: str = "number"  # "number", "integer" or "text"
    display: tuple[str, float] | None = None  # fixed (symbol, scale) for the panel
    template: str | None = None  # renders the value itself, e.g. "{value:.2f}x ideal"
    plottable: bool = True
    # Extra text for the panel's value cell tooltip (per-stage IR drop).
    detail: Callable[[SolveResult], str | None] | None = None
    listed: bool = True
    # Significant digits when formatting: the supply voltages need four, or a
    # millivolt drop on a >= 1 V rail rounds away to nothing at three.
    sig_digits: int = SIG_DIGITS


def _probe(result: "SolveResult"):
    return result.probe


def _delay_worst(result: "SolveResult") -> float | None:
    p = result.probe
    return None if p is None else max(p.delay_rise_s, p.delay_fall_s)


def _base_delay(result: "SolveResult") -> float | None:
    """The late-critical edge's nominal delay; the primary base measurement."""
    summary = _edge_variation(result)
    return None if summary is None else summary.base_s


def _late_delay(result: "SolveResult") -> float | None:
    """The late-critical edge's variation delay."""
    summary = _edge_variation(result)
    return None if summary is None else summary.late_s


def _worst_tran(result: "SolveResult") -> float | None:
    p = result.probe
    if p is None or not p.tran_rise_s or not p.tran_fall_s:
        return None
    return max(*p.tran_rise_s, *p.tran_fall_s)


def _worst_tran_where(result: "SolveResult") -> tuple[int | None, str | None]:
    p = result.probe
    if p is None or not p.tran_rise_s or not p.tran_fall_s:
        return None, None
    rise, fall = max(p.tran_rise_s), max(p.tran_fall_s)
    if rise >= fall:
        return p.tran_rise_s.index(rise) + 1, "rise"
    return p.tran_fall_s.index(fall) + 1, "fall"


def _energy_cycle(result: "SolveResult") -> float | None:
    p = result.probe
    if p is None or p.energy_rise_j is None or p.energy_fall_j is None:
        return None
    return p.energy_rise_j + p.energy_fall_j


def _ideal_ratio(result: "SolveResult") -> float | None:
    cycle, f = _energy_cycle(result), result.facts
    if cycle is None or f is None or f.c_sw_f <= 0:
        return None
    return cycle / (f.c_sw_f * f.vdd ** 2)


def _leakage(result: "SolveResult") -> float | None:
    p, f = result.probe, result.facts
    if p is None or f is None or p.i_init_rise_a is None or p.i_init_fall_a is None:
        return None
    return f.vdd * (p.i_init_rise_a + p.i_init_fall_a) / 2.0


def _ir_worst(result: SolveResult) -> tuple[float | None, int | None, str | None]:
    """(worst drop in volts, its stage, its output edge), or Nones with no probe."""
    p = result.probe
    if p is None:
        return None, None, None
    worst = None
    for edge, values in (("rise", p.stage_ir_out_rise_v),
                         ("fall", p.stage_ir_out_fall_v)):
        for stage, value in enumerate(values, start=1):
            if value is None:
                continue
            if worst is None or value > worst[0]:
                worst = (value, stage, edge)
    return worst if worst is not None else (None, None, None)


def _cell_vdd_min(result: SolveResult) -> float | None:
    """The worst cell-pin supply: the applied source minus the worst self-drop.

    None without facts/probe; the applied supply itself when there is no
    supply-pin resistance to drop across (or the measured drops are all
    exactly that case, reported as a 0.0 worst drop).
    """
    if result.facts is None or result.probe is None:
        return None
    worst = _ir_worst(result)[0]
    if worst is not None:
        return result.facts.vdd - worst
    if result.route.supply_pin_ohms == 0:
        return result.facts.vdd
    return None


def _ir_pct(result: SolveResult, volts: float | None) -> float | None:
    f = result.facts
    if volts is None or f is None or f.vdd <= 0:
        return None
    return 100.0 * volts / f.vdd


def _ir_worst_pct(result: SolveResult) -> float | None:
    return _ir_pct(result, _ir_worst(result)[0])


def _ir_edge_pct(result: SolveResult, edge: str) -> float | None:
    p = result.probe
    if p is None:
        return None
    values = (p.stage_ir_out_rise_v if edge == "rise" else p.stage_ir_out_fall_v)
    present = [value for value in values if value is not None]
    return _ir_pct(result, max(present)) if present else None


def _ir_detail(result: SolveResult) -> str | None:
    """One panel tooltip line per stage: `stage 3: rise 3.10 %, fall 3.42 %`."""
    p = result.probe
    if p is None or result.facts is None:
        return None
    if not p.stage_ir_out_rise_v and not p.stage_ir_out_fall_v:
        return None
    lines = []
    for i in range(max(len(p.stage_ir_out_rise_v), len(p.stage_ir_out_fall_v))):
        rise = (p.stage_ir_out_rise_v[i] if i < len(p.stage_ir_out_rise_v)
                else None)
        fall = (p.stage_ir_out_fall_v[i] if i < len(p.stage_ir_out_fall_v)
                else None)
        parts = []
        for edge, volts in (("rise", rise), ("fall", fall)):
            pct = _ir_pct(result, volts)
            parts.append(f"{edge} {pct:.2f} %" if pct is not None
                         else f"{edge} {EM_DASH}")
        lines.append(f"stage {i + 1}: " + ", ".join(parts))
    return "\n".join(lines)


def _elmore(result: "SolveResult") -> float | None:
    f = result.facts
    if f is None:
        return None
    driver = f.drive_ohms + f.via_up_ohm + f.via_down_end_ohm
    return driver * (f.c_total_f + f.end_input_cap_f) + 0.5 * f.r_total_ohm * f.c_total_f


def _cells(result: "SolveResult") -> int | None:
    return None if result.probe is None else result.cell_count


def _area(result: "SolveResult") -> float | None:
    return None if result.probe is None else result.cell_area_um2


def _area_per_mm(result: "SolveResult") -> float | None:
    area = _area(result)
    if area is None or result.route.length_um <= 0:
        return None
    return area / (result.route.length_um / 1000.0)


def _route_area_per_mm(result: "SolveResult") -> float | None:
    if result.geometry is None or result.geometry.um_per_bit is None:
        return None
    return result.geometry.um_per_bit * 1000.0


def _edge_variation(result: "SolveResult"):
    """The RSS summary of both edges, or None without a probe."""
    probe = result.probe
    if probe is None:
        return None
    return variation.summarize_probe(probe, getattr(result, "sigma_multiplier", 0.0))


def _variation_field(name: str) -> Callable[["SolveResult"], float | None]:
    return lambda result: (None if (v := _edge_variation(result)) is None
                           else getattr(v, name))


def _polarity_fix(result: "SolveResult") -> str | None:
    """None when no fix applied (a buffer, or an even N); "none" when an odd N
    inverts and no fix was usable; otherwise "even" or "restorer"."""
    return None if result.probe is None else result.polarity_fix


def _polarity_alt(result: "SolveResult") -> float | None:
    if result.probe is None or result.polarity_fix is None:
        return None
    if result.polarity_fix == "even":
        return result.polarity_delay_restorer_s
    if result.polarity_fix == "restorer":
        return result.polarity_delay_even_s
    return None


def _fact(name: str) -> Callable[["SolveResult"], float | None]:
    return lambda result: None if result.facts is None else getattr(result.facts, name)


def _probe_field(name: str) -> Callable[["SolveResult"], Any]:
    return lambda result: None if result.probe is None else getattr(result.probe, name)


def _geometry_field(name: str) -> Callable[[SolveResult], Any]:
    return lambda result: None if result.geometry is None else getattr(result.geometry, name)


def _rc_active(result: SolveResult) -> bool:
    return getattr(result, "probe", None) is not None


def _rc_split(f) -> tuple[float, float, float] | None:
    if (f.c_below_raw_f_per_um is None or f.c_above_raw_f_per_um is None
            or f.c_sub_raw_f_per_um is None):
        return None
    return (f.c_below_raw_f_per_um, f.c_above_raw_f_per_um, f.c_sub_raw_f_per_um)


def _rc_values(result: SolveResult, *, effective: bool,
               stage: bool) -> dict[str, float] | None:
    f = result.facts
    if f is None:
        return None
    n = f.n_stages
    if stage and n <= 0:
        return None
    factor = result.route.length_um / n if stage else result.route.length_um
    split = _rc_split(f)
    couple = f.c_couple_raw_f_per_um
    ground = f.c_ground_raw_f_per_um
    if split is not None:
        below, above, sub = split
        if effective:
            below *= f.below_scale
            above *= f.above_scale
            ground = below + above + sub
    values = {"couple": couple * factor, "ground": ground * factor}
    if split is not None:
        values.update({"below": below * factor, "above": above * factor,
                       "sub": sub * factor})
    return values


def _rc_total(result: SolveResult, *, effective: bool,
              stage: bool) -> float | None:
    values = _rc_values(result, effective=effective, stage=stage)
    if values is None:
        return None
    return values["couple"] + values["ground"]


def _rc_component(name: str) -> Callable[[SolveResult], float | None]:
    def derive(result: SolveResult) -> float | None:
        values = _rc_values(result, effective=True, stage=True)
        if values is None:
            return None
        f = result.facts
        split = _rc_split(f)
        if name == "couple":
            return values["couple"]
        if name == "ground":
            return None if split is not None else values["ground"]
        if split is None:
            return None
        if name == "below":
            if result.route.below_layer == "FOX":
                return values["below"] + values["sub"]
            return values["below"]
        if name == "above":
            # No layer above: hidden unless the backend still reports some cap there.
            if result.route.above_layer == "none" and values["above"] == 0:
                return None
            return values["above"]
        if name == "sub":
            return None if result.route.below_layer == "FOX" else values["sub"]
        raise ValueError(f"unknown RC component {name!r}")
    return derive


def _load_stage(result: SolveResult) -> float | None:
    stage = _rc_total(result, effective=True, stage=True)
    facts = result.facts
    if stage is None or facts is None:
        return None
    return stage + facts.stage_input_cap_f


def _r_stage(result: SolveResult) -> float | None:
    f = result.facts
    if f is None or f.n_stages <= 0:
        return None
    return f.r_ohm_per_um * result.route.length_um / f.n_stages


def _via_r_stage(result: SolveResult) -> float | None:
    f = result.facts
    if f is None:
        return None
    return f.via_up_ohm + f.via_down_ohm


def _rc_components_detail(result: SolveResult, *, effective: bool,
                          stage: bool) -> str | None:
    values = _rc_values(result, effective=effective, stage=stage)
    if values is None:
        return None
    f = result.facts
    if f is None:
        return None
    split = _rc_split(f)
    lines = [(f"{label(by_name('c_couple_stage_f'), result)}: "
              f"{format_si(values['couple'], 'F')}")]
    if split is None:
        lines.append(f"{label(by_name('c_ground_stage_f'), result)}: "
                     f"{format_si(values['ground'], 'F')}")
    else:
        under = values["below"]
        if result.route.below_layer == "FOX":
            under += values["sub"]
        lines.append(f"{label(by_name('c_below_stage_f'), result)}: "
                     f"{format_si(under, 'F')}")
        if result.route.above_layer != "none" or values["above"] != 0:
            lines.append(f"{label(by_name('c_above_stage_f'), result)}: "
                         f"{format_si(values['above'], 'F')}")
        if result.route.below_layer != "FOX":
            lines.append(f"{label(by_name('c_sub_stage_f'), result)}: "
                         f"{format_si(values['sub'], 'F')}")
    if effective:
        scaled = []
        if f.below_scale != 1:
            scaled.append(f"below x {f.below_scale:g}")
        if f.above_scale != 1:
            scaled.append(f"above x {f.above_scale:g}")
        if scaled:
            line = (", ".join(scaled) +
                    "; substrate and coupling as extracted")
        else:
            line = "as extracted"
        if _rc_active(result):
            line += "; the cycle deck simulates the neighbors"
        lines.append(line)
    return "\n".join(lines)


def _rc_detail_raw_route(result: SolveResult) -> str | None:
    return _rc_components_detail(result, effective=False, stage=False)


def _rc_detail_eff_route(result: SolveResult) -> str | None:
    return _rc_components_detail(result, effective=True, stage=False)


def _rc_detail_raw_stage(result: SolveResult) -> str | None:
    return _rc_components_detail(result, effective=False, stage=True)


def _rc_detail_eff_stage(result: SolveResult) -> str | None:
    return _rc_components_detail(result, effective=True, stage=True)


def _end_cell(result: SolveResult) -> str | None:
    probe = getattr(result, "probe", None)
    if probe is not None and getattr(probe, "end_cell", None):
        return probe.end_cell
    facts = result.facts
    return None if facts is None else facts.restorer_cell


def _load_detail(result: SolveResult) -> str | None:
    f = result.facts
    stage = _rc_total(result, effective=True, stage=True)
    if f is None or stage is None:
        return None
    if f.end_kind == "open":
        end = "no pin"
    elif f.end_kind == "restorer":
        name = _end_cell(result)
        end = (f"the restorer {name} and its fanout" if name
               else "the restorer and its fanout")
    else:
        name = _end_cell(result)
        end = f"the end load {name}" if name else "the end load"
    return (f"wire {format_si(stage, 'F')} + next cell input pin "
            f"{format_si(f.stage_input_cap_f, 'F')}; the last stage drives {end}")


def _wire_r_detail(result: SolveResult) -> str | None:
    f = result.facts
    if f is None or f.n_stages <= 0:
        return None
    stage_um = result.route.length_um / f.n_stages
    text = f"{format_si(f.r_ohm_per_um, 'ohm/um')} x {format_si(stage_um, 'um')}"
    if f.temperature_c is not None:
        text += f", at {f.temperature_c:g} C"
    return text


def _via_detail(result: SolveResult) -> str | None:
    f = result.facts
    if f is None:
        return None
    up = format_si(f.via_up_ohm, "ohm")
    down = format_si(f.via_down_ohm, "ohm")
    lines = [f"up {up} + down {down}"]
    if f.end_kind == "open":
        lines.append(f"last stage: up {up} only (open end)")
    else:
        target = _end_cell(result) or f.end_kind.replace("_", " ")
        lines.append(f"last stage: up {up} + down "
                     f"{format_si(f.via_down_end_ohm, 'ohm')} to the {target}")
    return "\n".join(lines)


REGISTRY: tuple[Output, ...] = (
    # Timing. The nominal worst-of-edges delay stays available, but the primary
    # base measurement is the variation summary's critical-edge base delay below.
    Output("delay_worst_s", "Worst nominal delay", "s", "timing", _delay_worst,
           plottable=False),
    Output("delay_rise_s", "Rise delay", "s", "timing", _probe_field("delay_rise_s")),
    Output("delay_fall_s", "Fall delay", "s", "timing", _probe_field("delay_fall_s")),
    Output("delay_early_s", "Early variation delay", "s", "variation",
           _variation_field("early_s")),
    Output("delay_base_s", "Base delay", "s", "variation",
           _variation_field("base_s")),
    Output("delay_late_s", "Late variation delay", "s", "variation", _variation_field("late_s")),
    Output("critical_edge", "Critical edge", "", "variation",
           _variation_field("critical_edge"), kind="text", plottable=False),
    Output("sigma_early_s", "Early sigma", "s", "variation",
           _variation_field("sigma_early_s")),
    Output("sigma_late_s", "Late sigma", "s", "variation",
           _variation_field("sigma_late_s")),
    Output("window_s", "Arrival window", "s", "variation", _variation_field("window_s")),
    Output("delay_per_um_s", "Late variation delay / length", "s/um", "variation",
           lambda r: (None if (late := _late_delay(r)) is None or r.route.length_um <= 0
                      else late / r.route.length_um),
           display=("ps/mm", 1e15)),
    Output("worst_tran_s", "Worst transition", "s", "timing", _worst_tran),
    Output("elmore_delay_s", "Elmore estimate (unrepeated)", "s", "timing", _elmore,
           plottable=False),
    Output("worst_tran_stage", "Worst transition stage", "", "timing",
           lambda r: _worst_tran_where(r)[0], kind="integer", plottable=False),
    Output("worst_tran_edge", "Worst transition edge", "", "timing",
           lambda r: _worst_tran_where(r)[1], kind="text", plottable=False),
    # Structure
    Output("n_stages", "Stages", "", "structure", _probe_field("n_stages"), kind="integer"),
    Output("stage_length_um", "Stage length", "um", "structure",
           _probe_field("stage_length_um")),
    Output("cells", "Cells", "", "structure", _cells, kind="integer"),
    Output("area_um2", "Total cell area", "um2", "structure", _area, display=("um2", 1.0)),
    Output("area_per_mm_um2", "Cell area / mm", "um2/mm", "structure", _area_per_mm,
           display=("um2/mm", 1.0)),
    Output("route_area_per_mm_um2", "Route area / mm", "um2/mm", "structure",
           _route_area_per_mm, display=("um2/mm", 1.0)),
    # Energy
    Output("energy_rise_j", "E(0->1)", "J", "energy", _probe_field("energy_rise_j")),
    Output("energy_fall_j", "E(1->0)", "J", "energy", _probe_field("energy_fall_j")),
    Output("energy_cycle_j", "Energy / cycle", "J", "energy", _energy_cycle),
    Output("power_per_ghz_w", "Power / frequency", "W/GHz", "energy",
           lambda r: None if _energy_cycle(r) is None else _energy_cycle(r) * 1e9),
    Output("energy_per_mm_j", "Energy / mm", "J/mm", "energy",
           lambda r: None if _energy_cycle(r) is None
           else _energy_cycle(r) / (r.route.length_um / 1000.0)),
    Output("ideal_ratio", "Energy vs ideal", "", "energy", _ideal_ratio,
           template="{value:.2f}x ideal"),
    Output("leakage_w", "Leakage power", "W", "energy", _leakage),
    # Supply (self-drop through supply.pin_ohms; not a grid analysis)
    Output("vdd_v", "Supply VDD", "V", "supply", _fact("vdd"),
           display=("V", 1.0), plottable=False, sig_digits=4),
    Output("cell_vdd_min_v", "Minimum dynamic VDD-VSS", "V", "supply",
           _cell_vdd_min, display=("V", 1.0), sig_digits=4),
    Output("ir_drop_pct", "IR drop (worst)", "%", "supply", _ir_worst_pct,
           template="{value:.2f} % of VDD", detail=_ir_detail),
    Output("ir_drop_v", "IR drop (worst)", "V", "supply",
           lambda r: _ir_worst(r)[0], display=("mV", 1e3), plottable=False),
    Output("ir_drop_rise_pct", "IR drop, output rise", "%", "supply",
           lambda r: _ir_edge_pct(r, "rise"), template="{value:.2f} %"),
    Output("ir_drop_fall_pct", "IR drop, output fall", "%", "supply",
           lambda r: _ir_edge_pct(r, "fall"), template="{value:.2f} %"),
    Output("ir_drop_stage", "IR drop worst stage", "", "supply",
           lambda r: _ir_worst(r)[1], kind="integer", plottable=False),
    Output("ir_drop_edge", "IR drop worst edge", "", "supply",
           lambda r: _ir_worst(r)[2], kind="text", plottable=False),
    # RC
    Output("c_raw_total_f", "Raw C, route", "F", "rc",
           lambda r: _rc_total(r, effective=False, stage=False),
           detail=_rc_detail_raw_route),
    Output("c_total_f", "Effective C, route", "F", "rc",
           lambda r: _rc_total(r, effective=True, stage=False),
           detail=_rc_detail_eff_route),
    Output("c_raw_stage_f", "Raw C / stage", "F", "rc",
           lambda r: _rc_total(r, effective=False, stage=True),
           detail=_rc_detail_raw_stage),
    Output("c_stage_f", "Effective C / stage", "F", "rc",
           lambda r: _rc_total(r, effective=True, stage=True),
           detail=_rc_detail_eff_stage),
    Output("c_couple_stage_f", "  Coupling, both sides", "F", "rc",
           _rc_component("couple"), plottable=False),
    Output("c_below_stage_f", "  Under", "F", "rc",
           _rc_component("below"), plottable=False),
    Output("c_above_stage_f", "  Over", "F", "rc",
           _rc_component("above"), plottable=False),
    Output("c_sub_stage_f", "  Substrate, between the stripes below", "F", "rc",
           _rc_component("sub"), plottable=False),
    Output("c_ground_stage_f", "  Above + below", "F", "rc",
           _rc_component("ground"), plottable=False),
    Output("load_stage_f", "Load / stage", "F", "rc", _load_stage,
           detail=_load_detail),
    Output("r_stage_ohm", "Wire R / stage", "ohm", "rc", _r_stage,
           detail=_wire_r_detail),
    Output("via_r_stage_ohm", "Via R / stage", "ohm", "rc", _via_r_stage,
           plottable=False, detail=_via_detail),
    # Wire
    Output("r_ohm_per_um", "R / um", "ohm/um", "wire", _fact("r_ohm_per_um"),
           plottable=False),
    Output("c_f_per_um", "C / um (effective)", "F/um", "wire", _fact("c_f_per_um"),
           plottable=False),
    Output("c_ground_f_per_um", "C to ground / um (effective)", "F/um", "wire",
           _fact("c_ground_f_per_um"), plottable=False),
    Output("c_couple_f_per_um", "Coupling C / um", "F/um", "wire",
           _fact("c_couple_f_per_um"), plottable=False),
    Output("r_total_ohm", "Total wire R", "ohm", "wire", _fact("r_total_ohm"),
           plottable=False, listed=False),
    Output("min_space_um", "Requested space", "um", "wire",
           _geometry_field("min_space_um"), display=("um", 1.0), plottable=False),
    Output("space_um", "Actual space", "um", "wire",
           _geometry_field("space_um"), display=("um", 1.0)),
    Output("um_per_bit", "Signal pitch", "um/bit", "wire",
           _geometry_field("um_per_bit"), display=("um/bit", 1.0)),
    Output("tracks_per_bit", "Tracks / bit", "", "wire",
           _geometry_field("tracks_per_bit"), kind="integer"),
    Output("track_pitch_um", "Track pitch", "um", "wire",
           _geometry_field("pitch_um"), display=("um", 1.0), plottable=False),
    # Polarity
    Output("polarity_fix", "Polarity fix", "", "polarity", _polarity_fix, kind="text",
           plottable=False),
    Output("polarity_alt_delay_s", "Alternative fix delay", "s", "polarity", _polarity_alt,
           plottable=False),
)

_BY_NAME = {o.name: o for o in REGISTRY}
_RENAMED = {"min_gap_um": "min_space_um", "gap_um": "space_um"}


def canonical_name(name: str) -> str:
    return _RENAMED.get(name, name)


def names() -> tuple[str, ...]:
    return tuple(o.name for o in REGISTRY)


def plottable_names() -> tuple[str, ...]:
    names = [o.name for o in REGISTRY if o.plottable]
    if "delay_base_s" in names:
        names.remove("delay_base_s")
        names.insert(0, "delay_base_s")
    return tuple(names)


def by_name(name: str) -> Output:
    return _BY_NAME[canonical_name(name)]


# A probe's energies are the victim rail's window charge, leakage included,
# so the panel and the CLI say so.
_CYCLE_LABELS = {
    "energy_rise_j": "E(0->1), incl. leakage",
    "energy_fall_j": "E(1->0), incl. leakage",
    "energy_cycle_j": "Energy / cycle, incl. leakage",
}


def label(output: Output, result: "SolveResult") -> str:  # noqa: UP037
    """The label `output` carries for `result`: probe energies are renamed."""
    probe = getattr(result, "probe", None)
    if probe is not None and output.name in _CYCLE_LABELS:
        return _CYCLE_LABELS[output.name]
    route = getattr(result, "route", None)
    if route is not None:
        if output.name == "c_below_stage_f":
            if route.below_layer == "FOX":
                return "  Below: FOX"
            return f"  Below: {route.below_layer} at {route.below_density * 100:g}%"
        if output.name == "c_above_stage_f":
            if route.above_layer == "none":
                return "  Above"
            return f"  Above: {route.above_layer} at {route.above_density * 100:g}%"
    return output.label


def groups() -> tuple[str, ...]:
    seen: list[str] = []
    for o in REGISTRY:
        if o.group not in seen:
            seen.append(o.group)
    return tuple(seen)


def in_group(group: str) -> tuple[Output, ...]:
    return tuple(o for o in REGISTRY if o.group == group)


def shown(output: Output, result: "SolveResult") -> bool:
    """Whether the results panel and the CLI summary list `output` for `result`.

    An entry with no value is left out. The polarity group is the exception: it
    appears exactly when the solve applied, or tried to apply, a polarity fix,
    so a buffer route and an inverter whose smallest N was already even omit it.
    """
    if not output.listed:
        return False
    if output.group == "polarity":
        return result.polarity_fix is not None
    return output.derive(result) is not None


def values(result: "SolveResult") -> dict[str, Any]:
    """Every registry name mapped to its value for `result`."""
    return {o.name: o.derive(result) for o in REGISTRY}


def _render(mantissa: float, sig: int = SIG_DIGITS) -> str:
    """`mantissa` at `sig` significant digits, trailing zeros kept."""
    if not math.isfinite(mantissa):
        return f"{mantissa}"
    rounded = float(f"{mantissa:.{sig}g}")
    if rounded == 0:
        return "0"
    exponent = math.floor(math.log10(abs(rounded)))
    decimals = max(0, sig - 1 - exponent)
    return f"{rounded:.{decimals}f}"


def _si_factor(value: float, scale: float, sig: int) -> tuple[float, str]:
    exponent = math.floor((math.log10(abs(value)) + math.log10(scale)) / 3)
    index = max(0, min(len(_PREFIXES) - 1, exponent + _UNPREFIXED_INDEX))
    factor = scale * 10.0 ** (-3 * (index - _UNPREFIXED_INDEX))
    if index < len(_PREFIXES) - 1 and float(f"{abs(value) * factor:.{sig}g}") >= 1000:
        index += 1
        factor = scale * 10.0 ** (-3 * (index - _UNPREFIXED_INDEX))
    return factor, _PREFIXES[index]


def format_si(value: float | None, unit: str, sig: int = SIG_DIGITS) -> str:
    """`value` with an SI prefix chosen from its magnitude, at `sig` significant digits.

    The leading unit token carries the prefix; a denominator such as `/um` or
    `/GHz` is left alone. A token that is not a prefixable SI unit renders
    unprefixed. The prefix advances at 1000, with scientific notation beyond
    the largest prefix.
    """
    if value is None:
        return EM_DASH
    if value == 0:
        return f"0 {unit}"
    if not math.isfinite(value):
        return f"{value} {unit}"
    leading, _, suffix = unit.partition("/")
    suffix = f"/{suffix}" if suffix else ""
    canonical = _CANONICAL.get(leading)
    if canonical is None:
        return f"{_render(value, sig)} {unit}"
    symbol, scale = canonical
    factor, prefix = _si_factor(value, scale, sig)
    mantissa = value * factor
    text = f"{mantissa:.{sig - 1}e}" if abs(mantissa) >= 1000 else _render(mantissa, sig)
    return f"{text} {prefix}{symbol}{suffix}"


def si_prefix(value: float, unit: str) -> tuple[float, str]:
    """The factor that scales `value` (in `unit`) to its SI prefix, and the prefixed unit.

    Uses format_si's prefix choice and its bump at 1000; an unknown unit, a zero or
    a non-finite value gives (1.0, unit).
    """
    leading, _, suffix = unit.partition("/")
    suffix = f"/{suffix}" if suffix else ""
    canonical = _CANONICAL.get(leading)
    if canonical is None or value == 0 or not math.isfinite(value):
        return 1.0, unit
    symbol, scale = canonical
    factor, prefix = _si_factor(value, scale, SIG_DIGITS)
    return factor, f"{prefix}{symbol}{suffix}"


def format_output(output: Output, value: Any) -> str:
    """The panel and CLI rendering of one registry value."""
    if value is None:
        return EM_DASH
    if output.template is not None:
        return output.template.format(value=value)
    if output.kind == "text":
        return str(value)
    if output.kind == "integer":
        return f"{int(value)}"
    if output.display is not None:
        symbol, scale = output.display
        return f"{_render(value * scale, output.sig_digits)} {symbol}"
    return format_si(value, output.unit, output.sig_digits)


def format_delta(output: Output, delta: float) -> str:
    """A signed difference of two `output` values, in the unit the panel shows it."""
    if delta == 0:
        return "0"
    sign = "+" if delta > 0 else ""
    if output.kind == "integer":
        return f"{sign}{round(delta)}"
    if output.template is not None:
        return sign + output.template.format(value=delta)
    if output.display is not None:
        symbol, scale = output.display
        return f"{sign}{_render(delta * scale, output.sig_digits)} {symbol}"
    return sign + format_si(delta, output.unit, output.sig_digits)

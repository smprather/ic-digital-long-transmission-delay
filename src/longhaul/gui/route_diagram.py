"""The Solve tab schematic: symbolic view of the whole simulation.

Shows the victim chain, both same-layer neighbors, and any secondary (outer)
aggressors in a two-part layout:
  1. Overview (top): all active lanes across the route (eliding middle stages
     when narrow), A/B markers, end structure, and dotted per-stage couplings.
  2. Zoom (bottom): one selected stage drawn with each interconnect as a pi
     model (R, via R, Cg/2 to ground, Cg plane-split footnote, and dotted Cc
     coupling capacitors — slanted when a neighbor is staggered).

`build_schematic_scene` produces a pure-data `SchematicScene` of `SceneItem`s,
and `draw_schematic` renders it through `QPainter` so the on-screen widget and
the PNG/SVG slide exports share a single vector drawing routine.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field, replace
from functools import partial
from math import ceil
from pathlib import Path
from typing import cast

from PyQt6.QtCore import QBuffer, QIODevice, QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
)
from PyQt6.QtSvg import QSvgGenerator
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
from longhaul.gui import format as gui_format
from longhaul.gui.theme import (
    MONO_FONTS,
    SchematicColors,
    UI_FONTS,
    current_theme,
    install_fonts,
)
from longhaul.model import applied_vdd, wire_geometry
from longhaul.sides import Aggressor, SideRoutes

# Legacy single-row elision constants (kept for `_needed`/`_fit` compatibility).
GATE_WIDTH = 40
GATE_HEIGHT = 22
GATE_PAD = 3
BUBBLE_RADIUS = 3
NODE_PAD = 3
WIRE_MIN = 8
VERTICAL_PAD = 4
SYMBOL_GAP = 4
NAME_SCALES = (1.0, 0.9, 0.8, 0.7)

# Default presentation slide size for PNG/SVG exports.
EXPORT_WIDTH = 1280
EXPORT_HEIGHT = 760
# Minimum virtual canvas size at which the Overview + Zoom labels stay legible;
# smaller widgets lay out at this size (preserving aspect) and scale uniformly.
MIN_DRAW_WIDTH = 920.0
MIN_DRAW_HEIGHT_3LANE = 345.0
MIN_DRAW_HEIGHT_5LANE = 380.0
ZOOM_MIN = 1.0
ZOOM_MAX = 4.0
ZOOM_STEPS = (1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0)
_DRAG_THRESHOLD_PX = 4.0

_POLARITY_WORDS = {
    "restorer": "polarity restored",
    "even": "polarity preserved",
    "none": "polarity not restored",
}
_STATE_MESSAGES = {
    "awaiting": "awaiting a result \u2026",
    "no_design": "no design meets the limit",
    "failed": "the solve failed",
    "cancelled": "the solve was cancelled",
}


@dataclass(frozen=True)
class DiagramCell:
    """One drawn symbol: a stage, the restorer, the end load or a fanout load."""

    name: str
    inverting: bool
    caption: str
    role: str  # "stage", "restorer", "end_load" or "fanout"
    stage: int | None = None
    fanout: int = 1


@dataclass(frozen=True)
class DiagramSpan:
    """A wire between two symbols; `route` spans carry the layer and the length."""

    kind: str  # "route" or "terminal"
    layer: str | None = None
    length_um: float | None = None
    labelled: bool = False

    @property
    def label(self) -> str:
        if self.kind != "route" or self.layer is None or self.length_um is None:
            return ""
        return f"{self.layer}\n{_um(self.length_um)}"


@dataclass(frozen=True)
class DiagramNode:
    """Point A or point B; B carries the dashed measurement boundary."""

    name: str
    caption: str


@dataclass(frozen=True)
class DiagramOmission:
    """A collapsed run of stages, drawn as a dotted continuation and a range."""

    first: int
    last: int

    @property
    def label(self) -> str:
        if self.first == self.last:
            return f"Stage {self.first}"
        return f"Stages {self.first}\u2013{self.last}"


def _resolved_decap_name(tech, rf, route) -> str:
    """Resolve the active decap cell name from facts, catalog defaults, or route."""
    if rf is not None and rf.decap_cell:
        return rf.decap_cell
    catalog = getattr(tech, "catalog", None)
    resolve = getattr(catalog, "resolve_decap", None)
    if callable(resolve):
        try:
            decap = resolve(route.decap_cell)
        except Exception:
            decap = None
        if decap is not None:
            return decap.name
    return "" if route.decap_cell in ("", "auto", "no_preference") else route.decap_cell


@dataclass(frozen=True)
class SceneItem:
    """One symbolic primitive in a laid-out schematic scene."""

    kind: str
    x: float
    y: float
    width: float = 0.0
    height: float = 0.0
    x2: float | None = None
    y2: float | None = None
    label: str = ""
    sublabel: str = ""
    role: str = ""
    stage: int | None = None
    meta: tuple[tuple[str, object], ...] = ()

    def meta_dict(self) -> dict[str, object]:
        return dict(self.meta)


@dataclass(frozen=True)
class SchematicScene:
    """Complete scene description returned by `build_schematic_scene` / `draw_schematic`."""

    width: float
    height: float
    selected_stage: int
    shown_stages: tuple[int, ...]
    omission: DiagramOmission | None
    lanes: tuple[str, ...]
    items: tuple[SceneItem, ...]
    stage_hitboxes: tuple[tuple[int, QRectF], ...]

    def by_kind(self, kind: str) -> tuple[SceneItem, ...]:
        return tuple(item for item in self.items if item.kind == kind)


def _um(value: float) -> str:
    return gui_format.format_route_length(value, sig=4)


def _fmt_ohm(value: float | None) -> str:
    if value is None:
        return ""
    return gui_format.format_si(value, "\u03a9")


def _fmt_cap(value: float | None) -> str:
    if value is None:
        return ""
    return gui_format.format_si(value, "F")


def _end_cell(tech, result):
    """The cell at the end structure, from the probe, falling back to the config."""
    probe, route = result.probe, result.route
    if probe.end_cell is not None:
        for cell in tech.catalog.cells.values():
            if cell.name == probe.end_cell:
                return cell
    if probe.end_kind == "restorer":
        return tech.catalog.get(route.vth, tech.cfg.restore_family, tech.cfg.restore_drive)
    if probe.end_kind == "end_load":
        return tech.catalog.boundary_cell(
            route.vth, tech.cfg.end_load_family, tech.cfg.end_load_drive)
    return None


def _predriver_cell(tech, route):
    """The resolved pre-driver cell for `route`, or None if unavailable."""
    resolver = getattr(tech.catalog, "resolve_predriver", None)
    if resolver is None:
        return None
    return resolver(
        getattr(route, "predriver", "") or getattr(tech.cfg, "predriver", ""),
        route.vth,
        tech.cfg.end_load_family,
        tech.cfg.end_load_drive,
    )


def _aria_label(result, cell, end_cell, n: int, span: float, route) -> str:
    probe = result.probe
    stage_word = "stage" if n == 1 else "stages"
    lead = (f"Input A drives {n} {cell.name} {stage_word}, each followed by "
            f"{span:.4g} micrometers of {route.layer}.")
    if probe.end_kind == "restorer" and end_cell is not None:
        return (f"{lead} A {end_cell.name} restorer replaces the normal end load. "
                f"Delay is measured to the restorer output, node B, at the dashed "
                f"boundary. The restorer drives {probe.end_fanout} {end_cell.name} "
                f"fanout loads beyond B.")
    if probe.end_kind == "end_load" and end_cell is not None:
        return (f"{lead} Delay is measured from A to node B at the dashed boundary, "
                f"before the {end_cell.name} end load. The end load is simulated and "
                f"affects the delay to B.")
    return (f"{lead} Delay is measured from A to node B at the dashed boundary, at the "
            f"open end of the wire.")


def _extract_rc(result) -> tuple[
    float | None,
    float | None,
    float | None,
    tuple[tuple[str, float], ...],
    float | None,
    float | None,
]:
    """Pull per-stage R, via R, Cg, Cg plane split, and per-side Cc from `result.facts`."""
    facts = getattr(result, "facts", None)
    if facts is None:
        return None, None, None, (), None, None
    r_stage = outputs._r_stage(result)
    via_r = outputs._via_r_stage(result)
    values = outputs._rc_values(result, effective=True, stage=True)
    if values is None:
        return r_stage, via_r, None, (), None, None
    cg_stage = values["ground"]
    cc_side_stage = values["couple"] / 2.0
    n = max(1, int(facts.n_stages))
    cc_side_route = cc_side_stage * n
    split_raw = outputs._rc_split(facts)
    cg_split: list[tuple[str, float]] = []
    if split_raw is not None:
        route = result.route
        if route.below_layer == "FOX":
            cg_split.append(("FOX below", values["below"] + values["sub"]))
        else:
            cg_split.append((f"{route.below_layer} below", values["below"]))
        if route.above_layer != "none" or values["above"] != 0:
            cg_split.append((f"{route.above_layer} above", values["above"]))
        if route.below_layer != "FOX":
            cg_split.append(("substrate", values["sub"]))
    return r_stage, via_r, cg_stage, tuple(cg_split), cc_side_stage, cc_side_route


def _extract_stage_metrics(probe, n: int) -> tuple[
    tuple[float | None, ...],
    tuple[float | None, ...],
    int,
    str | None,
]:
    """Per-stage worst delay and IR drop, plus the default stage to zoom."""
    delays: list[float | None] = []
    irs: list[float | None] = []
    if probe is not None:
        dr = getattr(probe, "stage_delay_rise_s", ())
        df = getattr(probe, "stage_delay_fall_s", ())
        for i in range(n):
            vals = [v for seq in (dr, df) if i < len(seq) and (v := seq[i]) is not None
                    and math.isfinite(v)]
            delays.append(max(vals) if vals else None)
        ir_r = getattr(probe, "stage_ir_out_rise_v", ())
        ir_f = getattr(probe, "stage_ir_out_fall_v", ())
        for i in range(n):
            vals = [v for seq in (ir_r, ir_f) if i < len(seq) and (v := seq[i]) is not None
                    and math.isfinite(v)]
            irs.append(max(vals) if vals else None)
    else:
        delays = [None] * n
        irs = [None] * n

    # Default zoom stage: worst delay, else worst IR drop, else stage 2 (or 1 for N=1).
    delay_pairs = [(v, i + 1) for i, v in enumerate(delays) if v is not None]
    if delay_pairs:
        _val, best_stage = max(delay_pairs, key=lambda pair: (pair[0], -pair[1]))
        return tuple(delays), tuple(irs), best_stage, "worst delay"
    ir_pairs = [(v, i + 1) for i, v in enumerate(irs) if v is not None]
    if ir_pairs:
        _val, best_stage = max(ir_pairs, key=lambda pair: (pair[0], -pair[1]))
        return tuple(delays), tuple(irs), best_stage, "worst IR drop"
    return tuple(delays), tuple(irs), min(2, n), None


@dataclass(frozen=True)
class RouteDiagramData:
    """Everything the schematic shows, derived from an accepted solve result."""

    parts: tuple
    n_stages: int
    end_kind: str
    route_length_um: float
    title: str
    subtitle: str
    facts: tuple[str, ...]
    notes: tuple[str, ...]
    aria_label: str
    # Rich symbolic simulation fields (all have defaults for callers constructing bare data).
    layer: str = ""
    stage_length_um: float = 0.0
    cell_name: str = ""
    cell_inverting: bool = False
    predriver_cell_name: str | None = None
    predriver_inverting: bool = False
    end_cell_name: str | None = None
    end_cell_inverting: bool = False
    end_fanout: int = 1
    sides: SideRoutes = field(default_factory=SideRoutes)
    shielded: bool = False
    r_stage_ohm: float | None = None
    via_r_stage_ohm: float | None = None
    via_up_ohm: float | None = None
    via_down_ohm: float | None = None
    via_down_end_ohm: float | None = None
    via_cuts: int | None = None
    pin_layer: str = ""
    end_pin_layer: str | None = None
    vdd_v: float | None = None
    supply_pin_ohms: float | None = None
    decap_cell: str = ""
    decap_count: int = 0
    decap_pin_ohms: float | None = None
    decap_neighbors: bool = False
    cg_stage_f: float | None = None
    cg_split: tuple[tuple[str, float], ...] = ()
    cc_side_stage_f: float | None = None
    cc_side_route_f: float | None = None
    stage_delays_s: tuple[float | None, ...] = ()
    stage_ir_v: tuple[float | None, ...] = ()
    default_stage: int = 1
    default_stage_reason: str | None = None

    def resolved_via_up_ohm(self) -> float | None:
        """Driver-output up-via resistance for a stage, or None when absent/zero."""
        if self.via_up_ohm is not None:
            return self.via_up_ohm if self.via_up_ohm > 0 else None
        if self.via_r_stage_ohm is not None and self.via_r_stage_ohm > 0:
            return self.via_r_stage_ohm / 2.0
        return None

    def resolved_via_down_ohm(self, stage: int, *, is_victim: bool = True) -> float | None:
        """Receiver-input down-via resistance for `stage`, or None when absent/zero."""
        if is_victim and stage == self.n_stages:
            if self.end_kind == "open":
                return None
            if self.via_down_end_ohm is not None:
                return self.via_down_end_ohm if self.via_down_end_ohm > 0 else None
        if self.via_down_ohm is not None:
            return self.via_down_ohm if self.via_down_ohm > 0 else None
        if self.via_r_stage_ohm is not None and self.via_r_stage_ohm > 0:
            return self.via_r_stage_ohm / 2.0
        return None

    def via_pillar_label(self, from_layer: str, to_layer: str) -> str:
        """Human-readable label describing the N-via pillar between two metal layers."""
        prefix = f"{self.via_cuts}-via pillar" if self.via_cuts is not None else "via pillar"
        if from_layer and to_layer:
            return f"{prefix} {from_layer}\u2192{to_layer}"
        return prefix

    def neighbor_aggressor(self) -> Aggressor:
        """Both sides share one aggressor; a shielded bus grounds both sides."""
        return Aggressor("shield") if self.shielded else self.sides.aggressor

    @property
    def left_has_outer(self) -> bool:
        return self.neighbor_aggressor().mode in ("same", "opposite")

    @property
    def right_has_outer(self) -> bool:
        return self.neighbor_aggressor().mode in ("same", "opposite")

    def cg_footnote_lines(self) -> tuple[str, ...]:
        """Plain-text Cg plane-split lines for the zoom footnote and tooltip."""
        if self.cg_split:
            lines = [f"Cg = {self.cg_split[0][0]} {_fmt_cap(self.cg_split[0][1])}"]
            for name, value in self.cg_split[1:]:
                lines.append(f"+ {name} {_fmt_cap(value)}")
            lines.append("(per stage, to ground)")
            return tuple(lines)
        if self.cg_stage_f is not None:
            return (f"Cg = {_fmt_cap(self.cg_stage_f)} / stage to ground",)
        return ()

    @classmethod
    def from_result(cls, tech, result) -> RouteDiagramData | None:
        """The model of `result`: its selected probe, its best attempt, or None."""
        probe = result.probe
        if probe is None or result.n_stages is None:
            if (result.status == "cannot_meet" and result.best_n is not None
                    and result.best_n >= 1):
                return cls._best_attempt(tech, result)
            return None
        route = result.route
        n = int(result.n_stages)
        cell = tech.catalog.get(route.vth, route.family, route.drive)
        width, spacing, cuts = wire_geometry(tech.stack, route)
        span = probe.stage_length_um

        parts: list = [DiagramNode("A", "Input"), DiagramSpan("terminal")]
        for stage in range(1, n + 1):
            parts.append(DiagramCell(cell.name, cell.inverting, f"Stage {stage}",
                                     "stage", stage))
            parts.append(DiagramSpan("route", route.layer, span))
        end_cell = _end_cell(tech, result)
        predriver_cell = _predriver_cell(tech, route)
        notes: list[str] = []
        if probe.end_kind == "restorer" and end_cell is not None:
            parts.append(DiagramCell(end_cell.name, end_cell.inverting, "Restorer",
                                     "restorer"))
            parts.append(DiagramSpan("terminal"))
            parts.append(DiagramNode("B", "Delay target"))
            parts.append(DiagramSpan("terminal"))
            parts.append(DiagramCell(end_cell.name, end_cell.inverting,
                                     f"Fanout \u00d7 {probe.end_fanout}", "fanout",
                                     fanout=probe.end_fanout))
            if route.end_load:
                notes.append("End load replaced by restorer")
        elif probe.end_kind == "end_load" and end_cell is not None:
            parts.append(DiagramNode("B", "Delay target"))
            parts.append(DiagramSpan("terminal"))
            parts.append(DiagramCell(end_cell.name, end_cell.inverting, "End load",
                                     "end_load"))
        else:
            parts.append(DiagramNode("B", "Delay target"))

        for i in range(len(parts) - 1, -1, -1):
            part = parts[i]
            if isinstance(part, DiagramSpan) and part.kind == "route":
                parts[i] = DiagramSpan("route", part.layer, part.length_um, labelled=True)
                break

        subtitle = gui_format.count_noun(n, "stage")
        word = _POLARITY_WORDS.get(result.polarity_fix)
        if word is not None:
            subtitle = f"{subtitle} \u00b7 {word}"
        below = ("FOX below" if route.below_layer == "FOX"
                 else f"{route.below_layer} ({route.below_density:g}) below")
        above = ("no layer above" if route.above_layer == "none"
                 else f"{route.above_layer} ({route.above_density:g}) above")
        facts_list = [
            f"{route.layer} \u00b7 {_um(span)} / span",
            f"{width:.2f} \u00b5m width \u00b7 {spacing:.2f} \u00b5m spacing",
            " \u00b7 ".join([below, above,
                             "1 via cut" if cuts == 1 else f"{cuts} via cuts"]),
        ]
        if predriver_cell is not None:
            facts_list.append(f"pre-driver {predriver_cell.name}")
        facts = tuple(facts_list)
        r_stage, via_r, cg_stage, cg_split, cc_side_stage, cc_side_route = _extract_rc(result)
        delays, irs, default_stage, default_reason = _extract_stage_metrics(probe, n)
        rf = getattr(result, "facts", None)
        vdd_val = (rf.vdd if rf is not None
                   else applied_vdd(tech.pvt.voltage, route.vdd_boost_pct))
        return cls(
            parts=tuple(parts), n_stages=n, end_kind=probe.end_kind,
            route_length_um=route.length_um,
            title=f"{gui_format.format_route_length(route.length_um)} route",
            subtitle=subtitle, facts=facts, notes=tuple(notes),
            aria_label=_aria_label(result, cell, end_cell, n, span, route),
            layer=route.layer, stage_length_um=span,
            cell_name=cell.name, cell_inverting=cell.inverting,
            predriver_cell_name=None if predriver_cell is None else predriver_cell.name,
            predriver_inverting=False if predriver_cell is None else predriver_cell.inverting,
            end_cell_name=None if end_cell is None else end_cell.name,
            end_cell_inverting=False if end_cell is None else end_cell.inverting,
            end_fanout=probe.end_fanout,
            sides=route.sides,
            shielded=route.shielded,
            r_stage_ohm=r_stage, via_r_stage_ohm=via_r,
            via_up_ohm=None if rf is None else rf.via_up_ohm,
            via_down_ohm=None if rf is None else rf.via_down_ohm,
            via_down_end_ohm=None if rf is None else rf.via_down_end_ohm,
            via_cuts=cuts,
            pin_layer=cell.pin_layer,
            end_pin_layer=None if end_cell is None else end_cell.pin_layer,
            vdd_v=vdd_val,
            supply_pin_ohms=route.supply_pin_ohms,
            decap_cell=_resolved_decap_name(tech, rf, route),
            decap_count=(rf.decap_count if (rf is not None and rf.decap_count > 0)
                         else route.decap_count),
            decap_pin_ohms=route.decap_pin_ohms,
            decap_neighbors=route.decap_neighbors,
            cg_stage_f=cg_stage, cg_split=cg_split,
            cc_side_stage_f=cc_side_stage, cc_side_route_f=cc_side_route,
            stage_delays_s=delays, stage_ir_v=irs,
            default_stage=default_stage, default_stage_reason=default_reason,
        )

    @classmethod
    def _best_attempt(cls, tech, result) -> RouteDiagramData:
        """The best stage count a cannot-meet solve reached, without a probe."""
        route = result.route
        n = int(result.best_n)
        cell = tech.catalog.get(route.vth, route.family, route.drive)
        width, spacing, cuts = wire_geometry(tech.stack, route)
        span = route.length_um / n
        parts: list = [DiagramNode("A", "Input"), DiagramSpan("terminal")]
        for stage in range(1, n + 1):
            parts.append(DiagramCell(cell.name, cell.inverting, f"Stage {stage}",
                                     "stage", stage))
            parts.append(DiagramSpan("route", route.layer, span))
        parts.append(DiagramNode("B", "Delay target"))
        for i in range(len(parts) - 1, -1, -1):
            part = parts[i]
            if isinstance(part, DiagramSpan) and part.kind == "route":
                parts[i] = DiagramSpan("route", part.layer, part.length_um, labelled=True)
                break
        below = ("FOX below" if route.below_layer == "FOX"
                 else f"{route.below_layer} ({route.below_density:g}) below")
        above = ("no layer above" if route.above_layer == "none"
                 else f"{route.above_layer} ({route.above_density:g}) above")
        predriver_cell = _predriver_cell(tech, route)
        facts_list = [
            f"{route.layer} \u00b7 {_um(span)} / span",
            f"{width:.2f} \u00b5m width \u00b7 {spacing:.2f} \u00b5m spacing",
            " \u00b7 ".join([below, above,
                             "1 via cut" if cuts == 1 else f"{cuts} via cuts"]),
        ]
        if predriver_cell is not None:
            facts_list.append(f"pre-driver {predriver_cell.name}")
        facts = tuple(facts_list)
        stage_word = "stage" if n == 1 else "stages"
        aria = (f"Best attempt: input A drives {n} {cell.name} {stage_word} over "
                f"{route.length_um:.4g} micrometers of {route.layer}.")
        r_stage, via_r, cg_stage, cg_split, cc_side_stage, cc_side_route = _extract_rc(result)
        rf = getattr(result, "facts", None)
        vdd_val = (rf.vdd if rf is not None
                   else applied_vdd(tech.pvt.voltage, route.vdd_boost_pct))
        return cls(
            parts=tuple(parts), n_stages=n, end_kind="best",
            route_length_um=route.length_um,
            title=f"{gui_format.format_route_length(route.length_um)} route",
            subtitle=gui_format.count_noun(n, "stage"), facts=facts, notes=(),
            aria_label=aria,
            layer=route.layer, stage_length_um=span,
            cell_name=cell.name, cell_inverting=cell.inverting,
            predriver_cell_name=None if predriver_cell is None else predriver_cell.name,
            predriver_inverting=False if predriver_cell is None else predriver_cell.inverting,
            sides=route.sides,
            shielded=route.shielded,
            r_stage_ohm=r_stage, via_r_stage_ohm=via_r,
            via_up_ohm=None if rf is None else rf.via_up_ohm,
            via_down_ohm=None if rf is None else rf.via_down_ohm,
            via_down_end_ohm=None if rf is None else rf.via_down_end_ohm,
            via_cuts=cuts,
            pin_layer=cell.pin_layer,
            vdd_v=vdd_val,
            supply_pin_ohms=route.supply_pin_ohms,
            decap_cell=_resolved_decap_name(tech, rf, route),
            decap_count=(rf.decap_count if (rf is not None and rf.decap_count > 0)
                         else route.decap_count),
            decap_pin_ohms=route.decap_pin_ohms,
            decap_neighbors=route.decap_neighbors,
            cg_stage_f=cg_stage, cg_split=cg_split,
            cc_side_stage_f=cc_side_stage, cc_side_route_f=cc_side_route,
            default_stage=min(2, n),
        )

    @property
    def cells(self) -> tuple:
        return tuple(p for p in self.parts if isinstance(p, DiagramCell))

    @property
    def spans(self) -> tuple:
        return tuple(p for p in self.parts if isinstance(p, DiagramSpan))

    @property
    def omissions(self) -> tuple:
        return tuple(p for p in self.parts if isinstance(p, DiagramOmission))

    def elided(self, budget: int) -> RouteDiagramData:
        """The model with at most `budget` stage symbols: the first stages, an explicit
        omitted range, and the last stage."""
        stages = [p for p in self.parts
                  if isinstance(p, DiagramCell) and p.role == "stage"]
        total = len(stages)
        if budget >= total or total < 3:
            return self
        head = max(1, min(budget - 1, total - 2))
        out: list = []
        omitted = False
        i = 0
        while i < len(self.parts):
            part = self.parts[i]
            if isinstance(part, DiagramCell) and part.role == "stage":
                if head < part.stage < total:
                    if not omitted:
                        out.append(DiagramOmission(head + 1, total - 1))
                        omitted = True
                    i += 2  # the stage and the span it drives
                    continue
                if part.stage == head and head + 1 <= total - 1:
                    out.append(part)
                    i += 2
                    continue
            out.append(part)
            i += 1
        if not omitted:
            return self
        return replace(self, parts=tuple(out))


# ---------------------------------------------------------------------------
# Pure-data schematic layout (Overview + Zoom)
# ---------------------------------------------------------------------------

def _neighbor_for(data: RouteDiagramData, side: str):
    return data.neighbor_aggressor()


def _neighbor_role(mode: str) -> str:
    if mode == "shield":
        return "shield"
    if mode == "static0":
        return "static0"
    return "neighbor"


def _shift_um(data: RouteDiagramData, side: str) -> float:
    aggr = _neighbor_for(data, side)
    if aggr.mode == "shield" or aggr.stagger <= 0.0:
        return 0.0
    return aggr.stagger * data.stage_length_um


def _neighbor_row_labels(data: RouteDiagramData, side: str, *,
                         include_cc_total: bool) -> tuple[str, str]:
    aggr = _neighbor_for(data, side)
    primary = f"{side} \u00b7 {aggr.mode}"
    sub_parts: list[str] = []
    shift = _shift_um(data, side)
    if shift > 0.0:
        sub_parts.append(f"shifted {_um(shift)}")
    if aggr.mode == "static0":
        sub_parts.append("held 0")
    elif aggr.mode == "shield":
        sub_parts.append("grounded")
    if include_cc_total and data.cc_side_route_f is not None:
        sub_parts.append(f"Cc {_fmt_cap(data.cc_side_route_f)}")
    return primary, " \u00b7 ".join(sub_parts)


def _edge_direction(role: str, mode: str) -> str | None:
    if role == "victim" or mode == "outer":
        return "rise"
    if mode == "same":
        return "rise"
    if mode == "opposite":
        return "fall"
    return None


def _overview_columns(data: RouteDiagramData, stages_w: float,
                      shown_override: RouteDiagramData | None) -> tuple[
    list[tuple[str, int | DiagramOmission]], tuple[int, ...], DiagramOmission | None
]:
    if shown_override is not None:
        shown = shown_override
    else:
        min_slot = 46.0
        budget = max(2, int(stages_w // min_slot))
        shown = data.elided(budget)
    cols: list[tuple[str, int | DiagramOmission]] = []
    shown_stages: list[int] = []
    omission: DiagramOmission | None = None
    for part in shown.parts:
        if isinstance(part, DiagramCell) and part.role == "stage" and part.stage is not None:
            cols.append(("stage", part.stage))
            shown_stages.append(part.stage)
        elif isinstance(part, DiagramOmission):
            cols.append(("omission", part))
            omission = part
    return cols, tuple(shown_stages), omission


def build_schematic_scene(
    data: RouteDiagramData,
    width: float,
    height: float,
    *,
    selected_stage: int | None = None,
    show_header: bool = False,
    interactive_hint: bool = False,
    shown_override: RouteDiagramData | None = None,
) -> SchematicScene:
    """Compute every item's geometry and label for the Overview + Zoom schematic."""
    n = max(1, data.n_stages)
    stage = data.default_stage if selected_stage is None else selected_stage
    stage = max(1, min(n, stage))

    items: list[SceneItem] = []
    hitboxes: list[tuple[int, QRectF]] = []

    pad_x = max(10.0, min(20.0, width * 0.015))
    pad_y = max(6.0, min(14.0, height * 0.018))
    top_y = pad_y

    if show_header:
        header_h = max(42.0, min(58.0, height * 0.085))
        header_title = f"{data.title} \u00b7 {data.subtitle} \u00b7 simulated as"
        header_sub = " \u00b7 ".join(data.facts)
        items.append(SceneItem(
            kind="header", x=pad_x, y=top_y, width=width - 2 * pad_x, height=header_h,
            label=header_title, sublabel=header_sub, role="header",
        ))
        top_y += header_h + 4.0

    body_h = max(180.0, height - top_y - pad_y)
    overview_h = max(92.0, body_h * 0.39)
    connector_gap = max(10.0, min(20.0, body_h * 0.04))
    zoom_y0 = top_y + overview_h + connector_gap
    zoom_h = max(125.0, height - pad_y - zoom_y0)

    # ---------------- Overview ----------------
    lanes: list[str] = []
    if data.left_has_outer:
        lanes.append("outer_left")
    lanes.extend(["left", "victim", "right"])
    if data.right_has_outer:
        lanes.append("outer_right")

    ov_header_h = 16.0
    col_label_y = top_y + 1.0
    ov_sub = "click a stage to zoom" if interactive_hint and n > 1 else ""
    if ov_sub:
        items.append(SceneItem(
            kind="annotation", x=pad_x, y=top_y, width=width - 2 * pad_x, height=ov_header_h,
            label="", sublabel=ov_sub, role="overview_heading",
        ))

    ov_lanes_top = top_y + ov_header_h + 4.0
    ov_lanes_bottom = top_y + overview_h - 4.0
    stack_top = ov_lanes_top - 3.0
    stack_bottom = ov_lanes_bottom + 2.0
    lane_count = len(lanes)
    lane_step = (ov_lanes_bottom - ov_lanes_top) / max(1, lane_count)
    lane_ys = {name: ov_lanes_top + (idx + 0.5) * lane_step
               for idx, name in enumerate(lanes)}

    compact_lanes = lane_step < 28.0
    has_shifted_neighbor = any(_shift_um(data, s) > 0.0 for s in ("left", "right"))
    if compact_lanes and has_shifted_neighbor:
        label_w = max(215.0, min(275.0, width * 0.28))
    else:
        label_w = max(150.0, min(235.0, width * (0.24 if compact_lanes else 0.21)))
    route_x0 = pad_x + label_w + 8.0
    route_x1 = width - pad_x - 8.0

    has_predriver = bool(data.predriver_cell_name)
    a_w = 62.0 if has_predriver else 24.0
    if data.end_kind == "restorer":
        end_w = 142.0
    elif data.end_kind == "end_load":
        end_w = 96.0
    else:
        end_w = 52.0
    stages_x0 = route_x0 + a_w
    stages_x1 = max(stages_x0 + 60.0, route_x1 - end_w)
    stages_w = stages_x1 - stages_x0

    cols, shown_stages, omission = _overview_columns(data, stages_w, shown_override)

    # Distribute stages_w across stage columns and any omission column.
    n_stage_cols = sum(1 for k, _ in cols if k == "stage")
    has_omission = omission is not None
    omission_w = min(stages_w * 0.28, max(66.0, stages_w / max(3, n_stage_cols + 1))) if has_omission else 0.0
    slot_w = (stages_w - omission_w) / max(1, n_stage_cols)

    col_bounds: list[tuple[str, int | DiagramOmission, float, float]] = []
    cx_cursor = stages_x0
    for col_kind, payload in cols:
        cw = omission_w if col_kind == "omission" else slot_w
        col_bounds.append((col_kind, payload, cx_cursor, cx_cursor + cw))
        cx_cursor += cw

    tri_w = max(8.0, min(14.0, slot_w * 0.26))
    tri_h = max(8.0, min(13.0, lane_step * 0.62))
    bubble_r = 2.4 if data.cell_inverting else 0.0
    tri_total = tri_w + (2 * bubble_r + 1.0 if data.cell_inverting else 0.0)
    pd_bubble_r = 2.4 if data.predriver_inverting else 0.0
    pd_tri_total = tri_w + (2 * pd_bubble_r + 1.0 if data.predriver_inverting else 0.0)
    pd_x = route_x0 + 8.0
    pd_out = pd_x + pd_tri_total

    def lane_stagger_px(lane_name: str) -> float:
        if lane_name in ("left", "right"):
            aggr = _neighbor_for(data, lane_name)
            if aggr.mode != "shield" and aggr.stagger > 0.0:
                return aggr.stagger * slot_w
        return 0.0

    def lane_color_role(lane_name: str) -> str:
        if lane_name == "victim":
            return "victim"
        if lane_name in ("outer_left", "outer_right"):
            return lane_name
        return _neighbor_role(_neighbor_for(data, lane_name).mode)

    # Track each lane's wire midpoint X per stage column so couplings slant cleanly.
    wire_mid_x: dict[tuple[str, int], float] = {}

    for lane_name in lanes:
        ly = lane_ys[lane_name]
        color_role = lane_color_role(lane_name)
        mode = (
            "victim" if lane_name == "victim"
            else "outer" if lane_name in ("outer_left", "outer_right")
            else _neighbor_for(data, lane_name).mode
        )

        # Row label + optional edge glyph
        if lane_name == "victim":
            primary, sub = "VICTIM", data.cell_name
        elif lane_name in ("outer_left", "outer_right"):
            primary, sub = "outer \u00b7 secondary", ""
        else:
            primary, sub = _neighbor_row_labels(data, lane_name, include_cc_total=True)

        items.append(SceneItem(
            kind="lane_label", x=pad_x, y=ly, width=label_w - 18.0, height=lane_step,
            label=primary, sublabel=sub, role=color_role,
            meta=(("lane", lane_name), ("mode", mode), ("compact", compact_lanes)),
        ))

        direction = _edge_direction(lane_name, mode)
        if direction is not None:
            items.append(SceneItem(
                kind="edge_glyph", x=pad_x + label_w - 14.0, y=ly,
                width=11.0, height=9.0, label=direction, role=color_role,
                meta=(("lane", lane_name), ("direction", direction)),
            ))

        if mode == "shield":
            items.append(SceneItem(
                kind="shield_wire", x=stages_x0, y=ly, x2=stages_x1, y2=ly,
                role=color_role, meta=(("lane", lane_name), ("mode", "shield")),
            ))
            for col_kind, payload, x0, x1 in col_bounds:
                if col_kind == "stage" and isinstance(payload, int):
                    # Align with the unshifted victim wire midpoint so coupling lines stay vertical.
                    wire_mid_x[(lane_name, payload)] = (x0 + tri_total + x1) / 2.0
                    items.append(SceneItem(
                        kind="ground_tap", x=x0 + 4.0, y=ly, role=color_role,
                        stage=payload, meta=(("lane", lane_name),),
                    ))
            items.append(SceneItem(
                kind="ground_tap", x=stages_x1 - 4.0, y=ly, role=color_role,
                meta=(("lane", lane_name),),
            ))
            continue

        dx = lane_stagger_px(lane_name)
        first_stage_drawn = False

        # Victim pre-driver + node A before Stage 1
        if lane_name == "victim":
            if has_predriver:
                items.append(SceneItem(
                    kind="wire", x=route_x0, y=ly, x2=pd_x, y2=ly, role="victim",
                    meta=(("lane", "victim"), ("segment", "pre_input")),
                ))
                pd_meta: tuple[tuple[str, object], ...] = (
                    ("cell_role", "predriver"),
                    ("lane", "victim"),
                    ("inverting", data.predriver_inverting),
                    ("cell_name", data.predriver_cell_name or ""),
                    ("label_y", col_label_y),
                )
                items.append(SceneItem(
                    kind="end_cell", x=pd_x, y=ly, width=tri_w, height=tri_h,
                    label="Pre", role="victim", meta=pd_meta,
                ))
                ax = pd_out + (stages_x0 - pd_out) * 0.48
                items.append(SceneItem(
                    kind="wire", x=pd_out, y=ly, x2=ax, y2=ly, role="victim",
                    meta=(("lane", "victim"), ("segment", "predriver_out")),
                ))
            else:
                ax = route_x0 + a_w * 0.42
            items.append(SceneItem(
                kind="node_a", x=ax, y=ly, label="A", sublabel="Input", role="victim",
                meta=(("label_y", col_label_y),
                      ("stack_top", stack_top), ("stack_bottom", stack_bottom)),
            ))
            items.append(SceneItem(
                kind="wire", x=ax, y=ly, x2=stages_x0, y2=ly, role="victim",
                meta=(("lane", "victim"), ("segment", "input")),
            ))
        elif (has_predriver
              and lane_name in ("left", "right", "outer_left", "outer_right")
              and data.sides.timing == "launched"
              and mode in ("same", "opposite", "outer")):
            items.append(SceneItem(
                kind="wire", x=route_x0, y=ly, x2=pd_x, y2=ly, role=color_role,
                meta=(("lane", lane_name), ("segment", "pre_input")),
            ))
            items.append(SceneItem(
                kind="end_cell", x=pd_x, y=ly, width=tri_w, height=tri_h,
                label="", role=color_role,
                meta=(("cell_role", "predriver"), ("lane", lane_name),
                      ("inverting", data.predriver_inverting),
                      ("cell_name", data.predriver_cell_name or "")),
            ))
            items.append(SceneItem(
                kind="wire", x=pd_out, y=ly, x2=stages_x0, y2=ly, role=color_role,
                meta=(("lane", lane_name), ("segment", "predriver_out")),
            ))

        for col_idx, (col_kind, payload, x0, x1) in enumerate(col_bounds):
            if col_kind == "omission" and isinstance(payload, DiagramOmission):
                om_meta: tuple[tuple[str, object], ...] = (
                    ("lane", lane_name), ("first", payload.first), ("last", payload.last))
                if lane_name == "victim":
                    om_meta = (*om_meta, ("label_y", col_label_y))
                items.append(SceneItem(
                    kind="omission", x=x0, y=ly, x2=x1, y2=ly,
                    label=payload.label if lane_name == "victim" else "",
                    role=color_role,
                    meta=om_meta,
                ))
                continue

            assert isinstance(payload, int)
            rx = min(x1 - tri_total - 2.0, x0 + dx)
            if not first_stage_drawn:
                first_stage_drawn = True
                if mode == "static0":
                    items.append(SceneItem(
                        kind="static0_tie", x=rx - 10.0, y=ly, x2=rx, y2=ly,
                        label="0", role=color_role, meta=(("lane", lane_name),),
                    ))
                elif dx > 0.0:
                    # Lead-in wire for shifted neighbor before stage 1 repeater
                    items.append(SceneItem(
                        kind="wire", x=x0, y=ly, x2=rx, y2=ly, role=color_role,
                        meta=(("lane", lane_name), ("segment", "lead_in")),
                    ))
            elif dx > 0.0 and col_idx > 0 and col_bounds[col_idx - 1][0] == "omission":
                items.append(SceneItem(
                    kind="wire", x=x0, y=ly, x2=rx, y2=ly, role=color_role,
                    meta=(("lane", lane_name), ("segment", "post_omission")),
                ))

            rep_meta: tuple[tuple[str, object], ...] = (
                ("lane", lane_name), ("inverting", data.cell_inverting),
                ("mode", mode), ("shift_px", dx),
            )
            if lane_name == "victim":
                rep_meta = (*rep_meta, ("label_y", col_label_y))
            items.append(SceneItem(
                kind="repeater", x=rx, y=ly, width=tri_w, height=tri_h,
                label=str(payload) if lane_name == "victim" else "",
                role=color_role, stage=payload,
                meta=rep_meta,
            ))
            if lane_name == "victim":
                hitboxes.append((payload, QRectF(x0, ov_lanes_top - 4.0,
                                                 x1 - x0, ov_lanes_bottom - ov_lanes_top + 8.0)))

            wire_start = rx + tri_total
            # End of this stage's wire reaches the next repeater (shifted by dx if next is a stage)
            if col_idx + 1 < len(col_bounds) and col_bounds[col_idx + 1][0] == "stage":
                next_x0 = col_bounds[col_idx + 1][2]
                next_x1 = col_bounds[col_idx + 1][3]
                wire_end = min(next_x1 - tri_total - 2.0, next_x0 + dx)
            else:
                wire_end = x1
            wire_end = max(wire_start + 2.0, wire_end)
            items.append(SceneItem(
                kind="wire", x=wire_start, y=ly, x2=wire_end, y2=ly,
                role=color_role, stage=payload,
                meta=(("lane", lane_name), ("mode", mode)),
            ))
            wire_mid_x[(lane_name, payload)] = (wire_start + wire_end) / 2.0

        # End structure on victim lane (A/B markers stay on top of the stack!)
        if lane_name == "victim":
            ex = stages_x1
            if data.end_kind == "restorer":
                r_x = ex + 8.0
                items.append(SceneItem(
                    kind="wire", x=ex, y=ly, x2=r_x, y2=ly, role="victim",
                ))
                items.append(SceneItem(
                    kind="end_cell", x=r_x, y=ly, width=tri_w, height=tri_h,
                    label="Restorer", role="victim",
                    meta=(("cell_role", "restorer"), ("inverting", data.end_cell_inverting),
                          ("cell_name", data.end_cell_name or ""), ("label_y", col_label_y)),
                ))
                r_out = r_x + tri_w + (2 * 2.4 + 1.0 if data.end_cell_inverting else 0.0)
                bx = r_out + 34.0
                items.append(SceneItem(
                    kind="wire", x=r_out, y=ly, x2=bx, y2=ly, role="victim",
                ))
                items.append(SceneItem(
                    kind="node_b", x=bx, y=ly, label="B",
                    role="victim",
                    meta=(("label_y", col_label_y),
                          ("stack_top", stack_top), ("stack_bottom", stack_bottom)),
                ))
                fx = bx + 38.0
                items.append(SceneItem(
                    kind="wire", x=bx, y=ly, x2=fx, y2=ly, role="victim",
                ))
                items.append(SceneItem(
                    kind="end_cell", x=fx, y=ly, width=tri_w, height=tri_h,
                    label=f"\u00d7{data.end_fanout}", role="victim",
                    meta=(("cell_role", "fanout"), ("inverting", data.end_cell_inverting),
                          ("fanout", data.end_fanout), ("label_y", col_label_y)),
                ))
            elif data.end_kind == "end_load":
                bx = ex + 18.0
                items.append(SceneItem(
                    kind="wire", x=ex, y=ly, x2=bx, y2=ly, role="victim",
                ))
                items.append(SceneItem(
                    kind="node_b", x=bx, y=ly, label="B",
                    role="victim",
                    meta=(("label_y", col_label_y),
                          ("stack_top", stack_top), ("stack_bottom", stack_bottom)),
                ))
                lx_end = bx + 34.0
                items.append(SceneItem(
                    kind="wire", x=bx, y=ly, x2=lx_end, y2=ly, role="victim",
                ))
                items.append(SceneItem(
                    kind="end_cell", x=lx_end, y=ly, width=tri_w, height=tri_h,
                    label="End load", role="victim",
                    meta=(("cell_role", "end_load"), ("inverting", data.end_cell_inverting),
                          ("cell_name", data.end_cell_name or ""), ("label_y", col_label_y)),
                ))
            else:
                bx = ex + 20.0
                items.append(SceneItem(
                    kind="wire", x=ex, y=ly, x2=bx, y2=ly, role="victim",
                ))
                items.append(SceneItem(
                    kind="node_b", x=bx, y=ly, label="B",
                    role="victim",
                    meta=(("label_y", col_label_y),
                          ("stack_top", stack_top), ("stack_bottom", stack_bottom)),
                ))
        elif (lane_name in ("left", "right", "outer_left", "outer_right")
              and mode in ("same", "opposite", "static0", "outer")
              and data.end_kind in ("end_load", "restorer")
              and data.end_cell_name):
            n_el_x = stages_x1 + 52.0 if data.end_kind == "end_load" else stages_x1 + 8.0
            items.append(SceneItem(
                kind="wire", x=stages_x1, y=ly, x2=n_el_x, y2=ly, role=color_role,
                meta=(("lane", lane_name), ("segment", "end_load")),
            ))
            items.append(SceneItem(
                kind="end_cell", x=n_el_x, y=ly, width=tri_w, height=tri_h,
                label="", role=color_role,
                meta=(("cell_role", "end_load"), ("lane", lane_name),
                      ("inverting", data.end_cell_inverting),
                      ("cell_name", data.end_cell_name)),
            ))

    # Overview dotted coupling links between adjacent lanes (no solder dots!).
    gap_v = max(2.5, lane_step * 0.14)
    for lane_a, lane_b in itertools.pairwise(lanes):
        touches_victim = "victim" in (lane_a, lane_b)
        c_role = "coupling" if touches_victim else "outer_coupling"
        ya, yb = lane_ys[lane_a], lane_ys[lane_b]
        for col_kind, payload, _x0, _x1 in col_bounds:
            if col_kind != "stage" or not isinstance(payload, int):
                continue
            xa = wire_mid_x.get((lane_a, payload))
            xb = wire_mid_x.get((lane_b, payload))
            if xa is None or xb is None:
                continue
            items.append(SceneItem(
                kind="coupling_link",
                x=xa, y=ya + gap_v, x2=xb, y2=yb - gap_v,
                role=c_role, stage=payload,
                meta=(("between", (lane_a, lane_b)), ("slanted", abs(xa - xb) > 0.5)),
            ))

    # Zoom highlight bracket around the selected stage (or the omission containing it).
    bracket_bounds: tuple[float, float] | None = None
    for col_kind, payload, x0, x1 in col_bounds:
        if col_kind == "stage" and payload == stage:
            bracket_bounds = (x0, x1)
            break
        if (col_kind == "omission" and isinstance(payload, DiagramOmission)
                and payload.first <= stage <= payload.last):
            bracket_bounds = (x0, x1)
            break
    if bracket_bounds is None and col_bounds:
        bracket_bounds = (col_bounds[0][2], col_bounds[0][3])

    zoom_x0 = pad_x
    zoom_w = width - 2 * pad_x
    zoom_gap = max(10.0, min(22.0, zoom_w * 0.018))
    avail = max(40.0, zoom_w - zoom_gap)
    if avail < 450.0:
        dz_w = avail * 0.44
        stage_zoom_w = avail - dz_w
    else:
        dz_w = max(210.0, min(345.0, zoom_w * 0.285))
        stage_zoom_w = max(0.0, zoom_x0 + zoom_w - (zoom_x0 + dz_w + zoom_gap))
    dz_x0 = zoom_x0
    stage_zoom_x0 = dz_x0 + dz_w + zoom_gap
    if bracket_bounds is not None:
        bx0 = bracket_bounds[0] - 2.0
        bw = (bracket_bounds[1] - bracket_bounds[0]) + 4.0
        by0 = ov_lanes_top - 4.0
        bh = (ov_lanes_bottom - ov_lanes_top) + 8.0
        items.append(SceneItem(
            kind="zoom_bracket", x=bx0, y=by0, width=bw, height=bh,
            role="victim", stage=stage,
        ))
        items.append(SceneItem(
            kind="zoom_connector", x=bx0, y=by0 + bh, x2=stage_zoom_x0 + 10.0, y2=zoom_y0,
            role="victim", stage=stage,
        ))
        items.append(SceneItem(
            kind="zoom_connector", x=bx0 + bw, y=by0 + bh,
            x2=stage_zoom_x0 + stage_zoom_w - 10.0, y2=zoom_y0,
            role="victim", stage=stage,
        ))

    # ---------------- Driver Supply Zoom (Left) + Stage Zoom (Right) ----------------
    items.append(SceneItem(
        kind="driver_zoom_box", x=dz_x0, y=zoom_y0, width=dz_w, height=zoom_h,
        role="zoom", stage=stage,
    ))
    dz_pad_x = max(10.0, min(14.0, dz_w * 0.05))
    z_header_y = zoom_y0 + 7.0
    items.append(SceneItem(
        kind="annotation", x=dz_x0 + dz_pad_x, y=z_header_y,
        width=dz_w - 2 * dz_pad_x, height=18.0,
        label=f"DRIVER SUPPLY \u00b7 stage {stage}", role="driver_zoom_heading", stage=stage,
    ))
    r_sup = (
        data.supply_pin_ohms
        if (data.supply_pin_ohms is not None and data.supply_pin_ohms >= 0)
        else 0.0
    )
    r_decap = (
        data.decap_pin_ohms
        if (data.decap_pin_ohms is not None and data.decap_pin_ohms >= 0)
        else 0.0
    )
    vdd_text = (f"VDD {data.vdd_v:.4g} V" if data.vdd_v is not None else "VDD")
    r_sup_text = _fmt_ohm(r_sup)
    decap_ohms_lbl = (
        f"{_fmt_ohm(r_decap)}/ea"
        if (data.decap_count > 1 and r_decap > 0)
        else _fmt_ohm(r_decap)
    )
    items.append(SceneItem(
        kind="driver_zoom_circuit",
        x=dz_x0, y=zoom_y0, width=dz_w, height=zoom_h,
        label=vdd_text, sublabel=r_sup_text, role="victim", stage=stage,
        meta=(("vdd_v", data.vdd_v), ("supply_pin_ohms", r_sup),
              ("heading", f"DRIVER SUPPLY \u00b7 stage {stage}"),
              ("cell_name", data.cell_name), ("inverting", data.cell_inverting),
              ("decap_cell", data.decap_cell), ("decap_count", data.decap_count),
              ("decap_pin_ohms", r_decap), ("decap_ohms_label", decap_ohms_lbl),
              ("decap_neighbors", data.decap_neighbors),
              ("decap_scope_label",
               "Victim and neighbors" if data.decap_neighbors else "Victim route only"),
              ("zoom", True)),
    ))

    items.append(SceneItem(
        kind="zoom_box", x=stage_zoom_x0, y=zoom_y0, width=stage_zoom_w, height=zoom_h,
        role="zoom", stage=stage,
    ))

    # Zoom heading (top-left) and Cg split footnote (top-right).
    zoom_title = f"STAGE {stage} OF {n} \u00b7 {_um(data.stage_length_um)} of {data.layer}"
    stage_delay = data.stage_delays_s[stage - 1] if stage - 1 < len(data.stage_delays_s) else None
    stage_ir = data.stage_ir_v[stage - 1] if stage - 1 < len(data.stage_ir_v) else None
    extras: list[str] = []
    if stage_delay is not None:
        tag = "worst delay " if (stage == data.default_stage
                                 and data.default_stage_reason == "worst delay") else "delay "
        extras.append(f"{tag}{gui_format.format_time(stage_delay)}")
    if stage_ir is not None and stage == data.default_stage and data.default_stage_reason == "worst IR drop":
        extras.append(f"worst IR {gui_format.format_si(stage_ir, 'V')}")
    if extras:
        zoom_title += " \u00b7 " + " \u00b7 ".join(extras)

    z_pad_x = max(10.0, min(16.0, stage_zoom_w * 0.018))
    heading_x = stage_zoom_x0 + z_pad_x
    footnote_lines = data.cg_footnote_lines()
    compact_zoom = zoom_h < 320.0 or stage_zoom_w < 740.0
    if footnote_lines:
        if compact_zoom and len(footnote_lines) > 2:
            # Collapse plane split onto two compact lines so it clears the top row.
            fn_text = " ".join(footnote_lines[:-1]) + "\n" + footnote_lines[-1]
            fn_lines = 2
            fn_w = min(380.0, stage_zoom_w * 0.48)
        else:
            fn_text = "\n".join(footnote_lines)
            fn_lines = len(footnote_lines)
            fn_w = min(300.0, stage_zoom_w * 0.36)
        fn_x = stage_zoom_x0 + stage_zoom_w - z_pad_x - fn_w
        heading_w = max(80.0, fn_x - heading_x - 8.0)
    else:
        heading_w = max(80.0, stage_zoom_w - 2 * z_pad_x)
    items.append(SceneItem(
        kind="annotation", x=heading_x, y=z_header_y,
        width=heading_w, height=18.0,
        label=zoom_title, role="zoom_heading", stage=stage,
    ))
    if footnote_lines:
        items.append(SceneItem(
            kind="footnote",
            x=fn_x,
            y=z_header_y,
            width=fn_w,
            height=max(24.0, 18.0 * fn_lines),
            label=fn_text,
            role="muted",
        ))

    # Zoom row geometry (Left neighbor, VICTIM, Right neighbor).
    z_top = zoom_y0 + max(36.0, min(48.0, zoom_h * 0.19))
    z_bot = zoom_y0 + zoom_h - max(20.0, min(32.0, zoom_h * 0.13))
    z_span_y = max(78.0, z_bot - z_top)
    z_y_left = z_top + z_span_y * 0.13
    z_y_vic = z_top + z_span_y * 0.50
    z_y_right = z_top + z_span_y * 0.87
    z_row_gap = z_y_vic - z_y_left

    z_label_w = max(106.0, min(148.0, stage_zoom_w * 0.175))
    z_tri_w = max(14.0, min(22.0, stage_zoom_w * 0.025))
    z_tri_h = max(14.0, min(22.0, z_row_gap * 0.36))
    z_bubble_r = 3.0 if data.cell_inverting else 0.0
    z_tri_total = z_tri_w + (2 * z_bubble_r + 1.0 if data.cell_inverting else 0.0)

    z_rep_x = stage_zoom_x0 + z_pad_x + z_label_w + 8.0
    z_right_margin = max(84.0, min(116.0, stage_zoom_w * 0.13))
    z_end_x = max(z_rep_x + z_tri_total + 110.0,
                  stage_zoom_x0 + stage_zoom_w - z_pad_x - z_right_margin)
    z_wire_span = z_end_x - (z_rep_x + z_tri_total)

    via_up_ohm = data.resolved_via_up_ohm()
    has_any_via = (
        via_up_ohm is not None
        or data.resolved_via_down_ohm(stage, is_victim=True) is not None
        or data.resolved_via_down_ohm(stage, is_victim=False) is not None
    )
    via_span_frac = 0.21 if has_any_via else 0.15
    z_xa = z_rep_x + z_tri_total + z_wire_span * via_span_frac
    z_xb = z_end_x - z_wire_span * via_span_frac
    z_cap_drop = max(14.0, min(26.0, z_row_gap * 0.34))
    z_stage_pitch = z_end_x - z_rep_x
    z_box_right = stage_zoom_x0 + stage_zoom_w - z_pad_x - z_tri_total - 6.0
    z_max_shift = max(0.0, z_box_right - z_rep_x - z_tri_total - 90.0)

    def zoom_shift_px(side: str) -> float:
        aggr = _neighbor_for(data, side)
        if aggr.mode == "shield" or aggr.stagger <= 0.0:
            return 0.0
        # Draw the true stage-fraction offset (stagger in [0, 0.5]), clamped
        # only if needed to leave room for the neighbor's pi model.
        return min(z_max_shift, aggr.stagger * z_stage_pitch)

    r_text = (f"R {_fmt_ohm(data.r_stage_ohm)}" if data.r_stage_ohm is not None else "R")
    cg_half_text = (f"Cg/2\n{_fmt_cap(data.cg_stage_f / 2.0)}"
                    if data.cg_stage_f is not None else "Cg/2")
    cc_text = (f"Cc {_fmt_cap(data.cc_side_stage_f)}"
               if data.cc_side_stage_f is not None else "Cc")

    zoom_anchors: dict[str, float] = {}
    zoom_far_caps: dict[str, float] = {}  # x of each lane's right-hand ground cap

    # Anchor Cc slightly right of center (0.62) while the compact resistor body
    # sits slightly left of center (0.38), so R sits directly over its zigzag
    # and the dotted Cc coupling never crosses the resistor or its label.
    res_frac = 0.38
    cc_frac = 0.62

    # Bracket around the victim driver in Stage Zoom -> Driver Supply Zoom on left.
    db_x = z_rep_x - 5.0
    db_y = z_y_vic - z_tri_h * 0.5 - 5.0
    db_w = z_tri_total + 10.0
    db_h = z_tri_h + 10.0
    items.append(SceneItem(
        kind="driver_zoom_bracket", x=db_x, y=db_y, width=db_w, height=db_h,
        role="victim", stage=stage,
    ))
    items.append(SceneItem(
        kind="driver_zoom_connector",
        x=db_x, y=db_y, x2=dz_x0 + dz_w, y2=zoom_y0 + 12.0,
        role="victim", stage=stage,
    ))
    items.append(SceneItem(
        kind="driver_zoom_connector",
        x=db_x, y=db_y + db_h, x2=dz_x0 + dz_w, y2=zoom_y0 + zoom_h - 12.0,
        role="victim", stage=stage,
    ))

    for row_key, ry in (("left", z_y_left), ("victim", z_y_vic), ("right", z_y_right)):
        is_vic = row_key == "victim"
        mode = "victim" if is_vic else _neighbor_for(data, row_key).mode
        c_role = "victim" if is_vic else _neighbor_role(mode)

        if is_vic:
            primary, sub = "VICTIM", data.cell_name
        else:
            primary, sub = _neighbor_row_labels(data, row_key, include_cc_total=False)

        items.append(SceneItem(
            kind="zoom_label", x=stage_zoom_x0 + z_pad_x, y=ry, width=z_label_w - 16.0,
            height=z_row_gap * 0.65, label=primary, sublabel=sub, role=c_role,
            meta=(("lane", row_key), ("mode", mode)),
        ))

        direction = _edge_direction(row_key, mode)
        if direction is not None:
            items.append(SceneItem(
                kind="edge_glyph", x=stage_zoom_x0 + z_pad_x + z_label_w - 14.0, y=ry,
                width=12.0, height=11.0, label=direction, role=c_role,
                meta=(("lane", row_key), ("direction", direction), ("zoom", True)),
            ))

        if mode == "shield":
            items.append(SceneItem(
                kind="shield_wire", x=z_rep_x, y=ry, x2=z_end_x + z_tri_total, y2=ry,
                label="grounded shield", role=c_role, stage=stage,
                meta=(("lane", row_key), ("zoom", True)),
            ))
            items.append(SceneItem(
                kind="ground_tap", x=z_xa, y=ry, role=c_role, stage=stage,
                meta=(("lane", row_key), ("zoom", True)),
            ))
            items.append(SceneItem(
                kind="ground_tap", x=z_xb, y=ry, role=c_role, stage=stage,
                meta=(("lane", row_key), ("zoom", True)),
            ))
            zoom_anchors[row_key] = z_xa + (z_xb - z_xa) * cc_frac
            continue

        z_dx = 0.0 if is_vic else zoom_shift_px(row_key)
        rep_x = z_rep_x + z_dx
        rep_out = rep_x + z_tri_total
        end_x = z_end_x if is_vic else min(z_box_right, z_end_x + z_dx)
        via_down_ohm = data.resolved_via_down_ohm(stage, is_victim=is_vic)
        row_wire_span = max(30.0, end_x - rep_out)
        xa = rep_out + row_wire_span * via_span_frac
        xb = end_x - row_wire_span * via_span_frac
        anchor_x = xa + (xb - xa) * cc_frac
        if not is_vic and z_dx > 0.0 and z_xb - 10.0 > xa + 6.0:
            anchor_x = min(anchor_x, z_xb - 10.0)
        zoom_anchors[row_key] = anchor_x
        zoom_far_caps[row_key] = xb

        if mode == "static0" and stage == 1:
            items.append(SceneItem(
                kind="static0_tie", x=rep_x - 14.0, y=ry, x2=rep_x, y2=ry,
                label="0", role=c_role, stage=stage,
                meta=(("lane", row_key), ("zoom", True)),
            ))
        elif z_dx > 0.0:
            # Lead-in wire across the staggered offset from the victim's stage start.
            items.append(SceneItem(
                kind="wire", x=z_rep_x, y=ry, x2=rep_x, y2=ry,
                role=c_role, stage=stage,
                meta=(("lane", row_key), ("zoom", True), ("segment", "stagger_lead_in")),
            ))

        # Left repeater of this stage
        items.append(SceneItem(
            kind="repeater", x=rep_x, y=ry, width=z_tri_w, height=z_tri_h,
            role=c_role, stage=stage,
            meta=(("lane", row_key), ("inverting", data.cell_inverting),
                  ("mode", mode), ("zoom", True), ("shift_px", z_dx)),
        ))
        # Driver-output via pillar resistor (or plain wire when no up-via)
        if via_up_ohm is not None:
            items.append(SceneItem(
                kind="via_resistor", x=rep_out, y=ry, x2=xa, y2=ry,
                label=f"Rvia {_fmt_ohm(via_up_ohm)}" if is_vic else "",
                sublabel=(data.via_pillar_label(data.pin_layer, data.layer)
                          if is_vic else ""),
                role=c_role, stage=stage,
                meta=(("lane", row_key), ("side", "up"), ("cuts", data.via_cuts),
                      ("from_layer", data.pin_layer), ("to_layer", data.layer),
                      ("ohm", via_up_ohm), ("zoom", True)),
            ))
        else:
            items.append(SceneItem(
                kind="wire", x=rep_out, y=ry, x2=xa, y2=ry,
                role=c_role, stage=stage, meta=(("lane", row_key), ("zoom", True)),
            ))
        # Wire resistor (pi middle) from xa to xb, compact zigzag at res_frac
        items.append(SceneItem(
            kind="resistor", x=xa, y=ry, x2=xb, y2=ry,
            label=r_text if is_vic else "", role=c_role, stage=stage,
            meta=(("lane", row_key), ("zoom", True), ("body_frac", res_frac)),
        ))
        # Pi ground capacitors Cg/2 at xa and xb (place xb's label inward to the left
        # so it never collides with the next-stage repeater at narrow widths).
        for side_idx, cap_x in enumerate((xa, xb)):
            items.append(SceneItem(
                kind="ground_cap", x=cap_x, y=ry, x2=cap_x, y2=ry + z_cap_drop,
                label=cg_half_text if is_vic else "", role=c_role, stage=stage,
                meta=(("lane", row_key), ("zoom", True),
                      ("label_left", side_idx == 1)),
            ))
        # Receiver-input via pillar resistor (or plain wire on open end / zero via R)
        if via_down_ohm is not None:
            rx_pin = (
                (data.end_pin_layer or data.pin_layer)
                if (is_vic and stage == n and data.end_kind in ("end_load", "restorer"))
                else data.pin_layer
            )
            items.append(SceneItem(
                kind="via_resistor", x=xb, y=ry, x2=end_x, y2=ry,
                label=f"Rvia {_fmt_ohm(via_down_ohm)}" if is_vic else "",
                sublabel=(data.via_pillar_label(data.layer, rx_pin)
                          if is_vic else ""),
                role=c_role, stage=stage,
                meta=(("lane", row_key), ("side", "down"), ("cuts", data.via_cuts),
                      ("from_layer", data.layer), ("to_layer", rx_pin),
                      ("ohm", via_down_ohm), ("zoom", True)),
            ))
        else:
            items.append(SceneItem(
                kind="wire", x=xb, y=ry, x2=end_x, y2=ry,
                role=c_role, stage=stage, meta=(("lane", row_key), ("zoom", True)),
            ))

        if is_vic and stage == n:
            if data.end_kind == "restorer":
                items.append(SceneItem(
                    kind="end_cell", x=end_x, y=ry, width=z_tri_w, height=z_tri_h,
                    label="Restorer", role="victim",
                    meta=(("cell_role", "restorer"), ("inverting", data.end_cell_inverting),
                          ("zoom", True), ("label_above", True)),
                ))
                r_out = end_x + z_tri_w + (2 * z_bubble_r + 1.0 if data.end_cell_inverting else 0.0)
                b_x = r_out + 24.0
                items.append(SceneItem(
                    kind="wire", x=r_out, y=ry, x2=b_x, y2=ry, role="victim",
                    meta=(("zoom", True),),
                ))
                items.append(SceneItem(
                    kind="node_b", x=b_x, y=ry, label="B", sublabel=f"Fanout \u00d7{data.end_fanout}",
                    role="victim", meta=(("zoom", True),),
                ))
            elif data.end_kind == "end_load":
                b_x = end_x + 8.0
                items.append(SceneItem(
                    kind="node_b", x=b_x, y=ry, label="B",
                    role="victim", meta=(("zoom", True),),
                ))
                el_x = b_x + 36.0
                items.append(SceneItem(
                    kind="wire", x=b_x, y=ry, x2=el_x, y2=ry, role="victim",
                    meta=(("zoom", True),),
                ))
                items.append(SceneItem(
                    kind="end_cell", x=el_x, y=ry, width=z_tri_w, height=z_tri_h,
                    label="End load", role="victim",
                    meta=(("cell_role", "end_load"), ("inverting", data.end_cell_inverting),
                          ("zoom", True), ("label_above", True)),
                ))
            else:
                items.append(SceneItem(
                    kind="node_b", x=end_x + 8.0, y=ry, label="B",
                    role="victim", meta=(("zoom", True),),
                ))
        else:
            items.append(SceneItem(
                kind="repeater", x=end_x, y=ry, width=z_tri_w, height=z_tri_h,
                label=(f"stage {stage + 1} \u2192" if is_vic and stage < n else ""),
                role=c_role, stage=stage + 1 if stage < n else None,
                meta=(("lane", row_key), ("inverting", data.cell_inverting),
                      ("mode", mode), ("zoom", True), ("next_stage", True)),
            ))

    # Zoom inter-row coupling capacitors Cc (NO solder dots; slanted dotted leads when staggered!).
    for top_row, bot_row, y_top, y_bot in (
        ("left", "victim", z_y_left, z_y_vic),
        ("victim", "right", z_y_vic, z_y_right),
    ):
        x_top = zoom_anchors[top_row]
        x_bot = zoom_anchors[bot_row]
        slanted = abs(x_top - x_bot) > 0.5
        cx_cc = (x_top + x_bot) / 2.0
        # Above the victim wire, the right side is clear until Rvia (z_xb).
        # Below the victim wire, the right-hand Cg/2 label sits left of z_xb,
        # while the area left of Cc (under R) is open.
        if top_row == "left":
            cc_label_left = slanted and cx_cc > z_xb - 62.0
        else:
            cc_label_left = (data.cg_stage_f is not None and cx_cc > z_xb - 145.0) or (
                slanted and cx_cc > z_xb - 62.0)
        items.append(SceneItem(
            kind="coupling_cap",
            x=x_top, y=y_top + 6.0, x2=x_bot, y2=y_bot - 6.0,
            label=cc_text, role="coupling", stage=stage,
            meta=(("between", (top_row, bot_row)),
                  ("slanted", slanted), ("label_left", cc_label_left), ("zoom", True)),
        ))

    # Secondary (outer) coupling stubs in zoom when that neighbor has an outer aggressor.
    stub_h = max(14.0, min(20.0, z_row_gap * 0.24))
    stub_meta: tuple[tuple[str, object], ...] = (("short_label", "Cc \u00b7 secondary"),)
    right_stub_meta = stub_meta
    if data.right_has_outer and "right" in zoom_far_caps:
        # The stub under the right lane sits among that lane's ground caps.
        room = zoom_far_caps["right"] - zoom_anchors["right"] - 16.0
        stub_meta = (*stub_meta, ("label_room", room))
        right_stub_meta = (*stub_meta, ("label_left", room < 78.0))
    if data.left_has_outer:
        lx = zoom_anchors["left"]
        items.append(SceneItem(
            kind="coupling_cap",
            x=lx, y=max(z_header_y + 18.0, z_y_left - stub_h), x2=lx, y2=z_y_left - 5.0,
            label=f"{cc_text} \u00b7 secondary", role="outer_coupling", stage=stage,
            meta=(("between", ("outer_left", "left")), ("outer_stub", True), ("zoom", True),
                  *stub_meta),
        ))
    if data.right_has_outer:
        rx = zoom_anchors["right"]
        items.append(SceneItem(
            kind="coupling_cap",
            x=rx, y=z_y_right + 5.0,
            x2=rx, y2=min(zoom_y0 + zoom_h - 6.0, z_y_right + stub_h),
            label=f"{cc_text} \u00b7 secondary", role="outer_coupling", stage=stage,
            meta=(("between", ("right", "outer_right")), ("outer_stub", True), ("zoom", True),
                  *right_stub_meta),
        ))

    return SchematicScene(
        width=width, height=height, selected_stage=stage,
        shown_stages=shown_stages, omission=omission,
        lanes=tuple(lanes), items=tuple(items),
        stage_hitboxes=tuple(hitboxes),
    )


# ---------------------------------------------------------------------------
# Vector QPainter renderer (shared by widget and PNG/SVG export)
# ---------------------------------------------------------------------------

def _make_font(base: QFont | None, scale: float, *, bold: bool = False,
               mono: bool = False) -> QFont:
    font = QFont() if base is None else QFont(base)
    if mono:
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFamilies(list(MONO_FONTS))
    else:
        font.setStyleHint(QFont.StyleHint.SansSerif)
        font.setFamilies(list(UI_FONTS))
    pt = font.pointSizeF()
    if pt <= 0:
        pt = 9.0
    font.setPointSizeF(max(6.5, pt * scale))
    font.setBold(bold)
    font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
    return font


def _fitting(metrics: QFontMetrics, texts: tuple[str, ...], width: float) -> str:
    """The first of `texts` that fits `width`, else the last one elided."""
    for text in texts:
        if metrics.horizontalAdvance(text) <= width:
            return text
    return metrics.elidedText(texts[-1], Qt.TextElideMode.ElideMiddle, int(width))


def _draw_text_over_lines(painter: QPainter, behind: QColor | None, rect: QRectF,
                          flags: Qt.AlignmentFlag, text: str) -> None:
    """`drawText`, first clearing what the text covers when `behind` is given."""
    if behind is not None:
        covered = painter.boundingRect(rect, flags, text)
        painter.fillRect(covered.intersected(rect).adjusted(-3, 0, 3, 0), behind)
    painter.drawText(rect, flags, text)


def _draw_vdd_symbol(painter: QPainter, x: float, y: float,
                     color: QColor, scale: float = 1.0) -> None:
    """Draw a clean horizontal VDD supply rail bar at (x, y)."""
    half = 5.5 * scale
    pen = QPen(color, 1.7 * scale)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.drawLine(QPointF(x - half, y), QPointF(x + half, y))


def _draw_resistor_vertical(painter: QPainter, x: float, y0: float, y1: float,
                            color: QColor, lw: float, *, n_wiggles: int = 2) -> tuple[float, float]:
    """Draw a compact vertical resistor with `n_wiggles` zigzags between y0 and y1."""
    top_y, bot_y = (y0, y1) if y0 <= y1 else (y1, y0)
    actual_span = max(0.0, bot_y - top_y)
    if actual_span < 2.0:
        pen = QPen(color, lw)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(x, top_y), QPointF(x, bot_y))
        return top_y, bot_y
    body_h = min(actual_span * 0.80, max(min(5.5, actual_span * 0.80), min(14.0, actual_span * 0.60)))
    amp = max(1.4, min(3.2, body_h / 4.0))
    cy = (top_y + bot_y) / 2.0
    by0 = cy - body_h / 2.0
    by1 = cy + body_h / 2.0

    # Each wiggle = one left+right peak pair (2 peaks per wiggle -> 4 half-steps for 2 wiggles).
    n_peaks = max(2, n_wiggles * 2)
    step = body_h / n_peaks
    path = QPainterPath(QPointF(x, top_y))
    path.lineTo(x, by0)
    for i in range(n_peaks):
        py = by0 + (i + 0.5) * step
        px = x + (-amp if i % 2 == 0 else amp)
        path.lineTo(px, py)
    path.lineTo(x, by1)
    path.lineTo(x, bot_y)

    pen = QPen(color, lw)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(path)
    return by0, by1


def _draw_ground_symbol(painter: QPainter, x: float, y: float,
                        color: QColor, scale: float = 1.0) -> None:
    pen = QPen(color, 1.3 * scale)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    for i, half_w in enumerate((5.5, 3.6, 1.7)):
        yy = y + i * 2.4 * scale
        painter.drawLine(QPointF(x - half_w * scale, yy), QPointF(x + half_w * scale, yy))


def _draw_triangle(painter: QPainter, x: float, y: float, w: float, h: float,
                   color: QColor, bg: QColor, *, inverting: bool, lw: float) -> None:
    pen = QPen(color, lw)
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    painter.setPen(pen)
    painter.setBrush(bg)
    path = QPainterPath()
    path.moveTo(x, y - h / 2.0)
    path.lineTo(x, y + h / 2.0)
    path.lineTo(x + w, y)
    path.closeSubpath()
    painter.drawPath(path)
    if inverting:
        r = max(2.2, min(3.2, h * 0.16))
        painter.drawEllipse(QPointF(x + w + r + 0.5, y), r, r)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def _draw_resistor(painter: QPainter, x0: float, x1: float, y: float,
                   color: QColor, lw: float, *, body_frac: float = 0.5,
                   max_body: float = 52.0, min_body: float = 24.0,
                   n_peaks: int = 6) -> tuple[float, float]:
    """Draw a compact textbook IEEE ~60° zigzag resistor with straight wire leads."""
    span = max(min_body, x1 - x0)
    body_w = max(min_body, min(max_body, span * 0.42))
    amp = max(3.8, min(6.8, body_w / 7.2))
    cx = x0 + span * body_frac
    pad = min(6.0, max(2.0, (span - body_w) / 2.0))
    bx0 = max(x0 + pad, min(x1 - body_w - pad, cx - body_w / 2.0))
    bx1 = bx0 + body_w

    step = body_w / n_peaks
    path = QPainterPath(QPointF(x0, y))
    path.lineTo(bx0, y)
    for i in range(n_peaks):
        px = bx0 + (i + 0.5) * step
        py = y + (-amp if i % 2 == 0 else amp)
        path.lineTo(px, py)
    path.lineTo(bx1, y)
    path.lineTo(x1, y)

    pen = QPen(color, lw)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(path)
    return bx0, bx1


def _draw_cap_vertical(painter: QPainter, x: float, y0: float, y1: float,
                       color: QColor, lw: float, plate_half: float = 6.5,
                       gap: float = 3.2) -> None:
    mid = (y0 + y1) / 2.0
    pen = QPen(color, lw)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.drawLine(QPointF(x, y0), QPointF(x, mid - gap / 2.0))
    painter.drawLine(QPointF(x, mid + gap / 2.0), QPointF(x, y1))
    plate_pen = QPen(color, lw + 0.4)
    plate_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(plate_pen)
    painter.drawLine(QPointF(x - plate_half, mid - gap / 2.0),
                     QPointF(x + plate_half, mid - gap / 2.0))
    painter.drawLine(QPointF(x - plate_half, mid + gap / 2.0),
                     QPointF(x + plate_half, mid + gap / 2.0))


def _draw_edge_glyph(painter: QPainter, x: float, y: float, w: float, h: float,
                     direction: str, color: QColor) -> None:
    """Small rising or falling step waveform glyph."""
    pen = QPen(color, 1.4)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    left = x
    right = x + w
    mid_l = x + w * 0.35
    mid_r = x + w * 0.65
    top = y - h * 0.42
    bot = y + h * 0.42
    path = QPainterPath()
    if direction == "rise":
        path.moveTo(left, bot)
        path.lineTo(mid_l, bot)
        path.lineTo(mid_r, top)
        path.lineTo(right, top)
    else:
        path.moveTo(left, top)
        path.lineTo(mid_l, top)
        path.lineTo(mid_r, bot)
        path.lineTo(right, bot)
    painter.drawPath(path)


def _draw_driver_zoom_circuit(
    painter: QPainter,
    item: SceneItem,
    meta: dict,
    colors: SchematicColors,
    *,
    f_small: QFont,
    f_annot: QFont,
    f_tiny: QFont,
    f_zoom_head: QFont,
) -> None:
    """Draw the detailed driver supply circuit: VDD, always-present series R,
    instance-side VDD/VSS buses, driver triangle, and connected decap cell."""
    col = colors.driver
    r_sup = float(meta.get("supply_pin_ohms") or 0.0)
    inverting = bool(meta.get("inverting"))
    cell_name = str(meta.get("cell_name") or "")
    decap_cell = str(meta.get("decap_cell") or "")
    decap_count = int(meta.get("decap_count") or 0)
    decap_neighbors = bool(meta.get("decap_neighbors"))

    pad_x = max(10.0, min(14.0, item.width * 0.05))
    in_left = item.x + pad_x
    in_right = item.x + item.width - pad_x

    scope_lbl = str(
        meta.get("decap_scope_label")
        or ("Victim and neighbors" if decap_neighbors else "Victim route only")
    )
    heading_lbl = str(meta.get("heading") or f"DRIVER SUPPLY \u00b7 stage {item.stage or 1}")
    head_w = QFontMetrics(f_zoom_head).horizontalAdvance(heading_lbl)
    fm_annot = QFontMetrics(f_annot)
    scope_w = fm_annot.horizontalAdvance(scope_lbl) + 4.0
    fits_same_line = (head_w + 10.0 + scope_w) <= (in_right - in_left)
    scope_y = item.y + 7.0 if fits_same_line else item.y + 24.0

    in_top = item.y + (28.0 if fits_same_line else 44.0)
    in_bot = item.y + item.height - 10.0

    fm_small = QFontMetrics(f_small)
    fm_tiny = QFontMetrics(f_tiny)
    vdd_h = fm_small.height() + 2.0
    vdd_y = in_top + vdd_h + 2.0
    gnd_y = max(vdd_y + 24.0, in_bot - 12.0)
    avail_v = max(24.0, gnd_y - vdd_y)

    res_h = min(42.0, max(10.0, avail_v * 0.21))
    vp_y = vdd_y + res_h
    vg_y = gnd_y - res_h
    mid_y = (vp_y + vg_y) / 2.0
    inst_h = min(36.0, max(14.0, (vg_y - vp_y) * 0.42))

    rail_x = item.x + item.width * 0.37
    drv_w = max(16.0, min(26.0, item.width * 0.09))
    drv_tap_x = max(in_left + 16.0, rail_x - max(24.0, item.width * 0.16))
    drv_x = drv_tap_x - drv_w * 0.36
    drv_edge_dy = (inst_h * 0.5) * (1.0 - 0.36)
    bubble_r = 2.6 if inverting else 0.0
    drv_out_x = drv_x + drv_w + (2.0 * bubble_r + 1.0 if inverting else 0.0)

    decap_w = max(20.0, min(32.0, item.width * 0.11))
    decap_x = min(in_right - 90.0, rail_x + max(28.0, item.width * 0.16))

    lw = 1.6
    # 1. Top and bottom series resistors (always drawn, even when 0 ohm).
    t_by0, t_by1 = _draw_resistor_vertical(
        painter, rail_x, vdd_y, vp_y, col, lw, n_wiggles=2)
    b_by0, b_by1 = _draw_resistor_vertical(
        painter, rail_x, vg_y, gnd_y, col, lw, n_wiggles=2)
    _draw_vdd_symbol(painter, rail_x, vdd_y, col, scale=1.0)
    _draw_ground_symbol(painter, rail_x, gnd_y, col, scale=0.75)

    # Always label VDD value above the VDD bar and VSS beside ground.
    if item.label:
        painter.setFont(f_small)
        painter.setPen(colors.ink)
        vdd_w = fm_small.horizontalAdvance(item.label) + 10.0
        painter.drawText(
            QRectF(rail_x - vdd_w / 2.0, vdd_y - vdd_h - 1.0, vdd_w, vdd_h),
            Qt.AlignmentFlag.AlignCenter,
            item.label,
        )
    painter.setFont(f_tiny)
    painter.setPen(colors.muted)
    painter.drawText(
        QRectF(rail_x - 36.0, gnd_y - 4.0, 28.0, fm_tiny.height() + 2.0),
        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
        "VSS",
    )

    if item.sublabel:
        painter.setFont(f_small)
        painter.setPen(colors.ink)
        r_w = fm_small.horizontalAdvance(item.sublabel) + 8.0
        r_h = fm_small.height() + 2.0
        painter.drawText(
            QRectF(rail_x + 7.0, (t_by0 + t_by1) / 2.0 - r_h / 2.0, r_w, r_h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            item.sublabel,
        )
        painter.drawText(
            QRectF(rail_x + 7.0, (b_by0 + b_by1) / 2.0 - r_h / 2.0, r_w, r_h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            item.sublabel,
        )

    # 2. Instance-side VDD (vp) and VSS (vg) buses connecting driver and decap.
    bus_pen = QPen(col, lw)
    bus_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(bus_pen)
    painter.drawLine(QPointF(drv_tap_x, vp_y), QPointF(decap_x, vp_y))
    painter.drawLine(QPointF(drv_tap_x, vg_y), QPointF(decap_x, vg_y))
    painter.setBrush(col)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(QPointF(rail_x, vp_y), 2.5, 2.5)
    painter.drawEllipse(QPointF(rail_x, vg_y), 2.5, 2.5)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    # 3. Driver instance on the left branch (between vp_y and vg_y).
    painter.setPen(bus_pen)
    painter.drawLine(QPointF(drv_tap_x, vp_y), QPointF(drv_tap_x, mid_y - drv_edge_dy))
    painter.drawLine(QPointF(drv_tap_x, mid_y + drv_edge_dy), QPointF(drv_tap_x, vg_y))
    stub = max(8.0, min(14.0, drv_x - in_left))
    painter.drawLine(QPointF(drv_x - stub, mid_y), QPointF(drv_x, mid_y))
    painter.drawLine(QPointF(drv_out_x, mid_y), QPointF(drv_out_x + stub, mid_y))
    _draw_triangle(painter, drv_x, mid_y, drv_w, inst_h, col, colors.panel,
                   inverting=inverting, lw=lw)
    if cell_name:
        painter.setFont(f_tiny)
        painter.setPen(colors.muted)
        lbl_max_w = max(36.0, rail_x - in_left - 4.0)
        lbl = fm_tiny.elidedText(cell_name, Qt.TextElideMode.ElideLeft, int(lbl_max_w))
        painter.drawText(
            QRectF(in_left, vp_y - fm_tiny.height() - 3.0, lbl_max_w, fm_tiny.height() + 2.0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            lbl,
        )

    # 4. Connected decap cell on the right branch (top/bottom series R + rectangle + cap).
    decap_col = col if decap_count > 0 else colors.muted
    rect_top = mid_y - inst_h / 2.0
    rect_bot = mid_y + inst_h / 2.0
    opacity = painter.opacity()
    if decap_count == 0:
        painter.setOpacity(opacity * 0.5)  # not fitted
    decap_pen = QPen(decap_col, lw)
    decap_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(decap_pen)
    dt_by0, dt_by1 = _draw_resistor_vertical(
        painter, decap_x, vp_y, rect_top, decap_col, lw, n_wiggles=2)
    db_by0, db_by1 = _draw_resistor_vertical(
        painter, decap_x, rect_bot, vg_y, decap_col, lw, n_wiggles=2)
    painter.setBrush(colors.panel)
    if decap_count == 0:
        painter.setPen(QPen(decap_col, lw, Qt.PenStyle.DashLine))
    painter.drawRect(QRectF(decap_x - decap_w / 2.0, rect_top, decap_w, inst_h))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    _draw_cap_vertical(
        painter, decap_x, rect_top, rect_bot, decap_col, max(1.2, lw * 0.85),
        plate_half=decap_w * 0.28, gap=max(3.0, inst_h * 0.16),
    )
    painter.setOpacity(opacity)
    decap_ohms_label = str(meta.get("decap_ohms_label") or "")
    if decap_ohms_label:
        painter.setFont(f_tiny)
        painter.setPen(colors.ink if decap_count > 0 else colors.muted)
        dr_w = fm_tiny.horizontalAdvance(decap_ohms_label) + 8.0
        dr_h = fm_tiny.height() + 2.0
        painter.drawText(
            QRectF(decap_x + 7.0, (dt_by0 + dt_by1) / 2.0 - dr_h / 2.0, dr_w, dr_h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            decap_ohms_label,
        )
        painter.drawText(
            QRectF(decap_x + 7.0, (db_by0 + db_by1) / 2.0 - dr_h / 2.0, dr_w, dr_h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            decap_ohms_label,
        )

    text_x = decap_x + decap_w / 2.0 + 6.0
    text_w = max(24.0, in_right - text_x)
    n_font = QFont(f_annot)
    n_font.setBold(True)
    fm_n = QFontMetrics(n_font)
    n_h = fm_n.height() + 2.0
    tiny_h = fm_tiny.height() + 2.0
    total_h = n_h + tiny_h
    y0 = mid_y - total_h / 2.0
    cell_lbl = decap_cell or "decap"
    painter.setFont(n_font)
    painter.setPen(colors.ink if decap_count > 0 else colors.muted)
    painter.drawText(
        QRectF(text_x, y0, text_w, n_h),
        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
        f"N={decap_count}",
    )
    painter.setFont(f_tiny)
    painter.setPen(colors.muted)
    elided_decap = fm_tiny.elidedText(cell_lbl, Qt.TextElideMode.ElideMiddle, int(text_w))
    painter.drawText(
        QRectF(text_x, y0 + n_h, text_w, tiny_h),
        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
        elided_decap,
    )

    # 5. Decap scope label in top-right of the Driver Supply zoom box.
    painter.setFont(f_annot)
    painter.setPen(colors.ink if decap_count > 0 else colors.muted)
    painter.drawText(
        QRectF(in_left, scope_y, in_right - in_left, 18.0),
        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
        scope_lbl,
    )


def draw_schematic(
    painter: QPainter,
    data: RouteDiagramData,
    rect: QRectF,
    colors: SchematicColors,
    *,
    selected_stage: int | None = None,
    font: QFont | None = None,
    show_header: bool = False,
    fill_background: bool = False,
    interactive_hint: bool = False,
    shown_override: RouteDiagramData | None = None,
) -> SchematicScene:
    """Render `data` into `rect` via `painter` and return the `SchematicScene`."""
    install_fonts()
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.translate(rect.topLeft())

    if fill_background:
        painter.fillRect(QRectF(0.0, 0.0, rect.width(), rect.height()), colors.bg)

    min_h = MIN_DRAW_HEIGHT_5LANE if (data.left_has_outer or data.right_has_outer) else MIN_DRAW_HEIGHT_3LANE
    fit_s = 1.0
    virt_w = rect.width()
    virt_h = rect.height()
    if rect.width() > 0.0 and rect.height() > 0.0 and (
        rect.width() < MIN_DRAW_WIDTH or rect.height() < min_h
    ):
        fit_s = min(rect.width() / MIN_DRAW_WIDTH, rect.height() / min_h)
        virt_w = rect.width() / fit_s
        virt_h = rect.height() / fit_s
        painter.scale(fit_s, fit_s)

    scene = build_schematic_scene(
        data, virt_w, virt_h,
        selected_stage=selected_stage,
        show_header=show_header,
        interactive_hint=interactive_hint,
        shown_override=shown_override,
    )

    # Scale typography smoothly between compact widget (~300px tall) and slide (~760px tall).
    scale = max(0.86, min(1.22, virt_h / 360.0))
    f_header = _make_font(font, 1.32 * scale, bold=True)
    f_sub = _make_font(font, 0.88 * scale)
    f_label = _make_font(font, 0.86 * scale)
    f_label_bold = _make_font(font, 0.88 * scale, bold=True)
    f_small = _make_font(font, 0.78 * scale)
    f_annot = _make_font(font, 0.84 * scale)
    f_zoom_head = _make_font(font, 0.94 * scale, bold=True)
    f_tiny = _make_font(font, 0.72 * scale)

    bg_fill = colors.bg if fill_background else colors.panel

    # Draw in layered order: containers -> wires/couplings -> components -> text annotations.
    # 1. Containers & brackets
    for item in scene.items:
        if item.kind in ("zoom_box", "driver_zoom_box"):
            pen = QPen(colors.panel_border, 1.1)
            painter.setPen(pen)
            painter.setBrush(colors.panel)
            painter.drawRoundedRect(QRectF(item.x, item.y, item.width, item.height), 6.0, 6.0)
            painter.setBrush(Qt.BrushStyle.NoBrush)
        elif item.kind in ("zoom_bracket", "driver_zoom_bracket"):
            pen = QPen(colors.highlight, 1.1, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(item.x, item.y, item.width, item.height), 3.0, 3.0)
        elif item.kind in ("zoom_connector", "driver_zoom_connector") and item.x2 is not None and item.y2 is not None:
            pen = QPen(colors.highlight, 0.9, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x2, item.y2))

    # 2. Couplings (underneath wires/components)
    for item in scene.items:
        if item.kind == "coupling_link" and item.x2 is not None and item.y2 is not None:
            col = colors.for_role(item.role)
            pen = QPen(col, 1.25, Qt.PenStyle.DotLine)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x2, item.y2))
        elif item.kind == "coupling_cap" and item.x2 is not None and item.y2 is not None:
            meta = item.meta_dict()
            col = colors.for_role(item.role)
            is_stub = bool(meta.get("outer_stub"))
            cx = (item.x + item.x2) / 2.0
            cy = (item.y + item.y2) / 2.0
            gap = 3.0 if not is_stub else 2.2
            plate_half = 7.0 if not is_stub else 4.5
            top_plate_y = cy - gap / 2.0
            bot_plate_y = cy + gap / 2.0
            # Dotted lines from each wire (no solder dots!) to the capacitor plates.
            dot_pen = QPen(col, 1.35 if not is_stub else 1.1, Qt.PenStyle.DotLine)
            dot_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(dot_pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(cx, top_plate_y))
            painter.drawLine(QPointF(cx, bot_plate_y), QPointF(item.x2, item.y2))
            # Solid parallel capacitor plates.
            plate_pen = QPen(col, 1.8 if not is_stub else 1.3)
            plate_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(plate_pen)
            painter.drawLine(QPointF(cx - plate_half, top_plate_y),
                             QPointF(cx + plate_half, top_plate_y))
            painter.drawLine(QPointF(cx - plate_half, bot_plate_y),
                             QPointF(cx + plate_half, bot_plate_y))
            if item.label:
                painter.setPen(col)
                painter.setFont(f_annot if not is_stub else f_tiny)
                text = item.label
                if ("label_room" in meta
                        and QFontMetrics(f_tiny).horizontalAdvance(text)
                        > cast(float, meta["label_room"])):
                    text = str(meta["short_label"])
                if meta.get("label_left"):
                    painter.drawText(
                        QRectF(cx - plate_half - 145.0, cy - 9.0, 140.0, 18.0),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                        text,
                    )
                else:
                    painter.drawText(
                        QRectF(cx + plate_half + 5.0, cy - 9.0, 140.0, 18.0),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                        text,
                    )

    # 3. Wires, resistors, ground caps, shield wires, omissions, static0 ties
    for item in scene.items:
        col = colors.for_role(item.role)
        meta = item.meta_dict()
        in_zoom = bool(meta.get("zoom"))
        lw = (2.0 if item.role == "victim" else 1.45) if in_zoom else (1.9 if item.role == "victim" else 1.25)

        if item.kind == "wire" and item.x2 is not None and item.y2 is not None:
            pen = QPen(col, lw)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x2, item.y2))

        elif item.kind == "shield_wire" and item.x2 is not None and item.y2 is not None:
            pen = QPen(col, lw)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x2, item.y2))
            if item.label:
                painter.setFont(f_small)
                painter.setPen(colors.muted)
                painter.drawText(
                    QRectF(item.x, item.y - 17.0, item.x2 - item.x, 15.0),
                    Qt.AlignmentFlag.AlignCenter,
                    item.label,
                )

        elif item.kind == "ground_tap":
            drop = 11.0 if in_zoom else 6.0
            pen = QPen(col, 1.2)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x, item.y + drop))
            _draw_ground_symbol(painter, item.x, item.y + drop, col, scale=0.85 if in_zoom else 0.55)

        elif item.kind == "static0_tie" and item.x2 is not None and item.y2 is not None:
            pen = QPen(col, 1.2)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x2, item.y2))
            drop = 7.0 if in_zoom else 5.0
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x, item.y + drop))
            _draw_ground_symbol(painter, item.x, item.y + drop, col, scale=0.65 if in_zoom else 0.45)
            painter.setFont(f_tiny)
            painter.setPen(col)
            painter.drawText(
                QRectF(item.x - 10.0, item.y - 12.0, 20.0, 11.0),
                Qt.AlignmentFlag.AlignCenter, "0",
            )

        elif item.kind == "omission" and item.x2 is not None and item.y2 is not None:
            pen = QPen(col, 1.3, Qt.PenStyle.DotLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(item.x, item.y), QPointF(item.x2, item.y2))
            if item.label:
                painter.setFont(f_tiny)
                painter.setPen(colors.muted)
                painter.drawText(
                    QRectF(item.x - 4.0, cast(float, meta.get("label_y", item.y + 5.0)),
                           (item.x2 - item.x) + 8.0, 14.0),
                    Qt.AlignmentFlag.AlignCenter,
                    item.label,
                )

        elif item.kind == "via_resistor" and item.x2 is not None and item.y2 is not None:
            bx0, bx1 = _draw_resistor(
                painter, item.x, item.x2, item.y, col, lw * 0.92,
                body_frac=0.5, max_body=34.0, min_body=16.0, n_peaks=4,
            )
            if item.label or item.sublabel:
                bcx = (bx0 + bx1) / 2.0
                fm_sub = QFontMetrics(f_tiny)
                fm_lbl = QFontMetrics(f_small)
                sub_line_h = fm_sub.height() + 1.0
                lbl_h = fm_lbl.height() + 2.0 if item.label else 0.0
                avail_w = max(24.0, abs(item.x2 - item.x) - 14.0)
                sub_lines: list[str] = []
                if item.sublabel:
                    from_l = meta.get("from_layer")
                    to_l = meta.get("to_layer")
                    if from_l and to_l:
                        cuts = meta.get("cuts")
                        prefix = f"{cuts}-via pillar" if cuts is not None else "via pillar"
                        short_prefix = f"{cuts}-via" if cuts is not None else "via"
                        sub_lines = [
                            _fitting(fm_sub, (prefix, short_prefix), avail_w),
                            f"{from_l}\u2192{to_l}",
                        ]
                    else:
                        sub_lines = [item.sublabel]
                sub_w = max((fm_sub.horizontalAdvance(ln) + 4.0 for ln in sub_lines), default=0.0)
                lbl_w = fm_lbl.horizontalAdvance(item.label) + 6.0 if item.label else 0.0
                tw = min(abs(item.x2 - item.x) - 6.0, max(bx1 - bx0, sub_w, lbl_w))
                tw = max(tw, 24.0)
                tx = bcx - tw / 2.0
                tx = max(item.x + 3.0, min(item.x2 - tw - 3.0, tx))
                if item.label:
                    painter.setFont(f_small)
                    painter.setPen(colors.ink)
                    painter.drawText(
                        QRectF(tx, item.y - 6.0 - lbl_h, tw, lbl_h),
                        Qt.AlignmentFlag.AlignCenter,
                        item.label,
                    )
                if sub_lines:
                    painter.setFont(f_tiny)
                    painter.setPen(colors.muted)
                    for idx, line in enumerate(sub_lines):
                        painter.drawText(
                            QRectF(tx, item.y + 7.0 + idx * sub_line_h, tw, sub_line_h),
                            Qt.AlignmentFlag.AlignCenter,
                            line,
                        )

        elif item.kind == "resistor" and item.x2 is not None and item.y2 is not None:
            body_frac = float(meta.get("body_frac", 0.5))
            bx0, bx1 = _draw_resistor(painter, item.x, item.x2, item.y, col, lw,
                                      body_frac=body_frac)
            # Solder dots at the pi endpoints (not on coupling caps!).
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(col)
            painter.drawEllipse(QPointF(item.x, item.y), 2.8, 2.8)
            painter.drawEllipse(QPointF(item.x2, item.y2), 2.8, 2.8)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if item.label:
                painter.setFont(f_annot)
                painter.setPen(colors.ink)
                # Center directly above the compact resistor body.
                fm = QFontMetrics(f_annot)
                lh = fm.height() + 4.0
                tw = max(bx1 - bx0, fm.horizontalAdvance(item.label) + 12.0)
                bcx = (bx0 + bx1) / 2.0
                painter.drawText(
                    QRectF(bcx - tw / 2.0, item.y - lh - 7.0, tw, lh),
                    Qt.AlignmentFlag.AlignCenter,
                    item.label,
                )

        elif item.kind == "driver_zoom_circuit":
            _draw_driver_zoom_circuit(
                painter, item, meta, colors,
                f_small=f_small, f_annot=f_annot, f_tiny=f_tiny,
                f_zoom_head=f_zoom_head,
            )

        elif item.kind == "ground_cap" and item.x2 is not None and item.y2 is not None:
            _draw_cap_vertical(painter, item.x, item.y, item.y2, col, 1.25, plate_half=5.2, gap=2.6)
            _draw_ground_symbol(painter, item.x, item.y2, col, scale=0.75)
            if item.label:
                painter.setFont(f_small)
                painter.setPen(colors.ink)
                lines = item.label.splitlines()
                if len(lines) > 1:
                    fm_s = QFontMetrics(f_small)
                    lh = fm_s.height() - 1.0
                    align_h = (Qt.AlignmentFlag.AlignRight if meta.get("label_left")
                               else Qt.AlignmentFlag.AlignLeft)
                    tx = item.x - 103.0 if meta.get("label_left") else item.x + 8.0
                    for idx, line in enumerate(lines):
                        painter.drawText(
                            QRectF(tx, item.y + 2.0 + idx * lh, 96.0, lh + 2.0),
                            Qt.AlignmentFlag.AlignTop | align_h,
                            line,
                        )
                elif meta.get("label_left"):
                    painter.drawText(
                        QRectF(item.x - 104.0, (item.y + item.y2) / 2.0 - 7.0, 96.0, 15.0),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                        item.label,
                    )
                else:
                    painter.drawText(
                        QRectF(item.x + 8.0, (item.y + item.y2) / 2.0 - 7.0, 96.0, 15.0),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                        item.label,
                    )

    # 4. Repeaters, end cells, A/B nodes, edge glyphs, labels, headers
    for item in scene.items:
        col = colors.for_role(item.role)
        meta = item.meta_dict()
        in_zoom = bool(meta.get("zoom"))
        fill = colors.panel if in_zoom else bg_fill
        lw = 1.6 if in_zoom else (1.5 if item.role == "victim" else 1.2)

        if item.kind == "repeater":
            inv = bool(meta.get("inverting"))
            cell_col = colors.driver if item.role == "victim" else col
            _draw_triangle(painter, item.x, item.y, item.width, item.height,
                           cell_col, fill, inverting=inv, lw=lw)
            if item.label:
                painter.setFont(f_tiny if not in_zoom else f_small)
                painter.setPen(colors.muted)
                if in_zoom and meta.get("next_stage"):
                    bubble_pad = (2.0 * max(2.2, min(3.2, item.height * 0.16)) + 2.0) if inv else 0.0
                    painter.drawText(
                        QRectF(item.x + item.width + bubble_pad + 6.0, item.y - 10.0, 96.0, 20.0),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                        item.label,
                    )
                else:
                    label_y = float(meta.get("label_y", item.y + item.height / 2.0 + 1.0))
                    painter.drawText(
                        QRectF(item.x - 4.0, label_y,
                               item.width + 8.0, 14.0),
                        Qt.AlignmentFlag.AlignCenter,
                        item.label,
                    )

        elif item.kind == "end_cell":
            cell_col = colors.driver if item.role == "victim" else col
            _draw_triangle(painter, item.x, item.y, item.width, item.height,
                           cell_col, fill, inverting=bool(meta.get("inverting")), lw=lw)
            if item.label:
                f_end = f_tiny if not in_zoom else f_small
                painter.setFont(f_end)
                painter.setPen(colors.muted)
                lh = QFontMetrics(f_end).height() + 2.0
                if meta.get("label_y") is not None:
                    ly_txt = float(meta["label_y"])
                elif meta.get("label_above"):
                    clearance = float(meta.get("label_clearance") or 0.0)
                    above_top = max(item.height / 2.0, clearance)
                    ly_txt = item.y - above_top - lh - 2.0
                else:
                    ly_txt = item.y + item.height / 2.0 + 2.0
                painter.drawText(
                    QRectF(item.x - 22.0, ly_txt, item.width + 44.0, lh),
                    Qt.AlignmentFlag.AlignCenter,
                    item.label,
                )

        elif item.kind == "node_a":
            dash = QPen(col, 1.0, Qt.PenStyle.DashLine)
            painter.setPen(dash)
            y_top_dash = cast(float, meta.get("stack_top", item.y - 10.0))
            y_bot_dash = cast(float, meta.get("stack_bottom", item.y + 10.0))
            painter.drawLine(QPointF(item.x, y_top_dash),
                             QPointF(item.x, y_bot_dash))
            painter.setPen(col)
            painter.setFont(f_label_bold)
            label_y = cast(float, meta.get("label_y", y_top_dash - 14.0))
            painter.drawText(QRectF(item.x - 10.0, label_y, 20.0, 14.0),
                             Qt.AlignmentFlag.AlignCenter, item.label)

        elif item.kind == "node_b":
            dash = QPen(col, 1.0, Qt.PenStyle.DashLine)
            painter.setPen(dash)
            h_dash = 11.0 if in_zoom else 10.0
            y_top_dash = cast(float, meta.get("stack_top", item.y - h_dash))
            y_bot_dash = cast(float, meta.get("stack_bottom", item.y + h_dash))
            painter.drawLine(QPointF(item.x, y_top_dash),
                             QPointF(item.x, y_bot_dash))
            painter.setPen(col)
            painter.setFont(f_label_bold)
            label_y = cast(float, meta.get("label_y", y_top_dash - 13.0))
            painter.drawText(QRectF(item.x - 10.0, label_y, 20.0, 14.0),
                             Qt.AlignmentFlag.AlignCenter, item.label)
            if item.sublabel:
                painter.setPen(colors.muted)
                painter.setFont(f_tiny)
                # A packed lane can end just short of B, under this text.
                _draw_text_over_lines(
                    painter, fill,
                    QRectF(item.x - 32.0, y_bot_dash + 1.0, 64.0, 13.0),
                    Qt.AlignmentFlag.AlignCenter, item.sublabel)

        elif item.kind == "edge_glyph":
            _draw_edge_glyph(painter, item.x, item.y, item.width, item.height,
                             item.label, col)

        elif item.kind in ("lane_label", "zoom_label"):
            is_vic = item.role == "victim"
            compact = bool(meta.get("compact"))
            f_main = f_label_bold if is_vic else f_label
            fm_main = QFontMetrics(f_main)
            fm_sub = QFontMetrics(f_tiny)
            lh_main = fm_main.height() + 2.0
            lh_sub = fm_sub.height() + 2.0
            # A zoom box's lane labels sit on the dashed lines to the driver
            # zoom, which must pass behind the text.
            behind = colors.panel if item.kind == "zoom_label" else None
            text_over_lines = partial(_draw_text_over_lines, painter, behind)
            if item.sublabel and compact:
                # Single-line compact label so 5 lanes never overlap in short widgets.
                painter.setPen(col)
                painter.setFont(f_main)
                combined = fm_main.elidedText(
                    f"{item.label} \u00b7 {item.sublabel}",
                    Qt.TextElideMode.ElideRight,
                    int(max(20.0, item.width)),
                )
                text_over_lines(
                    QRectF(item.x, item.y - lh_main / 2.0, item.width + 2.0, lh_main),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    combined,
                )
            elif item.sublabel:
                painter.setPen(col)
                painter.setFont(f_main)
                text_over_lines(
                    QRectF(item.x, item.y - lh_main + 1.0, item.width + 8.0, lh_main),
                    Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft,
                    item.label,
                )
                painter.setPen(colors.muted)
                painter.setFont(f_tiny)
                sub_text = fm_sub.elidedText(
                    item.sublabel,
                    Qt.TextElideMode.ElideRight,
                    int(max(20.0, item.width)),
                )
                text_over_lines(
                    QRectF(item.x, item.y + 1.0, item.width + 2.0, lh_sub),
                    Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
                    sub_text,
                )
            else:
                painter.setPen(col)
                painter.setFont(f_main)
                text_over_lines(
                    QRectF(item.x, item.y - lh_main / 2.0, item.width + 8.0, lh_main),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    item.label,
                )

        elif item.kind == "header":
            painter.setPen(colors.ink)
            painter.setFont(f_header)
            painter.drawText(
                QRectF(item.x, item.y, item.width, item.height * 0.56),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                item.label,
            )
            if item.sublabel:
                painter.setPen(colors.muted)
                painter.setFont(f_sub)
                painter.drawText(
                    QRectF(item.x, item.y + item.height * 0.54, item.width, item.height * 0.44),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    item.sublabel,
                )

        elif item.kind == "annotation":
            if item.role == "overview_heading":
                painter.setPen(colors.muted)
                painter.setFont(f_tiny)
                if item.sublabel:
                    painter.drawText(
                        QRectF(item.x, item.y, item.width * 0.5, item.height),
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                        item.sublabel,
                    )
            elif item.role in ("zoom_heading", "driver_zoom_heading"):
                painter.setPen(colors.heading)
                painter.setFont(f_zoom_head)
                fm_zh = QFontMetrics(f_zoom_head)
                heading_lbl = (
                    fm_zh.elidedText(item.label, Qt.TextElideMode.ElideRight, int(item.width))
                    if item.role == "zoom_heading" else item.label
                )
                painter.drawText(
                    QRectF(item.x, item.y, item.width, item.height),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    heading_lbl,
                )

        elif item.kind == "footnote":
            painter.setPen(colors.muted)
            painter.setFont(f_tiny)
            fm_f = QFontMetrics(f_tiny)
            n_lines = item.label.count("\n") + 1
            painter.drawText(
                QRectF(item.x, item.y, item.width, max(item.height, (fm_f.height() + 3.0) * n_lines)),
                Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight,
                item.label,
            )

    painter.restore()
    if fit_s != 1.0:
        scene = replace(
            scene,
            width=scene.width * fit_s,
            height=scene.height * fit_s,
            items=tuple(
                replace(
                    item,
                    x=item.x * fit_s,
                    y=item.y * fit_s,
                    width=item.width * fit_s,
                    height=item.height * fit_s,
                    x2=None if item.x2 is None else item.x2 * fit_s,
                    y2=None if item.y2 is None else item.y2 * fit_s,
                )
                for item in scene.items
            ),
            stage_hitboxes=tuple(
                (st, QRectF(box.x() * fit_s, box.y() * fit_s,
                            box.width() * fit_s, box.height() * fit_s))
                for st, box in scene.stage_hitboxes
            ),
        )
    return scene


# ---------------------------------------------------------------------------
# Slide-quality PNG and SVG exports (shared drawing routine)
# ---------------------------------------------------------------------------

def _resolve_colors(theme_mode: str | None, palette: QPalette | None) -> SchematicColors:
    if theme_mode == "light":
        return SchematicColors.light()
    if theme_mode == "dark":
        return SchematicColors.dark()
    return SchematicColors.from_palette(palette)


def render_schematic_svg(
    data: RouteDiagramData,
    *,
    selected_stage: int | None = None,
    width: int = EXPORT_WIDTH,
    height: int = EXPORT_HEIGHT,
    theme_mode: str | None = "dark",
    palette: QPalette | None = None,
    font: QFont | None = None,
) -> tuple[str, SchematicScene]:
    """Render the schematic to an in-memory SVG string using `QSvgGenerator`."""
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    generator = QSvgGenerator()
    generator.setOutputDevice(buf)
    generator.setSize(QSize(width, height))
    generator.setViewBox(QRectF(0, 0, width, height))
    generator.setTitle(f"{data.title} - {data.subtitle}")
    generator.setDescription(data.aria_label)

    colors = _resolve_colors(theme_mode, palette)
    painter = QPainter(generator)
    try:
        scene = draw_schematic(
            painter, data, QRectF(0.0, 0.0, float(width), float(height)), colors,
            selected_stage=selected_stage, font=font,
            show_header=True, fill_background=True, interactive_hint=False,
        )
    finally:
        painter.end()
    buf.close()
    svg_text = bytes(buf.data()).decode("utf-8")
    return svg_text, scene


def export_schematic_svg(
    data: RouteDiagramData,
    path: Path | str,
    *,
    selected_stage: int | None = None,
    width: int = EXPORT_WIDTH,
    height: int = EXPORT_HEIGHT,
    theme_mode: str | None = "dark",
    palette: QPalette | None = None,
    font: QFont | None = None,
) -> SchematicScene:
    """Export the schematic as a scalable SVG slide using `QSvgGenerator`."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    generator = QSvgGenerator()
    generator.setFileName(str(dest))
    generator.setSize(QSize(width, height))
    generator.setViewBox(QRectF(0, 0, width, height))
    generator.setTitle(f"{data.title} - {data.subtitle}")
    generator.setDescription(data.aria_label)

    colors = _resolve_colors(theme_mode, palette)
    painter = QPainter()
    if not painter.begin(generator):
        raise OSError(f"could not write schematic SVG to {dest}")
    ended = False
    try:
        scene = draw_schematic(
            painter, data, QRectF(0.0, 0.0, float(width), float(height)), colors,
            selected_stage=selected_stage, font=font,
            show_header=True, fill_background=True, interactive_hint=False,
        )
        ended = painter.end()
    finally:
        if painter.isActive():
            painter.end()
    if not ended:
        raise OSError(f"could not write schematic SVG to {dest}")
    return scene


def render_schematic_image(
    data: RouteDiagramData,
    *,
    selected_stage: int | None = None,
    width: int = EXPORT_WIDTH,
    height: int = EXPORT_HEIGHT,
    scale: float = 2.0,
    theme_mode: str | None = "dark",
    palette: QPalette | None = None,
    font: QFont | None = None,
) -> tuple[QImage, SchematicScene]:
    """Render the schematic to a high-DPI `QImage` (for PNG export and pixel tests)."""
    px_w = max(1, round(width * scale))
    px_h = max(1, round(height * scale))
    image = QImage(px_w, px_h, QImage.Format.Format_ARGB32)
    image.setDevicePixelRatio(scale)
    colors = _resolve_colors(theme_mode, palette)
    image.fill(colors.bg)
    painter = QPainter(image)
    try:
        scene = draw_schematic(
            painter, data, QRectF(0.0, 0.0, float(width), float(height)), colors,
            selected_stage=selected_stage, font=font,
            show_header=True, fill_background=True, interactive_hint=False,
        )
    finally:
        painter.end()
    return image, scene


def export_schematic_png(
    data: RouteDiagramData,
    path: Path | str,
    *,
    selected_stage: int | None = None,
    width: int = EXPORT_WIDTH,
    height: int = EXPORT_HEIGHT,
    scale: float = 2.0,
    theme_mode: str | None = "dark",
    palette: QPalette | None = None,
    font: QFont | None = None,
) -> SchematicScene:
    """Export the schematic as a high-DPI PNG slide."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    image, scene = render_schematic_image(
        data, selected_stage=selected_stage, width=width, height=height,
        scale=scale, theme_mode=theme_mode, palette=palette, font=font,
    )
    if not image.save(str(dest), "PNG"):
        raise OSError(f"could not write PNG schematic to {dest}")
    return scene


# ---------------------------------------------------------------------------
# Interactive Solve-tab widget
# ---------------------------------------------------------------------------

class RouteDiagramWidget(QWidget):
    """Interactive Overview + Zoom route schematic, theme-aware and accessible."""

    stage_selected = pyqtSignal(int)
    zoom_changed = pyqtSignal(float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        install_fonts()
        self._data: RouteDiagramData | None = None
        self._state = "awaiting"
        self._shown: RouteDiagramData | None = None
        self._name_scale = 1.0
        self._selected_stage = 1
        self._last_scene: SchematicScene | None = None
        self._zoom = ZOOM_MIN
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._press_pos: QPointF | None = None
        self._press_pan = (0.0, 0.0)
        self._dragging = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self._sync()

    # -- public -------------------------------------------------------------------

    def set_data(self, data: RouteDiagramData | None, state: str = "current") -> None:
        """Show `data` as the current result or as the previous one, or nothing."""
        self._data = data
        if data is None:
            self._state = "awaiting" if state == "current" else state
            self._selected_stage = 1
            self._last_scene = None
            self.reset_zoom()
        else:
            self._state = state
            self._selected_stage = data.default_stage
            self._clamp_pan()
        self._name_scale = NAME_SCALES[-1]
        minimum = 120 if data is None else ceil(self._needed(data.elided(2)))
        self.setMinimumWidth(minimum)
        self.updateGeometry()
        self._relayout()
        self._sync()

    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def is_zoomed(self) -> bool:
        return self._zoom > ZOOM_MIN + 1e-6

    @property
    def pan(self) -> tuple[float, float]:
        return (self._pan_x, self._pan_y)

    def set_zoom(self, factor: float, *, anchor: QPointF | None = None) -> None:
        """Set view zoom relative to Fit (`1.0` = Fit, up to `ZOOM_MAX`)."""
        new_zoom = max(ZOOM_MIN, min(ZOOM_MAX, float(factor)))
        if abs(new_zoom - ZOOM_MIN) <= 1e-6:
            new_zoom = ZOOM_MIN
        old_zoom = self._zoom
        if abs(new_zoom - old_zoom) <= 1e-6:
            return
        if new_zoom == ZOOM_MIN:
            self._pan_x = 0.0
            self._pan_y = 0.0
        else:
            ax = self.width() / 2.0 if anchor is None else anchor.x()
            ay = self.height() / 2.0 if anchor is None else anchor.y()
            content_x = (self._pan_x + ax) / old_zoom
            content_y = (self._pan_y + ay) / old_zoom
            self._pan_x = content_x * new_zoom - ax
            self._pan_y = content_y * new_zoom - ay
        self._zoom = new_zoom
        self._clamp_pan()
        self._update_cursor()
        self.zoom_changed.emit(self._zoom)
        self.update()

    def zoom_in(self, *, anchor: QPointF | None = None) -> None:
        for step in ZOOM_STEPS:
            if step > self._zoom + 1e-6:
                self.set_zoom(step, anchor=anchor)
                return
        self.set_zoom(ZOOM_MAX, anchor=anchor)

    def zoom_out(self, *, anchor: QPointF | None = None) -> None:
        for step in reversed(ZOOM_STEPS):
            if step < self._zoom - 1e-6:
                self.set_zoom(step, anchor=anchor)
                return
        self.set_zoom(ZOOM_MIN, anchor=anchor)

    def reset_zoom(self) -> None:
        had_pan = self._pan_x != 0.0 or self._pan_y != 0.0
        if self.is_zoomed or had_pan:
            self._zoom = ZOOM_MIN
            self._pan_x = 0.0
            self._pan_y = 0.0
            self._update_cursor()
            self.zoom_changed.emit(self._zoom)
            self.update()

    def _clamp_pan(self) -> None:
        max_x = max(0.0, float(self.width()) * (self._zoom - 1.0))
        max_y = max(0.0, float(self.height()) * (self._zoom - 1.0))
        self._pan_x = max(0.0, min(max_x, self._pan_x))
        self._pan_y = max(0.0, min(max_y, self._pan_y))

    @property
    def data(self) -> RouteDiagramData | None:
        return self._data

    @property
    def state(self) -> str:
        return self._state

    @property
    def selected_stage(self) -> int:
        return self._selected_stage

    def select_stage(self, stage: int) -> None:
        """Select a 1-indexed stage for the Zoom view."""
        if self._data is None:
            return
        clamped = max(1, min(self._data.n_stages, int(stage)))
        if clamped != self._selected_stage:
            self._selected_stage = clamped
            self.stage_selected.emit(clamped)
            self.update()

    @property
    def scene(self) -> SchematicScene | None:
        return self._last_scene

    @property
    def parts(self) -> tuple:
        """The parts actually drawn, after any elision for the current width."""
        return () if self._shown is None else self._shown.parts

    def omissions(self) -> tuple:
        return () if self._shown is None else self._shown.omissions

    def export_schematic(self, path: Path | str, *, theme_mode: str | None = None) -> SchematicScene:
        """Export the current schematic to SVG or PNG (inferred from `path` suffix)."""
        if self._data is None:
            raise ValueError("no schematic to export")
        dest = Path(path)
        if dest.suffix.lower() == ".png":
            return export_schematic_png(
                self._data, dest, selected_stage=self._selected_stage,
                theme_mode=theme_mode, palette=self.palette(), font=self.font(),
            )
        return export_schematic_svg(
            self._data, dest, selected_stage=self._selected_stage,
            theme_mode=theme_mode, palette=self.palette(), font=self.font(),
        )

    # -- fonts and metrics --------------------------------------------------------

    def _name_font(self, scale: float | None = None) -> QFont:
        font = QFont(self.font())
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFamilies(list(MONO_FONTS))
        font.setPointSizeF(max(6.0, font.pointSizeF() * 0.85 * (
            self._name_scale if scale is None else scale)))
        return font

    def _caption_font(self) -> QFont:
        font = QFont(self.font())
        font.setPointSizeF(max(6.0, font.pointSizeF() * 0.85))
        return font

    def sizeHint(self) -> QSize:
        if self._data is None:
            return QSize(360, 56)
        five_lanes = self._data.left_has_outer or self._data.right_has_outer
        return QSize(840, 380 if five_lanes else 345)

    def minimumSizeHint(self) -> QSize:
        if self._data is None:
            return QSize(120, 48)
        return QSize(280, 240)

    def _min_px(self, part) -> float:
        names = QFontMetrics(self._name_font())
        captions = QFontMetrics(self._caption_font())
        if isinstance(part, DiagramCell):
            return max(names.horizontalAdvance(part.name), GATE_WIDTH) + 2 * GATE_PAD
        if isinstance(part, DiagramNode):
            return max(captions.horizontalAdvance(part.caption),
                       captions.horizontalAdvance(part.name)) + 2 * NODE_PAD
        if isinstance(part, DiagramOmission):
            return captions.horizontalAdvance(part.label) + 2 * NODE_PAD
        if part.labelled:
            lines = part.label.split("\n")
            return max(captions.horizontalAdvance(line) for line in lines) + 2 * NODE_PAD
        return float(WIRE_MIN)

    def _needed(self, data: RouteDiagramData) -> float:
        return sum(self._min_px(p) for p in data.parts)

    # -- layout -------------------------------------------------------------------

    def _fit(self) -> RouteDiagramData | None:
        """The model drawn at this width: all stages when they fit, otherwise the
        first stages, an explicit omitted range and the last one."""
        if self._data is None:
            return None
        total = sum(1 for p in self._data.parts
                    if isinstance(p, DiagramCell) and p.role == "stage")
        for scale in NAME_SCALES:
            self._name_scale = scale
            if self._needed(self._data) <= self.width():
                return self._data
        narrowest = self._data
        for scale in NAME_SCALES:
            self._name_scale = scale
            for budget in range(total - 1, 1, -1):
                candidate = self._data.elided(budget)
                if candidate is self._data:
                    break
                narrowest = candidate
                if self._needed(candidate) <= self.width():
                    return candidate
        return narrowest

    def _relayout(self) -> None:
        self._shown = self._fit()
        self.update()

    def resizeEvent(self, event) -> None:
        self._clamp_pan()
        self._relayout()
        super().resizeEvent(event)

    def changeEvent(self, event) -> None:
        self.update()
        super().changeEvent(event)

    # -- interaction (click a stage in the overview to zoom it; drag/wheel to pan) --

    def _to_scene_pos(self, pos: QPointF) -> QPointF:
        return QPointF(
            (pos.x() + self._pan_x) / self._zoom,
            (pos.y() + self._pan_y) / self._zoom,
        )

    def _stage_at(self, pos: QPointF) -> int | None:
        if self._last_scene is None:
            return None
        scene_pos = self._to_scene_pos(pos)
        for stage, box in self._last_scene.stage_hitboxes:
            if box.contains(scene_pos):
                return stage
        return None

    def _update_cursor(self, pos: QPointF | None = None) -> None:
        if self._dragging:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if pos is not None and self._stage_at(pos) is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            return
        self.setCursor(Qt.CursorShape.OpenHandCursor
                       if self.is_zoomed else Qt.CursorShape.ArrowCursor)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            if self.is_zoomed:
                self._press_pos = pos
                self._press_pan = (self._pan_x, self._pan_y)
                self._dragging = False
                event.accept()
                return
            hit = self._stage_at(pos)
            if hit is not None:
                self.select_stage(hit)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        if self._press_pos is not None and self.is_zoomed:
            dx = pos.x() - self._press_pos.x()
            dy = pos.y() - self._press_pos.y()
            if self._dragging or math.hypot(dx, dy) >= _DRAG_THRESHOLD_PX:
                self._dragging = True
                self._pan_x = self._press_pan[0] - dx
                self._pan_y = self._press_pan[1] - dy
                self._clamp_pan()
                self._update_cursor(pos)
                self.update()
                event.accept()
                return
        self._update_cursor(pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_drag = self._dragging
            self._press_pos = None
            self._dragging = False
            pos = event.position()
            if not was_drag:
                hit = self._stage_at(pos)
                if hit is not None:
                    self.select_stage(hit)
            self._update_cursor(pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:
        if self._data is None:
            super().wheelEvent(event)
            return
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta > 0:
                self.set_zoom(self._zoom * 1.25, anchor=event.position())
            elif delta < 0:
                self.set_zoom(self._zoom / 1.25, anchor=event.position())
            event.accept()
            return
        if self.is_zoomed:
            pixel = event.pixelDelta()
            if not pixel.isNull():
                dx, dy = float(pixel.x()), float(pixel.y())
            else:
                angle = event.angleDelta()
                dx, dy = angle.x() / 3.0, angle.y() / 3.0
            self._pan_x -= dx
            self._pan_y -= dy
            self._clamp_pan()
            self.update()
            event.accept()
            return
        super().wheelEvent(event)

    # -- accessibility ------------------------------------------------------------

    def _sync(self) -> None:
        if self._data is None:
            message = _STATE_MESSAGES.get(self._state, "awaiting a result \u2026")
            self.setAccessibleName(f"Route schematic: {message.rstrip(' \u2026')}")
            self.setAccessibleDescription(message)
            self.setToolTip("")
            return
        if self._state == "best_attempt":
            word = "best attempt"
        elif self._state == "current":
            word = "current result"
        else:
            word = "previous result, not the current inputs"
        self.setAccessibleName(f"Route schematic ({word}): {self._data.title}")
        description = self._data.aria_label
        footnote = self._data.cg_footnote_lines()
        if footnote:
            description += "\n" + " ".join(footnote)
        if self._state not in ("current", "best_attempt"):
            description += " This is the previous result, not the current inputs."
        self.setAccessibleDescription(description)
        self.setToolTip("")

    # -- painting -----------------------------------------------------------------

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colors = current_theme().schematic
        if self._data is None or self._shown is None:
            painter.setPen(colors.muted)
            painter.drawText(QRectF(0, 0, self.width(), self.height()),
                             Qt.AlignmentFlag.AlignCenter,
                             _STATE_MESSAGES.get(self._state, "awaiting a result \u2026"))
            painter.end()
            return
        painter.setClipRect(self.rect())
        if self.is_zoomed:
            painter.translate(-self._pan_x, -self._pan_y)
            painter.scale(self._zoom, self._zoom)
        self._last_scene = draw_schematic(
            painter, self._data, QRectF(0.0, 0.0, float(self.width()), float(self.height())),
            colors, selected_stage=self._selected_stage, font=self.font(),
            show_header=False, fill_background=False, interactive_hint=True,
            shown_override=self._shown,
        )
        painter.end()


def make_schematic_zoom_controls(
    diagram: RouteDiagramWidget,
    *,
    on_expand=None,
) -> tuple[QToolButton, QToolButton, QToolButton, QToolButton | None]:
    """Build compact `-` / `Fit` / `+` (and optional `Expand`) buttons bound to `diagram`."""
    zoom_out_btn = QToolButton()
    zoom_out_btn.setText("\u2212")
    zoom_out_btn.setToolTip("Zoom out schematic (Ctrl+scroll down)")
    zoom_out_btn.setAccessibleName("Zoom out schematic")
    zoom_out_btn.setAutoRaise(False)
    zoom_out_btn.clicked.connect(lambda: diagram.zoom_out())

    reset_btn = QToolButton()
    reset_btn.setText("Fit")
    reset_btn.setMinimumWidth(46)
    reset_btn.setToolTip("Reset schematic zoom to Fit (Esc when zoomed)")
    reset_btn.setAccessibleName("Reset schematic zoom to Fit")
    reset_btn.clicked.connect(diagram.reset_zoom)

    zoom_in_btn = QToolButton()
    zoom_in_btn.setText("+")
    zoom_in_btn.setToolTip("Zoom in schematic (Ctrl+scroll up)")
    zoom_in_btn.setAccessibleName("Zoom in schematic")
    zoom_in_btn.clicked.connect(lambda: diagram.zoom_in())

    expand_btn: QToolButton | None = None
    if on_expand is not None:
        expand_btn = QToolButton()
        expand_btn.setText("Expand")
        expand_btn.setToolTip("Open the schematic in a larger window")
        expand_btn.setAccessibleName("Expand schematic")
        expand_btn.clicked.connect(on_expand)

    for btn in (zoom_out_btn, reset_btn, zoom_in_btn, *(
        (expand_btn,) if expand_btn is not None else ()
    )):
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def sync(factor: float) -> None:
        zoomed = factor > ZOOM_MIN + 1e-6
        reset_btn.setText(f"{round(factor * 100)}%" if zoomed else "Fit")
        reset_btn.setEnabled(zoomed)
        zoom_out_btn.setEnabled(zoomed)
        zoom_in_btn.setEnabled(factor < ZOOM_MAX - 1e-6)

    diagram.zoom_changed.connect(sync)
    sync(diagram.zoom)
    return zoom_out_btn, reset_btn, zoom_in_btn, expand_btn


class SchematicDialog(QDialog):
    """Expanded schematic viewer with zoom, pan, stage selection, and Esc handling."""

    def __init__(
        self,
        data: RouteDiagramData,
        *,
        state: str = "current",
        selected_stage: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Route schematic \u2014 {data.title}")
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        self.diagram = RouteDiagramWidget(self)
        self.diagram.set_data(data, state)
        if selected_stage is not None:
            self.diagram.select_stage(selected_stage)

        heading = QLabel(f"{data.title} \u00b7 {data.subtitle}")
        heading.setProperty("role", "heading")
        zoom_out_btn, reset_btn, zoom_in_btn, _ = make_schematic_zoom_controls(
            self.diagram)
        close_btn = QToolButton()
        close_btn.setText("Close")
        close_btn.setToolTip("Close expanded schematic (Esc)")
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.clicked.connect(self.close)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(4)
        header.addWidget(heading, 1)
        header.addWidget(zoom_out_btn)
        header.addWidget(reset_btn)
        header.addWidget(zoom_in_btn)
        header.addWidget(close_btn)

        facts = QLabel(" \u00b7 ".join(data.facts))
        facts.setProperty("role", "muted")
        facts.setWordWrap(True)
        note = QLabel(" \u00b7 ".join(data.notes))
        note.setProperty("role", "warning")
        note.setWordWrap(True)
        note.setVisible(bool(data.notes))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        layout.addLayout(header)
        layout.addWidget(self.diagram, 1)
        layout.addWidget(facts)
        layout.addWidget(note)

        # Size comfortably in landscape so Overview + Zoom headers never elide.
        target_w, target_h = 1280, 740
        if parent is not None:
            target_w = max(1265, min(1400, int(parent.width() * 1.15)))
            target_h = max(560, min(760, int(parent.height() * 0.96)))
        screen = self.screen() or (parent.screen() if parent is not None else None)
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(target_w, avail.width() - 40)
            target_h = min(target_h, avail.height() - 60)
        self.resize(max(640, target_w), max(420, target_h))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.diagram.is_zoomed:
            self.diagram.reset_zoom()
            event.accept()
            return
        super().keyPressEvent(event)

"""The route schematic: a data model derived from an accepted solve, and the widget
that draws it.

The topology comes from the result alone - `result.route`, `result.n_stages` and the
selected probe's `stage_length_um`, `end_kind`, `end_cell` and `end_fanout` - so the
diagram always describes the design that actually ran. Nothing is inferred from the
configuration: a result with no selected probe yields no model at all.
"""

from dataclasses import dataclass, replace
from math import ceil

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt
from PyQt6.QtGui import QFont, QFontMetrics, QPainter, QPainterPath, QPalette, QPen
from PyQt6.QtWidgets import QSizePolicy, QWidget

from longhaul.gui import format as gui_format
from longhaul.gui.theme import MONO_FONTS
from longhaul.model import wire_geometry

# Layout constants, in pixels.
GATE_WIDTH = 40
GATE_HEIGHT = 22
GATE_PAD = 3
BUBBLE_RADIUS = 3
NODE_PAD = 3
WIRE_MIN = 8
VERTICAL_PAD = 4
SYMBOL_GAP = 4
# The cell-name font shrinks through these scales before stages are elided, so a
# route that fits keeps every stage at a slightly smaller label.
NAME_SCALES = (1.0, 0.9, 0.8, 0.7)

_POLARITY_WORDS = {"restorer": "polarity restored", "even": "polarity preserved",
                   "none": "polarity not restored"}
_STATE_MESSAGES = {
    "awaiting": "awaiting a result \u2026",
    "no_design": "no design meets the limit",
    "failed": "the solve failed",
    "cancelled": "the solve was cancelled",
    "budget": "the probe budget ran out",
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


def _um(value: float) -> str:
    return f"{value:.4g} \u00b5m"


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
        return tech.catalog.get(route.vth, tech.cfg.end_load_family, tech.cfg.end_load_drive)
    return None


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


@dataclass(frozen=True)
class RouteDiagramData:
    """Everything the schematic shows, in signal order from A to the last symbol."""

    parts: tuple
    n_stages: int
    end_kind: str
    route_length_um: float
    title: str
    subtitle: str
    facts: tuple[str, ...]
    notes: tuple[str, ...]
    aria_label: str

    @classmethod
    def from_result(cls, tech, result) -> "RouteDiagramData | None":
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
        notes: list[str] = []
        if probe.end_kind == "restorer" and end_cell is not None:
            # The boundary is the restorer output, after its inversion bubble.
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
            # The boundary is the end-load input; its output is beyond the measured path.
            parts.append(DiagramNode("B", "Delay target"))
            parts.append(DiagramSpan("terminal"))
            parts.append(DiagramCell(end_cell.name, end_cell.inverting, "End load",
                                     "end_load"))
        else:
            parts.append(DiagramNode("B", "Delay target"))

        # The representative span is the last route span: it carries the boundary, so it
        # is never the collapsed continuation.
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
        facts = (
            f"{route.layer} \u00b7 {_um(span)} / span",
            f"{width:.2f} \u00b5m width \u00b7 {spacing:.2f} \u00b5m spacing",
            " \u00b7 ".join([below, above,
                             "1 via cut" if cuts == 1 else f"{cuts} via cuts"]),
        )
        return cls(
            parts=tuple(parts), n_stages=n, end_kind=probe.end_kind,
            route_length_um=route.length_um,
            title=f"{gui_format.format_si(route.length_um, 'um')} route",
            subtitle=subtitle, facts=facts, notes=tuple(notes),
            aria_label=_aria_label(result, cell, end_cell, n, span, route))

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
        facts = (
            f"{route.layer} \u00b7 {_um(span)} / span",
            f"{width:.2f} \u00b5m width \u00b7 {spacing:.2f} \u00b5m spacing",
            " \u00b7 ".join([below, above,
                             "1 via cut" if cuts == 1 else f"{cuts} via cuts"]),
        )
        stage_word = "stage" if n == 1 else "stages"
        aria = (f"Best attempt: input A drives {n} {cell.name} {stage_word} over "
                f"{route.length_um:.4g} micrometers of {route.layer}.")
        return cls(
            parts=tuple(parts), n_stages=n, end_kind="best",
            route_length_um=route.length_um,
            title=f"{gui_format.format_si(route.length_um, 'um')} route",
            subtitle=gui_format.count_noun(n, "stage"), facts=facts, notes=(),
            aria_label=aria)

    @property
    def cells(self) -> tuple:
        return tuple(p for p in self.parts if isinstance(p, DiagramCell))

    @property
    def spans(self) -> tuple:
        return tuple(p for p in self.parts if isinstance(p, DiagramSpan))

    @property
    def omissions(self) -> tuple:
        return tuple(p for p in self.parts if isinstance(p, DiagramOmission))

    def elided(self, budget: int) -> "RouteDiagramData":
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
                    # The span leaving the last shown stage is absorbed by the omission.
                    out.append(part)
                    i += 2
                    continue
            out.append(part)
            i += 1
        if not omitted:
            return self
        return replace(self, parts=tuple(out))


class RouteDiagramWidget(QWidget):
    """The schematic itself: palette-aware, and named and described for a screen reader."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._data: RouteDiagramData | None = None
        self._state = "awaiting"
        self._shown: RouteDiagramData | None = None
        self._name_scale = 1.0
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._sync()

    # -- public -------------------------------------------------------------------

    def set_data(self, data: RouteDiagramData | None, state: str = "current") -> None:
        """Show `data` as the current result or as the previous one, or nothing."""
        self._data = data
        if data is None:
            self._state = "awaiting" if state == "current" else state
        else:
            self._state = state
        self._name_scale = NAME_SCALES[-1]
        minimum = 120 if data is None else ceil(self._needed(data.elided(2)))
        self.setMinimumWidth(minimum)
        self._relayout()
        self._sync()

    @property
    def data(self) -> RouteDiagramData | None:
        return self._data

    @property
    def state(self) -> str:
        return self._state

    @property
    def parts(self) -> tuple:
        """The parts actually drawn, after any elision for the current width."""
        return () if self._shown is None else self._shown.parts

    def omissions(self) -> tuple:
        return () if self._shown is None else self._shown.omissions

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

    def _rows(self) -> tuple[float, float, float]:
        """The heights of the name row, the symbol row and the caption row."""
        return (2 * QFontMetrics(self._name_font(1.0)).height(),
                float(GATE_HEIGHT + SYMBOL_GAP),
                float(QFontMetrics(self._caption_font()).height()))

    def _height(self) -> int:
        return int(sum(self._rows()) + 2 * VERTICAL_PAD)

    def sizeHint(self) -> QSize:
        return QSize(360, self._height())

    def minimumSizeHint(self) -> QSize:
        return QSize(120, self._height())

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

    @staticmethod
    def _weight(part) -> float:
        return 0.0 if isinstance(part, (DiagramCell, DiagramNode)) else 1.0

    def _needed(self, data: RouteDiagramData) -> float:
        return sum(self._min_px(p) for p in data.parts)

    # -- layout -------------------------------------------------------------------

    def _fit(self) -> RouteDiagramData | None:
        """The model drawn at this width: the whole route when a smaller cell name
        makes it fit, otherwise the first stages, an explicit omitted range and the
        last one."""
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
        self._relayout()
        super().resizeEvent(event)

    def changeEvent(self, event) -> None:
        self.update()
        super().changeEvent(event)

    def _rects(self, parts: tuple) -> list[tuple[float, float]]:
        mins = [self._min_px(p) for p in parts]
        weights = [self._weight(p) for p in parts]
        extra = max(0.0, self.width() - sum(mins))
        weight_sum = sum(weights)
        out, x = [], 0.0
        for minimum, weight in zip(mins, weights):
            width = minimum + (extra * weight / weight_sum if weight_sum else 0.0)
            out.append((x, width))
            x += width
        return out

    # -- accessibility ------------------------------------------------------------

    def _sync(self) -> None:
        if self._data is None:
            message = _STATE_MESSAGES.get(self._state, "awaiting a result …")
            self.setAccessibleName(f"Route schematic: {message.rstrip(' …')}")
            self.setAccessibleDescription(message)
            self.setToolTip("" if self._state == "awaiting" else message)
            return
        if self._state == "best_attempt":
            word = "best attempt"
        elif self._state == "current":
            word = "current result"
        else:
            word = "previous result, not the current inputs"
        self.setAccessibleName(f"Route schematic ({word}): {self._data.title}")
        description = self._data.aria_label
        if self._state not in ("current", "best_attempt"):
            description += " This is the previous result, not the current inputs."
        self.setAccessibleDescription(description)
        self.setToolTip(description)

    # -- painting -----------------------------------------------------------------

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        palette = self.palette()
        ink = palette.color(QPalette.ColorRole.WindowText)
        muted = palette.color(QPalette.ColorRole.PlaceholderText)
        surface = palette.color(QPalette.ColorRole.Window)
        if muted.alpha() == 0 or abs(muted.lightness() - surface.lightness()) < 85:
            muted = ink
        name_h, symbol_h, caption_h = self._rows()
        top = float(VERTICAL_PAD)
        mid = top + name_h + symbol_h / 2
        if self._shown is None:
            painter.setPen(muted)
            painter.drawText(QRectF(0, 0, self.width(), self.height()),
                             Qt.AlignmentFlag.AlignCenter,
                             _STATE_MESSAGES.get(self._state, "awaiting a result \u2026"))
            painter.end()
            return
        for part, (x, w) in zip(self._shown.parts, self._rects(self._shown.parts)):
            if isinstance(part, DiagramCell):
                self._paint_cell(painter, part, x, w, top, name_h, mid, caption_h, ink, muted)
            elif isinstance(part, DiagramNode):
                self._paint_node(painter, part, x, w, top, name_h, mid, caption_h, ink, muted,
                                 at_end=part is self._shown.parts[-1])
            elif isinstance(part, DiagramOmission):
                self._paint_omission(painter, part, x, w, mid, caption_h, ink, muted)
            else:
                self._paint_span(painter, part, x, w, top, name_h, mid, ink, muted)
        painter.end()

    def _paint_span(self, painter, part, x, w, top, name_h, mid, ink, muted) -> None:
        pen = QPen(ink)
        pen.setWidthF(1.5)
        painter.setPen(pen)
        painter.drawLine(QPointF(x, mid), QPointF(x + w, mid))
        if part.labelled:
            painter.setPen(muted)
            painter.setFont(self._caption_font())
            painter.drawText(QRectF(x, top, w, name_h),
                             Qt.AlignmentFlag.AlignCenter, part.label)

    def _paint_omission(self, painter, part, x, w, mid, caption_h, ink, muted) -> None:
        pen = QPen(ink)
        pen.setWidthF(1.5)
        pen.setStyle(Qt.PenStyle.DotLine)
        painter.setPen(pen)
        painter.drawLine(QPointF(x, mid), QPointF(x + w, mid))
        painter.setPen(muted)
        painter.setFont(self._caption_font())
        painter.drawText(QRectF(x, mid + GATE_HEIGHT / 2 + SYMBOL_GAP / 2, w, caption_h),
                         Qt.AlignmentFlag.AlignCenter, part.label)

    def _paint_node(self, painter, part, x, w, top, name_h, mid, caption_h, ink,
                    muted, *, at_end: bool) -> None:
        centre = x + w / 2
        pen = QPen(ink)
        pen.setWidthF(1.5)
        painter.setPen(pen)
        start = centre if part.name == "A" else x
        end = centre if at_end else x + w
        painter.drawLine(QPointF(start, mid), QPointF(end, mid))
        node_color = self.palette().color(QPalette.ColorRole.Accent)
        painter.setPen(node_color)
        painter.setBrush(node_color)
        painter.drawEllipse(QRectF(centre - 3, mid - 3, 6, 6))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if part.name == "B":  # the dashed measurement boundary runs through the node
            dashed = QPen(node_color)
            dashed.setWidthF(1.0)
            dashed.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(dashed)
            painter.drawLine(QPointF(centre, top + name_h + 1),
                             QPointF(centre, top + name_h + GATE_HEIGHT + SYMBOL_GAP))
        painter.setPen(node_color)
        painter.setFont(self._caption_font())
        painter.drawText(QRectF(x, top, w, name_h),
                         Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
                         part.name)
        painter.setPen(muted)
        painter.drawText(QRectF(x, top + name_h + GATE_HEIGHT + SYMBOL_GAP, w, caption_h),
                         Qt.AlignmentFlag.AlignCenter, part.caption)

    def _paint_cell(self, painter, part, x, w, top, name_h, mid, caption_h, ink,
                    muted) -> None:
        centre = x + w / 2
        left = centre - GATE_WIDTH / 2
        right = centre + GATE_WIDTH / 2
        pen = QPen(ink)
        pen.setWidthF(1.5)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(QPointF(x, mid), QPointF(left, mid))
        path = QPainterPath()
        path.moveTo(left, mid - GATE_HEIGHT / 2)
        path.lineTo(left, mid + GATE_HEIGHT / 2)
        path.lineTo(right, mid)
        path.closeSubpath()
        painter.drawPath(path)
        if part.inverting:  # an inverter gets a small output bubble
            painter.drawEllipse(QRectF(right + 1, mid - BUBBLE_RADIUS,
                                       2 * BUBBLE_RADIUS, 2 * BUBBLE_RADIUS))
            right += 2 * BUBBLE_RADIUS + 1
        painter.drawLine(QPointF(right, mid), QPointF(x + w, mid))
        painter.setFont(self._name_font())
        painter.setPen(ink)
        painter.drawText(QRectF(x, top, w, name_h),
                         Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
                         part.name)
        painter.setFont(self._caption_font())
        painter.setPen(muted if part.role == "stage" else ink)
        painter.drawText(QRectF(x, top + name_h + GATE_HEIGHT + SYMBOL_GAP, w, caption_h),
                         Qt.AlignmentFlag.AlignCenter, part.caption)

"""The Optimize scatter: a pyqtgraph plot with a hover card, a key beside it and
two-way selection.

The widget draws a `Scene`, a plain description the tab builds from its
candidates: positions, colours, sizes, keys and marks. It knows nothing about
routes or metrics, so the tab owns what a dot means and this module owns how it
looks and how the pointer reaches it.

OpenGL stays off: the GUI runs on virtual machines with no graphics card, and
pyqtgraph's QPainter path needs nothing beyond what Qt already loads.
"""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np
import pyqtgraph as pg
from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from pyqtgraph.graphicsItems.ScatterPlotItem import Symbols as PG_SYMBOLS

from longhaul.gui.desktop import is_remote_display
from longhaul.gui.theme import THEMES, current_theme

DOT_PX = 8.0  # every dot's diameter when nothing sets the size
DOT_MIN_PX = 5.0  # the smallest sized dot, so a tiny design stays visible
DOT_MAX_PX = 18.0  # the largest sized dot, for the biggest value drawn
RING_PAD_PX = 9.0  # the selection ring is this much wider than its dot
STAR_PAD_PX = 13.0  # ...and the best design's star this much
HOVER_ENTER_PX = 10.0  # pointer within this of a dot centre shows its design
HOVER_EXIT_PX = 18.0  # ...and stays shown until the pointer leaves this radius
CARD_OFFSET_PX = 14  # the hover card sits this far from its dot
FIT_HEADROOM = 0.05  # fit leaves this much of the span above and right of the data
KEY_WIDTH = 168  # the key column beside the plot
# Vivid plasma-style ramp (cobalt -> violet -> magenta -> orange -> gold)
# so min-to-max reads with strong hue and luminance contrast against BASE and
# never blends into the Pareto front or best-design star. The default-theme
# alias stays for callers; painting reads current_theme().heat_stops.
HEAT_STOPS = THEMES["longhaul"].heat_stops
HEAT_LEVELS = 64  # heat colours are quantized so a large run shares brushes
SYMBOL_SHAPES: tuple[str, ...] = ("o", "t1", "s", "d", "x", "+")  # circle, triangle, square, diamond, X, +/other
LABELLED, UNLABELLED = 1.0, None  # a tick level's spacing tells _Axis to label it
LOG_STEP_MIN_PX = 40.0  # a decade shorter than this gets no 2..9 lines
LOG_MIN_TICKS = 3  # a zoom showing fewer lines than this counts in round steps
PLAIN_TICKS = 5  # about how many round steps such a zoom gets
PLAIN_DECADES = (-2, 5)  # an axis whose decades all lie in 0.01..100000 reads plainly
TICK_SLACK = 1e-9  # a log10 round trip must not drop or add an end tick or decade
SUPERSCRIPT = str.maketrans("-0123456789", "\u207b\u2070\u00b9\u00b2\u00b3\u2074\u2075"
                            "\u2076\u2077\u2078\u2079")
NO_LIMIT = -1e307  # pyqtgraph's own "no floor"; None breaks its log-axis clamp

NAVIGATION_HELP = ("Scroll zoom, drag pan\nRight-drag: zoom box\n"
                   "Double-click or F: fit\nClick a dot: its row")


# -- the scene ------------------------------------------------------------------


@dataclass(frozen=True)
class HeatKey:
    """A continuous colour scale from `low` to `high`."""

    title: str
    low: float
    high: float
    integer: bool = False


@dataclass(frozen=True)
class CategoryKey:
    """One colour per category, in legend order."""

    title: str
    entries: tuple[tuple[str, str], ...]  # (label, colour)


@dataclass(frozen=True)
class SizeKey:
    """Reference dots for the size encoding."""

    title: str
    entries: tuple[tuple[str, float], ...]  # (value text, diameter px)


@dataclass(frozen=True)
class SymbolKey:
    """One marker shape per category (or overflow 'other'), in legend order."""

    title: str
    entries: tuple[tuple[str, str], ...]  # (label, pyqtgraph symbol)


@dataclass(frozen=True)
class Scene:
    """Everything one drawing shows. Each per-point tuple has one entry per dot,
    in the same order; `keys` identify a dot across scenes (for selection and a
    hover that survives a redraw), `items` are what clicks and hovers report."""

    items: tuple = ()
    keys: tuple = ()
    xs: tuple[float, ...] = ()
    ys: tuple[float, ...] = ()
    colours: tuple[str, ...] = ()
    sizes: tuple[float, ...] = ()  # diameters, px
    symbols: tuple[str, ...] = ()
    x_label: str = ""
    y_label: str = ""
    log_x: bool = False
    log_y: bool = False
    x_categories: tuple[str, ...] = ()
    y_categories: tuple[str, ...] = ()
    reverse_x: bool = False
    reverse_y: bool = False
    colour_key: HeatKey | CategoryKey | None = None
    size_key: SizeKey | None = None
    symbol_key: SymbolKey | None = None
    best: int | None = None  # index of the best design, when it is drawn
    front: tuple[int, ...] = ()  # indices on the plotted pair's front, by x
    hidden: int = 0  # dots left out because a log axis cannot show them
    message: str = ""  # shown when there is nothing to draw


# -- encodings ------------------------------------------------------------------


def _hex(colour: QColor) -> str:
    return colour.name(QColor.NameFormat.HexRgb)


def _mix(a: str, b: str, t: float) -> str:
    """`a` moved a fraction `t` of the way to `b`."""
    ca, cb = QColor(a), QColor(b)
    return _hex(QColor(round(ca.red() + (cb.red() - ca.red()) * t),
                       round(ca.green() + (cb.green() - ca.green()) * t),
                       round(ca.blue() + (cb.blue() - ca.blue()) * t)))


def heat_colour(fraction: float, stops: Sequence[str] | None = None) -> str:
    """The heat scale at `fraction` (0..1), quantized to HEAT_LEVELS steps."""
    stops = current_theme().heat_stops if stops is None else stops
    t = round(min(1.0, max(0.0, fraction)) * (HEAT_LEVELS - 1)) / (HEAT_LEVELS - 1)
    span = t * (len(stops) - 1)
    i = min(int(span), len(stops) - 2)
    return _mix(stops[i], stops[i + 1], span - i)


def heat_colours(values: Sequence[float | None], low: float, high: float,
                 missing: str | None = None) -> list[str]:
    """One heat colour per value over [low, high]; a missing value is `missing`."""
    theme = current_theme()
    if missing is None:
        missing = theme.plot.muted
    stops = theme.heat_stops
    span = high - low
    return [missing if value is None or not math.isfinite(value)
            else heat_colour(0.5 if span == 0 else (value - low) / span, stops)
            for value in values]


def category_colours(categories: Sequence, series: Sequence[str] | None = None,
                     toward: str | None = None) -> dict:
    """One colour per category from the plot palette. Past the palette the colours
    repeat lighter, toward the ink, so they stay visible on the dark surface."""
    plot = current_theme().plot
    if series is None:
        series = plot.series
    if toward is None:
        toward = plot.ink
    out = {}
    for i, category in enumerate(categories):
        colour = series[i % len(series)]
        rounds = i // len(series)
        out[category] = _mix(colour, toward, 1 - 0.6 ** rounds) if rounds else colour
    return out


def category_symbols(
    categories: Sequence[str],
) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    """Map ordered categories to marker shapes, grouping overflow past 5 into '+'."""
    items = list(categories)
    if not items:
        return {}, ()
    if len(items) <= len(SYMBOL_SHAPES):
        mapping = {cat: SYMBOL_SHAPES[i] for i, cat in enumerate(items)}
        entries = tuple((cat or "(none)", SYMBOL_SHAPES[i]) for i, cat in enumerate(items))
        return mapping, entries
    head = items[:5]
    tail = items[5:]
    mapping = {cat: SYMBOL_SHAPES[i] for i, cat in enumerate(head)}
    for cat in tail:
        mapping[cat] = SYMBOL_SHAPES[5]
    entries = tuple((cat or "(none)", SYMBOL_SHAPES[i]) for i, cat in enumerate(head)) + (
        (f"other ({len(tail)} more)", SYMBOL_SHAPES[5]),
    )
    return mapping, entries


def dot_diameters(values: Sequence[float | None]) -> list[float]:
    """Dot diameters whose areas are proportional to `values`: the largest value
    drawn is DOT_MAX_PX across, and no dot is smaller than DOT_MIN_PX. A missing
    or non-positive value gets the smallest dot."""
    largest = max((v for v in values if v is not None and v > 0), default=0.0)
    return [dot_diameter(v, largest) for v in values]


def dot_diameter(value: float | None, largest: float) -> float:
    if value is None or value <= 0 or largest <= 0:
        return DOT_MIN_PX
    return max(DOT_MIN_PX, DOT_MAX_PX * math.sqrt(value / largest))


def size_key(title: str, values: Sequence[float | None]) -> SizeKey | None:
    """Three reference dots: the largest, the middle and the smallest value drawn."""
    present = sorted(v for v in values if v is not None and v > 0)
    if not present:
        return None
    largest = present[-1]
    picks = []
    for value in (largest, present[len(present) // 2], present[0]):
        if value not in picks:
            picks.append(value)
    return SizeKey(title, tuple((f"{v:.4g}", dot_diameter(v, largest)) for v in picks))


def front_indices(xs: Sequence[float], ys: Sequence[float]) -> tuple[int, ...]:
    """The points no other point beats on both axes (lower is better on each),
    ordered left to right. Equal points are on the front together."""
    order = sorted(range(len(xs)), key=lambda i: (xs[i], ys[i]))
    front: list[int] = []
    best_y = math.inf
    for i in order:
        if ys[i] < best_y:
            front.append(i)
            best_y = ys[i]
        elif front and ys[i] == best_y and xs[i] == xs[front[-1]]:
            front.append(i)  # a duplicate of the last front point
    return tuple(front)


def front_steps(xs: Sequence[float], ys: Sequence[float]) -> tuple[list, list]:
    """The staircase through front points (already ordered by x): each step runs
    right at the previous point's height, then down to the next point."""
    sx, sy = [], []
    for i, (x, y) in enumerate(zip(xs, ys, strict=True)):
        if i:
            sx.append(x)
            sy.append(sy[-1])
        sx.append(x)
        sy.append(y)
    return sx, sy


def log_ticks(lo: float, hi: float,
              pixels: float = 0.0) -> list[tuple[float | None, list[float]]]:
    """pyqtgraph tick levels (major, minor) for a log axis showing lo..hi in decades
    (log10 units) over `pixels`, drawn like log paper: a labelled line at each power
    of ten and fainter unlabelled lines at 2 to 9 times it, left out where a decade
    is shorter than LOG_STEP_MIN_PX. A zoom showing fewer than two decades labels
    the 2 to 9 lines too, and one holding fewer than LOG_MIN_TICKS lines at all
    counts in round steps (3.5, 4, 4.5), as any axis reads close up."""
    if not hi > lo:
        return [(LABELLED, []), (UNLABELLED, [])]
    slack = TICK_SLACK * max(1.0, abs(lo), abs(hi))

    def at(mantissas) -> list[float]:
        return [d + math.log10(m) for d in range(math.floor(lo), math.ceil(hi) + 1)
                for m in mantissas if lo - slack <= d + math.log10(m) <= hi + slack]

    decades, steps = at((1,)), at(range(2, 10))
    if len(decades) >= 2:
        crowded = bool(pixels) and pixels / (hi - lo) < LOG_STEP_MIN_PX
        return [(LABELLED, decades), (UNLABELLED, [] if crowded else steps)]
    if len(decades) + len(steps) >= LOG_MIN_TICKS:
        return [(LABELLED, decades), (LABELLED, steps)]
    plain = [math.log10(v) for v in plain_ticks(10.0 ** lo, 10.0 ** hi)]
    return [(LABELLED, [v for v in plain if lo - slack <= v <= hi + slack]),
            (UNLABELLED, [])]


def plain_decades(lo: float, hi: float) -> bool:
    """Whether a log axis showing lo..hi (decades) labels in plain numbers (0.01,
    100, 100000) rather than powers of ten: one style for the whole axis."""
    return (math.ceil(lo - TICK_SLACK) >= PLAIN_DECADES[0]
            and math.floor(hi + TICK_SLACK) <= PLAIN_DECADES[1])


def log_tick_label(value: float, plain: bool) -> str:
    """A log axis label: 200 or 0.05 when `plain`, else 10\u2076 or 2\u00d710\u2076."""
    if plain:
        return f"{value:g}"
    exponent = math.floor(math.log10(value))
    mantissa = f"{value / 10 ** exponent:.4g}"
    if mantissa == "10":
        exponent, mantissa = exponent + 1, "1"
    power = "10" + str(exponent).translate(SUPERSCRIPT)
    return power if mantissa == "1" else f"{mantissa}\u00d7{power}"


def plain_ticks(low: float, high: float) -> list[float]:
    """Round multiples of a 1, 2 or 5 step, about PLAIN_TICKS of them, from low to
    high (both positive)."""
    if not high > low > 0:
        return []
    rough = (high - low) / PLAIN_TICKS
    magnitude = 10.0 ** math.floor(math.log10(rough))
    step = next(m * magnitude for m in (1, 2, 5, 10) if m * magnitude >= rough)
    first = max(1, math.ceil(low / step - TICK_SLACK))
    return [k * step for k in range(first, math.floor(high / step + TICK_SLACK) + 1)]


# -- the plot -------------------------------------------------------------------


class _ViewBox(pg.ViewBox):
    """pyqtgraph's view, except a right drag draws a zoom box rather than scaling.

    The wheel zooms about the pointer and a left or middle drag pans, as before."""

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() != Qt.MouseButton.RightButton or axis is not None:
            super().mouseDragEvent(ev, axis)
            return
        ev.accept()
        start = ev.buttonDownPos(Qt.MouseButton.RightButton)
        if not ev.isFinish():
            self.updateScaleBox(start, ev.pos())
            return
        self.rbScaleBox.hide()
        rect = self.childGroup.mapRectFromParent(QRectF(start, ev.pos())).normalized()
        if rect.width() > 0 and rect.height() > 0:
            self.showAxRect(rect, padding=0)

    def mouseClickEvent(self, ev):
        ev.ignore()  # no context menu; clicks belong to the scatter


class _Axis(pg.AxisItem):
    """pyqtgraph's axis with its log mode finished: lines at the decades and at 2 to
    9 between them as before, but only the decades labelled (pyqtgraph labels every
    line, 2\u00b710\u00b2 3\u00b710\u00b2..., and they collide), and a zoom inside one
    decade still marked rather than blank. See log_ticks."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._blank = False
        self._categories: tuple[str, ...] = ()

    def set_blank(self, blank: bool) -> None:
        if self._blank != blank:
            self._blank = blank
            self.picture = None
            self.update()

    def set_categories(self, categories: Sequence[str]) -> None:
        cats = tuple(categories)
        if self._categories != cats:
            self._categories = cats
            self.picture = None
            self.update()

    def tickValues(self, minVal, maxVal, size):
        if self._blank:
            return []
        if self._categories:
            ticks = [float(i) for i in range(len(self._categories))
                     if minVal - 1e-9 <= i <= maxVal + 1e-9]
            return [(1.0, ticks)]
        return super().tickValues(minVal, maxVal, size)

    def tickStrings(self, values, scale, spacing):
        if self._categories:
            out: list[str] = []
            for v in values:
                idx = round(v)
                if 0 <= idx < len(self._categories) and abs(v - idx) < 1e-6:
                    out.append(self._categories[idx])
                else:
                    out.append("")
            return out
        return super().tickStrings(values, scale, spacing)

    def logTickValues(self, minVal, maxVal, size, stdTicks):
        if self._blank:
            return []
        return log_ticks(minVal, maxVal, size)

    def logTickStrings(self, values, scale, spacing):
        if spacing is UNLABELLED:
            return [None] * len(values)  # pyqtgraph draws the line, no text
        plain = plain_decades(*self.range)
        return [log_tick_label(10 ** v * scale, plain) for v in values]


class _Swatch(QWidget):
    """A small drawn mark for the key: a dot, symbol, ring, star, or dashed line."""

    def __init__(self, kind: str, colour: str, diameter: float = DOT_PX,
                 symbol: str = "o"):
        super().__init__()
        self.kind, self.colour, self.diameter = kind, colour, diameter
        self.symbol = symbol
        side = int(DOT_MAX_PX + 6)
        self.setFixedSize(QSize(side, max(14, int(diameter) + 4)))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        centre = QPointF(self.width() / 2, self.height() / 2)
        r = self.diameter / 2
        colour = QColor(self.colour)
        if self.kind == "dot":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colour)
            painter.drawEllipse(centre, r, r)
        elif self.kind == "symbol":
            painter.save()
            painter.translate(centre)
            painter.scale(self.diameter, self.diameter)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colour)
            painter.drawPath(PG_SYMBOLS.get(self.symbol, PG_SYMBOLS["o"]))
            painter.restore()
        elif self.kind == "ring":
            painter.setPen(QPen(colour, 2.0))
            painter.drawEllipse(centre, r, r)
        elif self.kind == "star":
            painter.setPen(QPen(colour, 1.6))
            painter.drawPath(_star_path(centre, r))
        elif self.kind == "line":
            pen = QPen(colour, 1.4, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(2, centre.y()), QPointF(self.width() - 2, centre.y()))
        painter.end()


def _star_path(centre: QPointF, radius: float) -> QPainterPath:
    path = QPainterPath()
    for k in range(10):
        r = radius if k % 2 == 0 else radius * 0.45
        angle = math.pi / 2 + k * math.pi / 5
        point = QPointF(centre.x() + r * math.cos(angle), centre.y() - r * math.sin(angle))
        if k == 0:
            path.moveTo(point)
        else:
            path.lineTo(point)
    path.closeSubpath()
    return path


class _ColourBar(QWidget):
    """A vertical heat-scale bar with its high, middle and low values."""

    BAR_W, BAR_H = 14, 132

    def __init__(self, key: HeatKey):
        super().__init__()
        self.key = key
        self.setFixedSize(QSize(KEY_WIDTH - 24, self.BAR_H + 12))

    def _ticks(self) -> list[tuple[str, float]]:
        low, high = self.key.low, self.key.high
        integer = self.key.integer or (isinstance(low, int) and isinstance(high, int))
        if low == high:
            text = str(round(low)) if integer else f"{low:.4g}"
            return [(text, 0.5)]
        if integer:
            lo, hi = round(low), round(high)
            if lo == hi:
                return [(str(lo), 0.5)]
            span = hi - lo
            count = min(span, 4)
            values: list[int] = []
            for i in range(count + 1):
                value = round(hi - span * i / count)
                if value not in values:
                    values.append(value)
            return [(str(value), (hi - value) / span) for value in values]
        return [(f"{high:.4g}", 0.0), (f"{(low + high) / 2:.4g}", 0.5),
                (f"{low:.4g}", 1.0)]

    def labels(self) -> list[str]:
        return [text for text, _frac in self._ticks()]

    def paintEvent(self, _event):
        theme = current_theme()
        stops = theme.heat_stops
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        top, x = 6, 4
        gradient = QLinearGradient(0, top + self.BAR_H, 0, top)
        for i, stop in enumerate(stops):
            gradient.setColorAt(i / (len(stops) - 1), QColor(stop))
        painter.setPen(QPen(QColor(theme.border), 1))
        painter.setBrush(gradient)
        painter.drawRect(QRectF(x, top, self.BAR_W, self.BAR_H))
        painter.setPen(QColor(theme.plot.ink))
        font = QFont(painter.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        for text, frac in self._ticks():
            y = top + frac * self.BAR_H
            painter.drawLine(QPointF(x + self.BAR_W, y), QPointF(x + self.BAR_W + 4, y))
            painter.drawText(QPointF(x + self.BAR_W + 8, y + metrics.ascent() / 2 - 1), text)
        painter.end()


class _KeyPanel(QScrollArea):
    """The column beside the plot: what colour, size and the marks mean, and how to
    move around. It never covers the data, and it scrolls when it is long."""

    def __init__(self):
        super().__init__()
        self.setFixedWidth(KEY_WIDTH)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._body = QWidget()
        self._layout = QVBoxLayout(self._body)
        self._layout.setContentsMargins(6, 2, 4, 2)
        self._layout.setSpacing(2)
        self.setWidget(self._body)
        self.help = QLabel(NAVIGATION_HELP)
        self.help.setStyleSheet(
            f"color: {current_theme().plot.muted}; font-size: 8pt;")
        self._texts: list[str] = []
        self._dynamic: list[QWidget] = []
        self._signature: tuple | None = None  # what the shown key displays
        self._layout.addStretch(1)
        self._layout.addWidget(self.help)

    def texts(self) -> list[str]:
        """Every text the key shows above the navigation help, in order."""
        return list(self._texts)

    def show_scene(self, scene: Scene) -> None:
        # A live refresh arrives many times with the same key: only the
        # keys, the marks' presence and the hidden count decide what is
        # drawn, so an unchanged signature keeps the existing widgets.
        signature = (scene.colour_key, scene.size_key, scene.symbol_key,
                     bool(scene.items), scene.best is not None, bool(scene.front),
                     scene.hidden)
        if signature == self._signature:
            return
        self._signature = signature
        for widget in self._dynamic:
            # Hide and detach now: deleteLater alone leaves the old key painted
            # under the new one until the event loop gets round to it.
            self._layout.removeWidget(widget)
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        self._dynamic, self._texts = [], []
        theme = current_theme()
        plot = theme.plot
        at = 0

        def add(widget: QWidget) -> None:
            nonlocal at
            self._layout.insertWidget(at, widget)
            self._dynamic.append(widget)
            at += 1

        def title(text: str) -> None:
            label = QLabel(text)
            label.setWordWrap(True)
            label.setStyleSheet(
                f"color: {theme.heading}; font-weight: bold; font-size: 8pt; padding-top: 4px;"
            )
            self._texts.append(text)
            add(label)

        def row(swatch: QWidget, text: str) -> None:
            line = QWidget()
            layout = QHBoxLayout(line)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(4)
            layout.addWidget(swatch)
            label = QLabel(text)
            label.setStyleSheet("font-size: 8pt;")
            layout.addWidget(label, 1)
            self._texts.append(text)
            add(line)

        key = scene.colour_key
        if isinstance(key, CategoryKey):
            title(key.title)
            for label, colour in key.entries:
                row(_Swatch("dot", colour), label)
        elif isinstance(key, HeatKey):
            title(key.title)
            bar = _ColourBar(key)
            self._texts.extend(bar.labels())
            add(bar)
        if scene.size_key is not None:
            title(f"Size: {scene.size_key.title}")
            for text, diameter in scene.size_key.entries:
                row(_Swatch("dot", plot.muted, diameter), text)
        if scene.symbol_key is not None:
            title(f"Symbol: {scene.symbol_key.title}")
            for label, sym in scene.symbol_key.entries:
                row(_Swatch("symbol", plot.ink, 10.0, symbol=sym), label)
        if scene.items:
            title("Marks")
            row(_Swatch("ring", plot.ink, 12), "selected row")
            if scene.best is not None:
                row(_Swatch("star", theme.scatter_best, 14), "best design")
            if scene.front:
                row(_Swatch("line", theme.scatter_front), "front of these two axes")
        if scene.hidden:
            if scene.hidden == 1:
                text = "1 point at or below zero is not on the log axis."
            else:
                text = f"{scene.hidden} points at or below zero are not on the log axis."
            note = QLabel(text)
            note.setWordWrap(True)
            note.setStyleSheet(f"color: {plot.muted}; font-size: 8pt;")
            self._texts.append(note.text())
            add(note)


class _HoverCard(QLabel):
    """A floating card beside the hovered dot. It is its own tool window, so it
    never joins a layout, never moves the plot and is never clipped by it."""

    def __init__(self, parent: QWidget):
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setTextFormat(Qt.TextFormat.RichText)
        theme = current_theme()
        self.setStyleSheet(
            f"QLabel {{ background: {theme.control}; color: {theme.plot.ink};"
            f" border: 1px solid {theme.border}; border-radius: 4px; padding: 6px 8px; }}")
        self.hide()

    def show_beside(self, html: str, anchor: QPoint) -> None:
        """Show `html` beside the global point `anchor`, flipped to stay on screen."""
        self.setText(html)
        self.adjustSize()
        screen = QApplication.screenAt(anchor) or self.screen()
        area = screen.availableGeometry() if screen is not None else None
        x = anchor.x() + CARD_OFFSET_PX
        y = anchor.y() + CARD_OFFSET_PX
        if area is not None:
            if x + self.width() > area.right():
                x = anchor.x() - CARD_OFFSET_PX - self.width()
            if y + self.height() > area.bottom():
                y = anchor.y() - CARD_OFFSET_PX - self.height()
            x = max(area.left(), x)
            y = max(area.top(), y)
        self.move(x, y)
        self.show()


class ScatterView(QWidget):
    """The plot and its key. Feed it scenes; it reports the item a click lands on.

    `hover_html(item)` gives the card text for a hovered dot."""

    pointClicked = pyqtSignal(object)

    def __init__(self, hover_html: Callable[[object], str] | None = None,
                 parent: QWidget | None = None):
        super().__init__(parent)
        pg.setConfigOptions(useOpenGL=False, antialias=not is_remote_display())
        self.hover_html = hover_html or (lambda item: str(item))
        self.scene = Scene()
        self._xs = np.zeros(0)  # view coordinates (log10 on a log axis)
        self._ys = np.zeros(0)
        self._view_key = None  # the axes a user view belongs to
        self._user_view = False  # the user zoomed or panned; a redraw keeps it
        self._fit = ((0.0, 1.0), (0.0, 1.0))
        self._shown_labels: dict[str, str | None] = {"bottom": None, "left": None}
        self._log_modes = {"bottom": False, "left": False}
        self._shown_empty: bool | None = None
        self._hovered: int | None = None
        self._selected: int | None = None
        self._pressed = False  # a button is down on the plot: no hover while dragging

        self.vb = _ViewBox()
        self.vb.setMenuEnabled(False)
        self.vb.disableAutoRange()
        theme = current_theme()
        style = theme.plot
        self.vb.rbScaleBox.setPen(pg.mkPen(theme.scatter_front, width=1))
        self.vb.rbScaleBox.setBrush(pg.mkBrush(QColor(theme.scatter_front).red(),
                                               QColor(theme.scatter_front).green(),
                                               QColor(theme.scatter_front).blue(), 40))
        self.vb.sigRangeChangedManually.connect(self._on_manual_range)
        self.plot = pg.PlotWidget(viewBox=self.vb, enableMenu=False,
                                  background=style.surface,
                                  axisItems={"left": _Axis("left"),
                                             "bottom": _Axis("bottom")})
        self.plot.setMinimumHeight(220)
        self.plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.plot.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.plot_item = self.plot.getPlotItem()
        self.plot_item.hideButtons()
        self.plot_item.setMenuEnabled(False)
        tick_font = QFont(self.font())
        tick_font.setPointSizeF(max(7.0, tick_font.pointSizeF() - 1))
        for name in ("left", "bottom"):
            axis = self.plot_item.getAxis(name)
            axis.setPen(pg.mkPen(style.grid))
            axis.setTextPen(pg.mkPen(style.ink))
            axis.enableAutoSIPrefix(False)
            # Major and minor ticks; the finest level crowds a small plot.
            axis.setStyle(tickFont=tick_font, maxTickLevel=1)
        self.plot_item.showGrid(x=True, y=True, alpha=1.0)
        self._empty_grid_lines = []
        for k in range(8):
            line = pg.InfiniteLine(
                angle=90 if k < 4 else 0, movable=False,
                pen=pg.mkPen(style.grid, width=1))
            line.setZValue(-10)
            line.hide()
            self.plot_item.addItem(line)
            self._empty_grid_lines.append((k < 4, line))

        self._front = pg.PlotCurveItem(
            pen=pg.mkPen(theme.scatter_front, width=1.3, style=Qt.PenStyle.DashLine))
        self._front.setZValue(1)
        self._dots = pg.ScatterPlotItem(pen=None, symbol="o")
        self._dots.setZValue(2)
        self._best = pg.ScatterPlotItem(symbol="star", brush=None,
                                        pen=pg.mkPen(theme.scatter_best, width=1.8))
        self._best.setZValue(4)
        self._ring = pg.ScatterPlotItem(symbol="o", brush=None,
                                        pen=pg.mkPen(style.ink, width=2.0))
        self._ring.setZValue(5)
        self._message = pg.TextItem(color=style.muted, anchor=(0.5, 0.5))
        self._message.setZValue(10)
        for item in (self._front, self._dots, self._best, self._ring, self._message):
            self.plot_item.addItem(item)

        self.key = _KeyPanel()
        self.card = _HoverCard(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.plot, 1)
        layout.addWidget(self.key)

        # Hover reads every move from the event filter: pyqtgraph's sigMouseMoved
        # drops moves under 10 ms apart, which can lose the one the pointer stops on.
        self.plot.scene().sigMouseClicked.connect(self._on_click)
        self._filter = _PlotEvents(self)
        self.plot.installEventFilter(self._filter)
        self.plot.viewport().installEventFilter(self._filter)
        self.set_scene(Scene(message="no feasible candidate yet"))

    # -- drawing -------------------------------------------------------------------

    def set_scene(self, scene: Scene) -> None:
        """Draw `scene`. A user zoom survives unless the axes changed; the hover and
        the selection follow their designs by key when those are still drawn."""
        hovered_key = self._key_of(self._hovered)
        selected_key = self._key_of(self._selected)
        self.scene = scene
        log_x = scene.log_x and not scene.x_categories
        log_y = scene.log_y and not scene.y_categories
        self._xs = self._to_view(scene.xs, log_x)
        self._ys = self._to_view(scene.ys, log_y)
        view_key = (
            scene.x_label, scene.y_label, log_x, log_y,
            scene.x_categories, scene.y_categories,
        )
        if view_key != self._view_key:
            self._user_view = False
            self._view_key = view_key
        label_style = {"color": current_theme().plot.ink, "font-size": "9pt"}
        labels = {"bottom": scene.x_label if scene.items else "",
                  "left": scene.y_label if scene.items else ""}
        for name in ("bottom", "left"):
            label = labels[name]
            if self._shown_labels[name] != label:
                self.plot_item.setLabel(name, label, **label_style)
                self._shown_labels[name] = label

        brushes = _brushes(scene.colours)
        symbols = (
            list(scene.symbols)
            if len(scene.symbols) == len(self._xs) and len(self._xs) > 0
            else "o"
        )
        self._dots.setData(x=self._xs, y=self._ys, size=list(scene.sizes) or DOT_PX,
                           brush=brushes, pen=None, symbol=symbols,
                           data=list(range(len(scene.items))))
        if scene.front:
            fx, fy = front_steps([self._xs[i] for i in scene.front],
                                 [self._ys[i] for i in scene.front])
            self._front.setData(fx, fy)
        else:
            self._front.setData([], [])
        if scene.best is not None:
            b = scene.best
            self._best.setData(x=[self._xs[b]], y=[self._ys[b]],
                               size=[scene.sizes[b] + STAR_PAD_PX])
        else:
            self._best.setData(x=[], y=[])
        # Log mode goes off before the range and on after it. pyqtgraph caps a log
        # axis at 10^308, so a linear range set while it is still log is cut to
        # 308; and an axis turned log before its range would be asked to label
        # a linear range's ticks, 10 to the power of thousands.
        axes = (("bottom", self.plot_item.getAxis("bottom"), log_x, scene.x_categories),
                ("left", self.plot_item.getAxis("left"), log_y, scene.y_categories))
        for name, axis, log, cats in axes:
            if isinstance(axis, _Axis):
                axis.set_categories(cats)
            if not log and self._log_modes[name]:
                axis.setLogMode(False)
                self._log_modes[name] = False
        self.vb.invertX(scene.reverse_x)
        self.vb.invertY(scene.reverse_y)
        self._fit = self._fit_range()
        self._apply_limits()
        if not self._user_view:
            self._show(self._fit)
        for name, axis, log, _cats in axes:
            if log and not self._log_modes[name]:
                axis.setLogMode(True)
                self._log_modes[name] = True
        empty = not bool(scene.items)
        if empty != self._shown_empty:
            for name in ("left", "bottom"):
                axis = self.plot_item.getAxis(name)
                if isinstance(axis, _Axis):
                    axis.set_blank(empty)
                axis.setStyle(showValues=not empty)
                if empty:
                    axis.hide()
                else:
                    axis.show()
            self.plot_item.showGrid(x=not empty, y=not empty, alpha=1.0)
            self._shown_empty = empty
            for k, (vertical, line) in enumerate(self._empty_grid_lines):
                if empty:
                    frac = (k % 4 + 1) / 5
                    (x0, x1), (y0, y1) = self._fit
                    line.setPos((x0 + (x1 - x0) * frac) if vertical
                                else (y0 + (y1 - y0) * frac))
                line.setVisible(empty)
        if empty:
            self._message.setText(scene.message)
            (x0, x1), (y0, y1) = self._fit
            self._message.setPos((x0 + x1) / 2, (y0 + y1) / 2)
        else:
            self._message.setText("")
        self.key.show_scene(scene)
        self._selected = self._index_of(selected_key)
        self._draw_ring()
        self._hovered = None
        index = self._index_of(hovered_key)
        if index is not None and self.card.isVisible():
            self._set_hovered(index)
        else:
            self._hide_card()

    @staticmethod
    def _to_view(values: Sequence[float], log: bool) -> np.ndarray:
        array = np.asarray(values, dtype=float)
        if log:
            with np.errstate(divide="ignore", invalid="ignore"):
                array = np.log10(array)
        return array

    def _key_of(self, index: int | None):
        if index is None or not 0 <= index < len(self.scene.keys):
            return None
        return self.scene.keys[index]

    def _index_of(self, key) -> int | None:
        if key is None:
            return None
        for i, k in enumerate(self.scene.keys):
            if k == key:
                return i
        return None

    # -- the view range --------------------------------------------------------------

    def _fit_range(self):
        """Every point: zero-based on a linear axis with headroom above and right,
        whole decades with a margin on a log axis, or -0.5..N-0.5 for categories."""
        x_range = (
            (-0.5, max(0.5, len(self.scene.x_categories) - 0.5))
            if self.scene.x_categories
            else _fit_axis(self._xs, self.scene.log_x)
        )
        y_range = (
            (-0.5, max(0.5, len(self.scene.y_categories) - 0.5))
            if self.scene.y_categories
            else _fit_axis(self._ys, self.scene.log_y)
        )
        return x_range, y_range

    def _apply_limits(self) -> None:
        """A linear axis never shows below its fitted floor; a log axis has no floor."""
        (fx, _), (fy, _) = self._fit
        log_x = self.scene.log_x and not self.scene.x_categories
        log_y = self.scene.log_y and not self.scene.y_categories
        self.vb.setLimits(xMin=NO_LIMIT if log_x else fx,
                          yMin=NO_LIMIT if log_y else fy)

    def _show(self, view) -> None:
        (x0, x1), (y0, y1) = view
        self.vb.setRange(xRange=(x0, x1), yRange=(y0, y1), padding=0)

    def _on_manual_range(self, *_args) -> None:
        self._user_view = True
        self._hide_card()

    def fit(self) -> None:
        """Drop any zoom and show every point again."""
        self._user_view = False
        self._show(self._fit)

    def set_view(self, x_range, y_range) -> None:
        """Show a chosen view, in view coordinates, and keep it across redraws."""
        self._user_view = True
        self._show((tuple(sorted(x_range)), tuple(sorted(y_range))))

    def view_range(self) -> tuple[tuple[float, float], tuple[float, float]]:
        (x0, x1), (y0, y1) = self.vb.viewRange()
        return (x0, x1), (y0, y1)

    def fitted_range(self):
        return self._fit

    # -- selection -------------------------------------------------------------------

    def set_selected(self, key) -> None:
        """Ring the dot drawn for `key`; None, or a key not drawn, clears the ring."""
        self._selected = self._index_of(key)
        self._draw_ring()

    def selected_point(self) -> tuple[float, float] | None:
        """The (x, y) data position the ring marks, or None."""
        i = self._selected
        if i is None:
            return None
        return self.scene.xs[i], self.scene.ys[i]

    def _draw_ring(self) -> None:
        i = self._selected
        if i is None:
            self._ring.setData(x=[], y=[])
            return
        self._ring.setData(x=[self._xs[i]], y=[self._ys[i]],
                           size=[self.scene.sizes[i] + RING_PAD_PX])

    # -- the pointer -----------------------------------------------------------------

    def scene_position(self, index: int) -> QPointF:
        """Where dot `index` sits, in the plot's scene (= viewport) pixels."""
        px, py = self._pixels()
        return QPointF(float(px[index]), float(py[index]))

    def _pixels(self) -> tuple[np.ndarray, np.ndarray]:
        self.vb.childTransform()  # applies a range change still waiting for a paint
        t = self.vb.childGroup.sceneTransform()
        px = t.m11() * self._xs + t.m21() * self._ys + t.dx()
        py = t.m12() * self._xs + t.m22() * self._ys + t.dy()
        return px, py

    def _distances(self, pos: QPointF) -> np.ndarray:
        px, py = self._pixels()
        d = np.hypot(px - pos.x(), py - pos.y())
        return np.where(np.isfinite(d), d, np.inf)

    def _nearest(self, pos: QPointF) -> int | None:
        if not len(self._xs):
            return None
        d = self._distances(pos)
        i = int(np.argmin(d))
        return i if d[i] <= HOVER_ENTER_PX else None

    def _on_move(self, pos: QPointF) -> None:
        """Hover with stickiness: the nearest dot within HOVER_ENTER_PX takes over,
        and the dot already shown keeps the card until the pointer leaves
        HOVER_EXIT_PX around it or another dot is much closer, so jitter at a dot's
        edge does not flash the card in and out."""
        if self._pressed or not len(self._xs):
            self._hide_card()
            return
        if not self.vb.sceneBoundingRect().contains(pos):
            self._hide_card()
            return
        d = self._distances(pos)
        nearest = int(np.argmin(d))
        current = self._hovered
        if current is not None and d[current] > HOVER_EXIT_PX and d[nearest] > HOVER_ENTER_PX:
            self._hide_card()  # left the shown dot, and no other is close enough
            return
        if nearest == current:
            return
        if (current is not None and d[current] <= HOVER_EXIT_PX
                and d[nearest] > d[current] * 0.5):
            return
        if d[nearest] <= HOVER_ENTER_PX:
            self._set_hovered(nearest)
        else:
            self._hide_card()

    def _set_hovered(self, index: int) -> None:
        self._hovered = index
        anchor = self.plot.mapFromScene(self.scene_position(index))
        self.card.show_beside(self.hover_html(self.scene.items[index]),
                              self.plot.viewport().mapToGlobal(anchor))

    def _hide_card(self) -> None:
        self._hovered = None
        self.card.hide()

    def hovered_item(self):
        """The item whose card is showing, or None."""
        if self._hovered is None:
            return None
        return self.scene.items[self._hovered]

    def _on_click(self, ev) -> None:
        if ev.button() != Qt.MouseButton.LeftButton:
            return
        if ev.double():
            self.fit()
            return
        index = self._nearest(ev.scenePos())
        if index is not None:
            self.pointClicked.emit(self.scene.items[index])

    def hideEvent(self, event) -> None:
        self._hide_card()
        super().hideEvent(event)


class _PlotEvents(QObject):
    """Pointer moves drive the hover, leaving the plot hides the card, a held
    button suppresses it, and F fits the view."""

    def __init__(self, view: ScatterView):
        super().__init__(view)
        self.view = view

    def eventFilter(self, obj, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self.view._pressed = True
            self.view._hide_card()
        elif kind == QEvent.Type.MouseButtonRelease:
            self.view._pressed = event.buttons() != Qt.MouseButton.NoButton
        elif kind == QEvent.Type.MouseMove and obj is self.view.plot.viewport():
            self.view._on_move(self.view.plot.mapToScene(event.position().toPoint()))
        elif kind == QEvent.Type.Leave:
            self.view._hide_card()
        elif kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_F:
            self.view.fit()
            return True
        return False


def _fit_axis(values: np.ndarray, log: bool) -> tuple[float, float]:
    finite = values[np.isfinite(values)] if len(values) else values
    if not len(finite):
        return (0.0, 1.0)
    lo, hi = float(finite.min()), float(finite.max())
    if log:
        # A log axis cannot reach zero; its counterpart is whole decades, from the
        # one at or below the least value to the one at or above the most. The
        # margin keeps the end decades' labels, which pyqtgraph drops at an edge.
        bottom, top = math.floor(lo + TICK_SLACK), math.ceil(hi - TICK_SLACK)
        if top == bottom:
            bottom, top = bottom - 1, top + 1
        margin = FIT_HEADROOM * (top - bottom)
        return (bottom - margin, top + margin)
    floor = min(0.0, lo)
    top = hi + FIT_HEADROOM * (hi - floor)
    return (floor, top if top > floor else floor + 1.0)


_BRUSHES: dict[str, object] = {}


def _brushes(colours: Sequence[str]) -> list:
    """One shared brush per distinct colour (90% opaque), so a large run reuses
    pyqtgraph's cached symbols rather than building one per dot."""
    out = []
    for colour in colours:
        brush = _BRUSHES.get(colour)
        if brush is None:
            c = QColor(colour)
            c.setAlphaF(0.9)
            brush = _BRUSHES[colour] = pg.mkBrush(c)
        out.append(brush)
    return out

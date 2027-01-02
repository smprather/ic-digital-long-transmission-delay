"""pyqtgraph-based Sweep plots, Qt legend, and enlarged dialog.

Replaces Matplotlib ``FigureCanvasQTAgg`` inside the Sweep tab while keeping
the same visual grammar (series colours/dashes, polarity-fix marker shapes,
bottom-pinned ``cannot_meet`` / ``failed`` markers, integer ``n_stages`` steps,
categorical X ticks) and adding instant zoom/pan, hover cards, and two-way
point selection synced with the Sweep results table.

OpenGL stays off (same QPainter path as ``gui.scatter``) for remote/VM hosts.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import pyqtgraph as pg
from PyQt6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
from longhaul.gui import format as gui_format
from longhaul.gui.desktop import is_remote_display
from longhaul.gui.sweep_hover import (
    HOVER_ENTER_PX,
    HOVER_EXIT_PX,
    STACK_PX,
    PlottedPoint,
    SweepHoverCard,
    plotted_points,
    sweep_hover_html,
)
from longhaul.gui.theme import current_theme
from longhaul.sweep import PointResult, SweepPlan, curve_label
from longhaul.sweep_plot import (
    MIN_PLOT_WIDTH,
    PlotStyle,
    _all_values,
    _curve_points,
    _fix_key,
    _value,
    _y_scale,
    curve_style,
    x_axis_label,
    x_position,
)
from longhaul.sweep_spec import NUMERIC, HoverSpec

pg.setConfigOptions(useOpenGL=False, antialias=True)

_LINE_WIDTH = 1.8
_MARKER_PX = 8.0
_SELECT_RING_PX = 16.0
_CLICK_DRAG_PX = 6.0
_BOTTOM_PIN_FRAC = 0.03
_FIX_PG_SYMBOL = {"none": "o", "even": "s", "restorer": "t1"}
_QT_DASH = {
    "-": Qt.PenStyle.SolidLine,
    "--": Qt.PenStyle.DashLine,
    ":": Qt.PenStyle.DotLine,
    "-.": Qt.PenStyle.DashDotLine,
}


def point_key(pr: PointResult) -> tuple:
    """Stable identity key matching a point across Sweep plots and table."""
    return (pr.point.curve, pr.point.x)


def _step_mid_series(xs: Sequence[float], ys: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    """Expand ``(xs, ys)`` into a Matplotlib-style ``steps-mid`` polyline.

    NaN entries break the line cleanly instead of bridging missing segments.
    """
    if len(xs) <= 1:
        return np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    out_x: list[float] = []
    out_y: list[float] = []
    for i, (x, y) in enumerate(zip(xs, ys, strict=True)):
        if i == 0:
            out_x.append(x)
            out_y.append(y)
            continue
        prev_x = xs[i - 1]
        prev_y = ys[i - 1]
        mid_x = 0.5 * (prev_x + x)
        if math.isfinite(prev_y) and math.isfinite(y):
            out_x.extend((mid_x, mid_x, x))
            out_y.extend((prev_y, y, y))
        else:
            out_x.extend((mid_x, x))
            out_y.extend((math.nan, y))
    return np.asarray(out_x, dtype=float), np.asarray(out_y, dtype=float)


class _CategoryAxis(pg.AxisItem):
    """Bottom axis showing exact category strings at integer indices."""

    def __init__(self, orientation: str = "bottom") -> None:
        super().__init__(orientation=orientation)
        self._labels: dict[int, str] = {}

    def set_categories(self, labels: Sequence[str] | None) -> None:
        self._labels = (
            {idx: str(label) for idx, label in enumerate(labels)}
            if labels is not None
            else {}
        )
        self.picture = None
        self.update()

    def tickStrings(self, values, scale, spacing):
        if not self._labels:
            return super().tickStrings(values, scale, spacing)
        out = []
        for value in values:
            rounded = round(value)
            if abs(value - rounded) < 1e-6 and rounded in self._labels:
                out.append(self._labels[rounded])
            else:
                out.append("")
        return out


class _IntegerAxis(pg.AxisItem):
    """Left axis that only labels integer ticks (for ``n_stages``)."""

    def __init__(self, orientation: str = "left") -> None:
        super().__init__(orientation=orientation)
        self._integer = False

    def set_integer(self, enabled: bool) -> None:
        self._integer = bool(enabled)
        self.picture = None
        self.update()

    def tickStrings(self, values, scale, spacing):
        if not self._integer:
            return super().tickStrings(values, scale, spacing)
        out = []
        for value in values:
            rounded = round(value)
            if abs(value - rounded) < 1e-6:
                out.append(str(int(rounded)))
            else:
                out.append("")
        return out


class _SweepViewBox(pg.ViewBox):
    """Pan on left-drag, zoom box on right-drag, double-click to fit."""

    fitRequested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__(enableMenu=False)
        self.setMouseMode(pg.ViewBox.PanMode)

    def mouseDoubleClickEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            ev.accept()
            self.fitRequested.emit()
            return
        super().mouseDoubleClickEvent(ev)


class SweepPanelPlot(QWidget):
    """One interactive pyqtgraph panel showing a single Sweep output metric."""

    pointClicked = pyqtSignal(object)  # PointResult | None

    def __init__(
        self,
        metric_name: str,
        hover_card: SweepHoverCard,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.metric_name = metric_name
        self.hover_card = hover_card
        self._plan: SweepPlan | None = None
        self._points: tuple[PointResult, ...] = ()
        self._plotted: tuple[PlottedPoint, ...] = ()
        self._hover_spec: HoverSpec = HoverSpec()
        self._plotted_metrics: tuple[str, ...] = ()
        self._selected_key: tuple | None = None
        self._hovered: tuple[int, ...] = ()
        self._remote = is_remote_display()
        self._hover_pos = QPointF()
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(50)
        self._hover_timer.timeout.connect(lambda: self._update_hover(self._hover_pos))
        self._press_pos: QPointF | None = None
        self._pin_updating = False
        self._data_bounds: tuple[float, float, float, float] | None = None
        self._is_integer = False
        self._has_data = False

        self._bottom_axis = _CategoryAxis("bottom")
        self._left_axis = _IntegerAxis("left")
        self._viewbox = _SweepViewBox()
        self._manual_view = False
        self._viewbox.sigRangeChangedManually.connect(self._mark_manual_view)
        self._viewbox.fitRequested.connect(self.fit)
        self._viewbox.sigYRangeChanged.connect(self._reposition_pinned_markers)

        self.plot = pg.PlotWidget(
            viewBox=self._viewbox,
            axisItems={"bottom": self._bottom_axis, "left": self._left_axis},
        )
        self.plot.setMouseTracking(True)
        self.plot.hideButtons()
        self.plot.showGrid(x=True, y=True, alpha=0.35)
        self.plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        viewport = self.plot.viewport()
        assert viewport is not None
        viewport.setMouseTracking(True)
        viewport.installEventFilter(self)
        self.plot.installEventFilter(self)

        self._empty_text = pg.TextItem("no data", anchor=(0.5, 0.5))
        self._empty_text.setVisible(False)
        self.plot.addItem(self._empty_text, ignoreBounds=True)

        self._selection_ring = pg.ScatterPlotItem(
            size=_SELECT_RING_PX,
            symbol="o",
            brush=pg.mkBrush(None),
            pen=pg.mkPen(current_theme().plot.accent, width=2.5),
        )
        self._selection_ring.setZValue(20)
        self.plot.addItem(self._selection_ring, ignoreBounds=True)

        self._curve_items: list = []
        self._pinned_items: list[tuple[pg.ScatterPlotItem, list[float]]] = []

        self.setMinimumSize(MIN_PLOT_WIDTH, 220)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.plot)
        self._apply_style(current_theme().plot)

    def _apply_style(self, style: PlotStyle) -> None:
        self.plot.setBackground(style.surface)
        axis_pen = pg.mkPen(style.grid, width=1.0)
        text_pen = pg.mkPen(style.ink)
        for axis in (self._bottom_axis, self._left_axis):
            axis.setPen(axis_pen)
            axis.setTextPen(text_pen)
            axis.setTickPen(axis_pen)
        self._empty_text.setColor(QColor(style.muted))
        self._selection_ring.setPen(pg.mkPen(style.accent, width=2.5))

    def set_hover_config(
        self,
        hover_spec: HoverSpec,
        plotted_metrics: Sequence[str],
    ) -> None:
        self._hover_spec = hover_spec
        self._plotted_metrics = tuple(plotted_metrics)
        if self._hovered:
            self.hide_card()

    def set_data(
        self,
        plan: SweepPlan | None,
        points: Sequence[PointResult],
        *,
        preserve_view: bool | None = None,
    ) -> None:
        """Redraw this metric panel from ``plan`` and ``points``."""
        if preserve_view is None:
            preserve_view = plan is self._plan
        if not preserve_view or plan is None:
            self._manual_view = False
        old_range = self._viewbox.viewRange() if self._manual_view else None
        self._plan = plan
        self._points = tuple(points)
        self.hide_card()

        for item in self._curve_items:
            self.plot.removeItem(item)
        self._curve_items.clear()
        self._pinned_items.clear()

        style = current_theme().plot
        self._apply_style(style)
        if plan is None:
            self._plotted = ()
            self._has_data = False
            self._data_bounds = None
            self._bottom_axis.set_categories(None)
            self._left_axis.set_integer(False)
            self._empty_text.setVisible(True)
            self._empty_text.setPos(0.5, 0.5)
            self._selection_ring.setData([], [])
            return

        output = outputs.by_name(self.metric_name)
        self._is_integer = output.kind == "integer"
        self._left_axis.set_integer(self._is_integer)
        categorical = plan.x_param not in NUMERIC
        self._bottom_axis.set_categories(
            [str(v) for v in plan.x_values] if categorical else None
        )

        all_vals = _all_values(plan, self._points, self.metric_name)
        factor, unit = _y_scale(output, all_vals)
        self._plotted = plotted_points(plan, self._points, self.metric_name, style=style)

        xs_all: list[float] = []
        ys_all: list[float] = []
        has_met = False

        for i in range(len(plan.curves)):
            color, dash = curve_style(i, style=style)
            pen = pg.mkPen(color=color, width=_LINE_WIDTH, style=_QT_DASH[dash])
            pts = _curve_points(plan, self._points, i)
            xs = [x_position(plan, p.point.x) for p in pts]
            vals = [_value(p, self.metric_name) for p in pts]
            ys = [math.nan if v is None else v * factor for v in vals]
            xs_all.extend(xs)
            ys_all.extend(y for y in ys if math.isfinite(y))

            if any(v is not None for v in vals):
                has_met = True
                if self.metric_name == "n_stages":
                    sx, sy = _step_mid_series(xs, ys)
                else:
                    sx = np.asarray(xs, dtype=float)
                    sy = np.asarray(ys, dtype=float)
                line = pg.PlotDataItem(
                    x=sx,
                    y=sy,
                    pen=pen,
                    connect="finite",
                )
                line.setZValue(2)
                self.plot.addItem(line)
                self._curve_items.append(line)

            for fix, symbol in _FIX_PG_SYMBOL.items():
                sel = [
                    (x, y)
                    for x, y, p, v in zip(xs, ys, pts, vals, strict=True)
                    if v is not None and math.isfinite(y) and _fix_key(p) == fix
                ]
                if sel:
                    mx, my = zip(*sel, strict=True)
                    scatter = pg.ScatterPlotItem(
                        x=list(mx),
                        y=list(my),
                        symbol=symbol,
                        size=_MARKER_PX,
                        brush=pg.mkBrush(color),
                        pen=pg.mkPen(style.surface, width=1.4),
                    )
                    scatter.setZValue(4)
                    self.plot.addItem(scatter)
                    self._curve_items.append(scatter)

            for status in ("cannot_meet", "failed"):
                sx = [x for x, p in zip(xs, pts, strict=True) if p.status == status]
                if not sx:
                    continue
                if status == "cannot_meet":
                    item = pg.ScatterPlotItem(
                        symbol="o",
                        size=_MARKER_PX,
                        brush=pg.mkBrush(None),
                        pen=pg.mkPen(color, width=1.6),
                    )
                else:
                    item = pg.ScatterPlotItem(
                        symbol="x",
                        size=_MARKER_PX + 1.0,
                        brush=pg.mkBrush(style.failed),
                        pen=pg.mkPen(style.failed, width=1.8),
                    )
                item.setZValue(8)
                self.plot.addItem(item, ignoreBounds=True)
                self._curve_items.append(item)
                self._pinned_items.append((item, sx))

        self._has_data = has_met

        ylabel = gui_format.unit_text(output.label)
        self.plot.setLabel("left", f"{ylabel} ({unit})" if unit else ylabel)
        self.plot.setLabel("bottom", x_axis_label(plan.x_param, plan))

        if xs_all and ys_all:
            x_min, x_max = min(xs_all), max(xs_all)
            if self._is_integer:
                y_min = float(math.floor(min(ys_all)) - 1)
                y_max = float(math.ceil(max(ys_all)) + 1)
            else:
                y_min, y_max = min(ys_all), max(ys_all)
            self._data_bounds = (x_min, x_max, y_min, y_max)
            self._empty_text.setVisible(False)
        elif xs_all:
            self._data_bounds = (min(xs_all), max(xs_all), 0.0, 1.0)
            self._empty_text.setVisible(True)
            self._empty_text.setPos(0.5 * (min(xs_all) + max(xs_all)), 0.5)
        else:
            self._data_bounds = None
            self._empty_text.setVisible(True)
            self._empty_text.setPos(0.5, 0.5)

        if old_range is not None:
            self._viewbox.setRange(
                xRange=old_range[0], yRange=old_range[1], padding=0.0
            )
        else:
            self.fit()
        self._reposition_pinned_markers()
        self._update_selection_ring()

    def _mark_manual_view(self, *_args) -> None:
        self._manual_view = True

    def fit(self) -> None:
        self._manual_view = False
        if self._data_bounds is None:
            self._viewbox.setRange(xRange=(0.0, 1.0), yRange=(0.0, 1.0), padding=0.0)
            return
        x_min, x_max, y_min, y_max = self._data_bounds
        if x_max <= x_min:
            pad_x = 0.5 if abs(x_min) < 1e-12 else abs(x_min) * 0.1
            x_range = (x_min - pad_x, x_max + pad_x)
        else:
            pad_x = (x_max - x_min) * 0.05
            x_range = (x_min - pad_x, x_max + pad_x)
        if y_max <= y_min:
            pad_y = 1.0 if self._is_integer or abs(y_min) < 1e-12 else abs(y_min) * 0.1
            y_range = (y_min - pad_y, y_max + pad_y)
        else:
            pad_y = (y_max - y_min) * 0.08
            y_range = (y_min - pad_y, y_max + pad_y)
        self._viewbox.setRange(xRange=x_range, yRange=y_range, padding=0.0)
        self._reposition_pinned_markers()

    def _pinned_y(self) -> float:
        _xr, (y_lo, y_hi) = self._viewbox.viewRange()
        span = y_hi - y_lo
        if not math.isfinite(span) or span <= 0:
            return 0.0
        return y_lo + span * _BOTTOM_PIN_FRAC

    def _reposition_pinned_markers(self, *_args) -> None:
        if self._pin_updating:
            return
        self._pin_updating = True
        try:
            y_val = self._pinned_y()
            for item, xs in self._pinned_items:
                item.setData(x=xs, y=[y_val] * len(xs))
            self._update_selection_ring()
        finally:
            self._pin_updating = False

    def set_selected_key(self, key: tuple | None) -> None:
        """Highlight the point matching ``key`` (or clear when None)."""
        self._selected_key = key
        self._update_selection_ring()

    def _update_selection_ring(self) -> None:
        if self._selected_key is None or not self._plotted:
            self._selection_ring.setData([], [])
            return
        pinned_y = self._pinned_y()
        xs: list[float] = []
        ys: list[float] = []
        for pp in self._plotted:
            if point_key(pp.point) == self._selected_key:
                xs.append(pp.x_data)
                ys.append(pinned_y if pp.y_data is None else pp.y_data)
        self._selection_ring.setData(x=xs, y=ys)

    def has_data(self) -> bool:
        return self._has_data

    def refresh_theme(self) -> None:
        if self._plan is not None:
            self.set_data(self._plan, self._points, preserve_view=True)
        else:
            self._apply_style(current_theme().plot)

    def hide_card(self) -> None:
        self._hover_timer.stop()
        self._hovered = ()
        self.hover_card.hide_if_owner(self)

    def _marker_scene_pos(self, pp: PlottedPoint) -> QPointF:
        y = self._pinned_y() if pp.y_data is None else pp.y_data
        return self._viewbox.mapViewToScene(QPointF(pp.x_data, y))

    def hit_test(self, scene_pos: QPointF, *, radius: float = HOVER_ENTER_PX) -> tuple[int, ...]:
        """Return indices of nearest ``PlottedPoint``(s) within ``radius`` px."""
        if not self._plotted:
            return ()
        cursor = self._viewbox.mapSceneToView(scene_pos)
        dx, dy = self._viewbox.viewPixelSize()
        if not (math.isfinite(dx) and math.isfinite(dy) and dx > 0 and dy > 0):
            return ()
        x, y = cursor.x(), cursor.y()
        pinned = self._pinned_y()
        best_dist = math.inf
        dists: list[tuple[int, float]] = []
        for idx, pp in enumerate(self._plotted):
            marker_y = pinned if pp.y_data is None else pp.y_data
            dist = math.hypot((pp.x_data - x) / dx, (marker_y - y) / dy)
            dists.append((idx, dist))
            best_dist = min(best_dist, dist)
        if best_dist > radius:
            return ()
        return tuple(idx for idx, dist in dists if dist <= best_dist + STACK_PX)

    def _update_hover(self, viewport_pos: QPointF) -> None:
        if self._plan is None or not self._plotted:
            self.hide_card()
            return
        scene_pos = self.plot.mapToScene(viewport_pos.toPoint())
        radius = HOVER_EXIT_PX if self._hovered else HOVER_ENTER_PX
        hits_idx = self.hit_test(scene_pos, radius=radius)
        if not hits_idx:
            self.hide_card()
            return
        if hits_idx == self._hovered and self.hover_card.isVisible():
            return
        self._hovered = hits_idx
        hits = [self._plotted[i] for i in hits_idx]
        html_text = sweep_hover_html(
            self._plan,
            self.metric_name,
            hits,
            hover_spec=self._hover_spec,
            plotted_metrics=self._plotted_metrics,
        )
        viewport = self.plot.viewport()
        assert viewport is not None
        anchor = viewport.mapToGlobal(viewport_pos.toPoint())
        self.hover_card.show_beside(html_text, anchor, owner=self)

    def eventFilter(self, obj, event):
        viewport = self.plot.viewport()
        etype = event.type()
        if obj is self.plot and etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_F:
            self.fit()
            return True
        if obj is viewport:
            if etype == QEvent.Type.Leave:
                self.hide_card()
            elif etype == QEvent.Type.MouseMove:
                if not self._remote:
                    self._update_hover(event.position())
                elif not event.buttons():
                    self._hover_pos = event.position()
                    if not self._hover_timer.isActive():
                        self._hover_timer.start()
            elif etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._press_pos = event.position()
                self.hide_card()
            elif etype == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                press = self._press_pos
                self._press_pos = None
                if press is not None:
                    delta = event.position() - press
                    if math.hypot(delta.x(), delta.y()) <= _CLICK_DRAG_PX:
                        scene_pos = self.plot.mapToScene(event.position().toPoint())
                        hits = self.hit_test(scene_pos, radius=HOVER_ENTER_PX)
                        if hits:
                            self.pointClicked.emit(self._plotted[hits[0]].point)
                        else:
                            self.pointClicked.emit(None)
        return super().eventFilter(obj, event)


class _Swatch(QWidget):
    """Tiny custom-painted line or marker swatch for ``SweepLegendWidget``."""

    def __init__(
        self,
        *,
        color: str,
        dash: str = "-",
        marker: str | None = None,
        hollow: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._color = QColor(color)
        self._dash = dash
        self._marker = marker
        self._hollow = hollow
        self.setFixedSize(QSize(26, 14))

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        mid_y = self.height() / 2.0
        if self._marker is None:
            pen = QPen(self._color, 2.0, _QT_DASH.get(self._dash, Qt.PenStyle.SolidLine))
            painter.setPen(pen)
            painter.drawLine(QPointF(2.0, mid_y), QPointF(self.width() - 2.0, mid_y))
        elif self._marker == "x":
            painter.setPen(QPen(self._color, 2.0))
            cx = self.width() / 2.0
            r = 4.0
            painter.drawLine(QPointF(cx - r, mid_y - r), QPointF(cx + r, mid_y + r))
            painter.drawLine(QPointF(cx - r, mid_y + r), QPointF(cx + r, mid_y - r))
        elif self._marker == "o":
            painter.setPen(QPen(self._color, 1.8))
            painter.setBrush(Qt.BrushStyle.NoBrush if self._hollow else self._color)
            painter.drawEllipse(QPointF(self.width() / 2.0, mid_y), 4.0, 4.0)
        elif self._marker == "s":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color)
            painter.drawRect(QRectF(self.width() / 2.0 - 4.0, mid_y - 4.0, 8.0, 8.0))
        elif self._marker == "^":
            from PyQt6.QtGui import QPolygonF

            cx = self.width() / 2.0
            poly = QPolygonF([
                QPointF(cx, mid_y - 4.5),
                QPointF(cx - 4.5, mid_y + 4.0),
                QPointF(cx + 4.5, mid_y + 4.0),
            ])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color)
            painter.drawPolygon(poly)
        painter.end()


class SweepLegendWidget(QWidget):
    """Qt legend replacing the Matplotlib legend strip above Sweep plots."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(6, 2, 6, 2)
        self._grid.setHorizontalSpacing(14)
        self._grid.setVerticalSpacing(2)
        self._items: list[QWidget] = []
        self._plan: SweepPlan | None = None
        self._points: tuple[PointResult, ...] = ()
        self.setVisible(False)

    def set_entries(self, plan: SweepPlan | None, points: Sequence[PointResult]) -> None:
        self._plan = plan
        self._points = tuple(points)
        self._rebuild()

    def refresh_theme(self) -> None:
        self._rebuild()

    def _clear(self) -> None:
        for widget in self._items:
            self._grid.removeWidget(widget)
            widget.setParent(None)
            widget.deleteLater()
        self._items.clear()

    def _rebuild(self) -> None:
        self._clear()
        plan = self._plan
        if plan is None:
            self.setVisible(False)
            return
        style = current_theme().plot
        entries: list[tuple[QWidget, str]] = []
        for i, curve in enumerate(plan.curves):
            color, dash = curve_style(i, style=style)
            entries.append((_Swatch(color=color, dash=dash), curve_label(curve)))
        statuses = {p.status for p in self._points}
        fixes = {_fix_key(p) for p in self._points if p.status == "met" and p.result is not None}
        if "cannot_meet" in statuses:
            entries.append((_Swatch(color=style.ink, marker="o", hollow=True), "cannot meet"))
        if "failed" in statuses:
            entries.append((_Swatch(color=style.failed, marker="x"), "failed"))
        if "even" in fixes:
            entries.append((_Swatch(color=style.ink, marker="s"), "even fix"))
        if "restorer" in fixes:
            entries.append((_Swatch(color=style.ink, marker="^"), "restorer fix"))
        # A lone curve needs a legend only when it has extra marker entries.
        if len(plan.curves) <= 1 and len(entries) == len(plan.curves):
            self.setVisible(False)
            return
        cols = max(1, min(4, len(entries)))
        for idx, (swatch, text) in enumerate(entries):
            cell = QWidget(self)
            row = QHBoxLayout(cell)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(5)
            swatch.setParent(cell)
            label = QLabel(text, cell)
            label.setStyleSheet(f"color: {style.ink};")
            row.addWidget(swatch)
            row.addWidget(label)
            self._grid.addWidget(cell, idx // cols, idx % cols)
            self._items.append(cell)
        self.setVisible(True)


class SweepEnlargeDialog(QDialog):
    """Non-modal enlarged view of one Sweep metric panel, synced with selection."""

    def __init__(
        self,
        metric_name: str,
        hover_card: SweepHoverCard,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.metric_name = metric_name
        output = outputs.by_name(metric_name)
        self.setWindowTitle(gui_format.output_label(output))
        self.resize(860, 560)
        self.panel = SweepPanelPlot(metric_name, hover_card, self)
        self.legend = SweepLegendWidget(self)
        layout = QVBoxLayout(self)
        layout.addWidget(self.legend)
        layout.addWidget(self.panel, 1)

    def set_data(self, plan: SweepPlan, points: Sequence[PointResult], *,
                 preserve_view: bool | None = None) -> None:
        self.legend.set_entries(plan, points)
        self.panel.set_data(plan, points, preserve_view=preserve_view)

    def set_selected_key(self, key: tuple | None) -> None:
        self.panel.set_selected_key(key)

    def refresh_theme(self) -> None:
        self.legend.refresh_theme()
        self.panel.refresh_theme()

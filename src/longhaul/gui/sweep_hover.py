"""Hover readout for Sweep matplotlib plots (grid tiles and enlarged dialogs).

Reads pixel positions directly from the axes' active transforms on pointer
movement and shows a floating click-through Qt card beside the hovered marker,
so hovering never triggers a Matplotlib redraw and stays instant during live
streaming sweeps.
"""

from __future__ import annotations

import contextlib
import html
import math
from collections.abc import Sequence
from dataclasses import dataclass

from matplotlib.transforms import blended_transform_factory
from PyQt6.QtCore import QEvent, QObject, QPoint, Qt
from PyQt6.QtWidgets import QApplication, QLabel, QWidget

from longhaul import outputs
from longhaul.gui import format as gui_format
from longhaul.gui.labels import setting_label
from longhaul.gui.theme import current_theme
from longhaul.sweep import PointResult, SweepPlan, curve_label, point_error
from longhaul.sweep_plot import (
    PlotStyle,
    _all_values,
    _curve_points,
    _value,
    _y_scale,
    curve_style,
    static_style,
    x_position,
)

HOVER_ENTER_PX = 14.0  # logical px from a marker centre to activate hover
HOVER_EXIT_PX = 22.0   # logical px to leave before dismissing the current card
STACK_PX = 3.0         # markers within this radius of the nearest hit stack together
CARD_OFFSET_PX = 14
_MAX_ERROR_CHARS = 140


@dataclass(frozen=True)
class PlottedPoint:
    """One marker drawn on a Sweep axes."""

    point: PointResult
    curve_index: int
    curve_name: str
    color: str
    x_data: float
    y_data: float | None  # None for bottom-axis cannot_meet / failed markers
    status: str


def plotted_points(
    plan: SweepPlan,
    points: Sequence[PointResult],
    metric_name: str,
    style: PlotStyle | None = None,
) -> tuple[PlottedPoint, ...]:
    """Every drawn marker for `metric_name`, in curve and x order."""
    output = outputs.by_name(metric_name)
    factor, _unit = _y_scale(output, _all_values(plan, points, metric_name))
    style = style or static_style(dark=False)
    items: list[PlottedPoint] = []
    for curve_index in range(len(plan.curves)):
        color, _dash = curve_style(curve_index, style=style)
        label = curve_label(plan.curves[curve_index])
        for pr in _curve_points(plan, points, curve_index):
            x_val = x_position(plan, pr.point.x)
            if pr.status == "met":
                raw = _value(pr, metric_name)
                if raw is None or not math.isfinite(raw):
                    continue
                items.append(PlottedPoint(
                    point=pr, curve_index=curve_index, curve_name=label,
                    color=color, x_data=x_val, y_data=raw * factor,
                    status="met",
                ))
            elif pr.status in ("cannot_meet", "failed"):
                items.append(PlottedPoint(
                    point=pr, curve_index=curve_index, curve_name=label,
                    color=style.failed if pr.status == "failed" else color,
                    x_data=x_val, y_data=None, status=pr.status,
                ))
    return tuple(items)


def format_x_value(param: str, value) -> str:
    """Human-readable sweep X value, honouring global GUI display units."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if param == "length_um":
        return gui_format.format_route_length(float(value), exact=True)
    if param == "max_tran_ns":
        return gui_format.format_limit_ns(float(value) * 1e-9)
    if param in ("width_factor", "spacing_factor", "below_scale", "above_scale"):
        return gui_format.format_multiplier(float(value))
    if param in ("supply_pin_ohms", "decap_pin_ohms"):
        return f"{float(value):g} Ω"
    if param == "vdd_boost_pct":
        v = float(value)
        return "0 %" if v == 0 else f"{v:+g} %"
    if param == "sigma":
        return f"{float(value):g} σ"
    if param in ("below_density", "above_density"):
        return f"{float(value) * 100:g} %"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _format_metric(output: outputs.Output, pr: PointResult) -> str:
    if pr.status == "met" and pr.result is not None:
        return gui_format.format_output(output, output.derive(pr.result), pr.result)
    if pr.status == "cannot_meet":
        return "cannot meet limit"
    return "failed"


def _truncate(text: str, limit: int = _MAX_ERROR_CHARS) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _secondary_rows(metric_name: str, pr: PointResult) -> list[tuple[str, str]]:
    """Compact context metrics for a single met point, omitting the plotted metric."""
    res = pr.result
    if pr.status != "met" or res is None:
        return []
    rows: list[tuple[str, str]] = []
    fix = res.polarity_fix
    if metric_name != "n_stages":
        if res.n_stages is not None:
            stage_text = f"{res.n_stages}" + (f" ({fix})" if fix else "")
            rows.append(("Stages", stage_text))
    elif fix:
        rows.append(("Polarity fix", fix))

    delay_name = "delay_late_s" if outputs.by_name("delay_late_s").derive(res) is not None else "delay_base_s"
    for name in (delay_name, "energy_cycle_j", "worst_tran_s", "ir_drop_pct", "tracks_per_bit"):
        if name == metric_name:
            continue
        out = outputs.by_name(name)
        val = out.derive(res)
        if val is None:
            continue
        rows.append((gui_format.output_label(out, res),
                     gui_format.format_output(out, val, res)))
    return rows


def sweep_hover_html(
    plan: SweepPlan,
    metric_name: str,
    hits: Sequence[PlottedPoint],
) -> str:
    """Rich HTML for one hovered marker, or several stacked at the same pixel."""
    if not hits:
        return ""
    theme = current_theme()
    muted = theme.plot.muted
    ink = theme.plot.ink
    border = theme.border
    output = outputs.by_name(metric_name)
    x_label = html.escape(setting_label(plan.x_param))
    y_label = html.escape(gui_format.output_label(output))

    def row(label: str, value: str, *, bold: bool = False) -> str:
        weight = "font-weight: 600;" if bold else ""
        return (
            f"<tr>"
            f"<td style='color:{muted}; padding-right:10px; white-space:nowrap;'>{label}</td>"
            f"<td style='color:{ink}; text-align:right; white-space:nowrap; {weight}'>{value}</td>"
            f"</tr>"
        )

    if len(hits) == 1:
        hit = hits[0]
        pr = hit.point
        parts: list[str] = []
        if len(plan.curves) > 1 or pr.point.curve:
            swatch = f"<span style='color:{hit.color};'>&#9679;</span>"
            parts.append(
                f"<div style='font-weight:600; margin-bottom:4px; white-space:nowrap;'>"
                f"{swatch} {html.escape(hit.curve_name)}</div>"
            )
        x_text = html.escape(format_x_value(plan.x_param, pr.point.x))
        y_text = html.escape(_format_metric(output, pr))
        primary = [row(x_label, x_text, bold=True), row(y_label, y_text, bold=True)]
        parts.append(
            "<table cellspacing='0' cellpadding='1' style='border-collapse:collapse;'>"
            + "".join(primary)
            + "</table>"
        )
        extra: list[tuple[str, str]] = []
        if pr.status == "met":
            extra = _secondary_rows(metric_name, pr)
        elif pr.status == "cannot_meet" and pr.result is not None:
            best_t = pr.result.best_worst_tran_s
            best_n = pr.result.best_n
            if best_t is not None:
                detail = gui_format.format_time(best_t)
                if best_n is not None:
                    detail += f" (N={best_n})"
                extra.append(("Best transition", detail))
        elif pr.status == "failed":
            err = point_error(pr)
            if err:
                extra.append(("Error", _truncate(err)))
        if extra:
            parts.append(
                f"<div style='border-top:1px solid {border}; margin:4px 0 3px 0;'></div>"
                "<table cellspacing='0' cellpadding='1' style='border-collapse:collapse;'>"
                + "".join(row(html.escape(k), html.escape(v)) for k, v in extra)
                + "</table>"
            )
        return "".join(parts)

    # Multiple curves stacked at the same pixel: show shared X header + one row per curve.
    x_text = html.escape(format_x_value(plan.x_param, hits[0].point.point.x))
    header = (
        f"<div style='font-weight:600; margin-bottom:4px; white-space:nowrap;'>"
        f"{x_label}: {x_text}"
        f"<span style='color:{muted}; font-weight:normal;'> · {y_label}</span></div>"
    )
    table_rows: list[str] = []
    for hit in sorted(hits, key=lambda h: h.curve_index):
        pr = hit.point
        swatch = f"<span style='color:{hit.color};'>&#9679;</span>"
        name = html.escape(hit.curve_name)
        val = html.escape(_format_metric(output, pr))
        if pr.status == "met" and metric_name != "n_stages" and pr.result is not None and pr.result.n_stages is not None:
            val += f" <span style='color:{muted};'>(N={pr.result.n_stages})</span>"
        table_rows.append(row(f"{swatch} {name}", val))
    return (
        header
        + "<table cellspacing='0' cellpadding='1' style='border-collapse:collapse;'>"
        + "".join(table_rows)
        + "</table>"
    )


class SweepHoverCard(QLabel):
    """Floating hover card matching Optimize's scatter card look and edge-flipping."""

    def __init__(self, parent: QWidget):
        super().__init__(
            parent,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowTransparentForInput,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setTextFormat(Qt.TextFormat.RichText)
        self._styled_theme: str | None = None
        self._owner: object | None = None
        self._apply_theme()
        self.hide()

    def _apply_theme(self) -> None:
        theme = current_theme()
        if self._styled_theme == theme.name:
            return
        self._styled_theme = theme.name
        self.setStyleSheet(
            f"QLabel {{ background: {theme.control}; color: {theme.plot.ink};"
            f" border: 1px solid {theme.border}; border-radius: 4px; padding: 6px 8px; }}"
        )

    def show_beside(
        self,
        html_text: str,
        anchor: QPoint,
        *,
        owner: object | None = None,
    ) -> None:
        """Show `html_text` beside global `anchor`, flipped to stay on screen."""
        self._owner = owner
        self._apply_theme()
        self.setText(html_text)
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

    def hide_if_owner(self, owner: object | None = None) -> None:
        if owner is None or self._owner is owner:
            self._owner = None
            self.hide()


class SweepPlotHover(QObject):
    """Attach hover readouts to one Sweep `FigureCanvasQTAgg`."""

    def __init__(self, canvas, card: SweepHoverCard, parent: QObject | None = None):
        super().__init__(parent or canvas)
        self.canvas = canvas
        self.card = card
        self._ax = None
        self._plan: SweepPlan | None = None
        self._metric_name: str = ""
        self._points: tuple[PlottedPoint, ...] = ()
        self._hovered: tuple[int, ...] = ()
        self._cids = (
            canvas.mpl_connect("motion_notify_event", self._on_motion),
            canvas.mpl_connect("figure_leave_event", self._on_leave),
            canvas.mpl_connect("button_press_event", self._on_leave),
        )
        canvas.setMouseTracking(True)
        canvas.installEventFilter(self)

    def set_data(
        self,
        ax,
        plan: SweepPlan,
        metric_name: str,
        points: Sequence[PlottedPoint],
    ) -> None:
        """Bind the freshly drawn axes and its plotted markers."""
        self._ax = ax
        self._plan = plan
        self._metric_name = metric_name
        self._points = tuple(points)
        if self._hovered:
            self.hide_card()

    def clear(self) -> None:
        self._ax = None
        self._plan = None
        self._metric_name = ""
        self._points = ()
        self.hide_card()

    def detach(self) -> None:
        self.clear()
        for cid in self._cids:
            with contextlib.suppress(RuntimeError):
                self.canvas.mpl_disconnect(cid)
        self._cids = ()
        with contextlib.suppress(RuntimeError):
            self.canvas.removeEventFilter(self)

    def hide_card(self) -> None:
        if self._hovered:
            self._hovered = ()
            self.card.hide_if_owner(self)

    def hovered_points(self) -> tuple[PlottedPoint, ...]:
        """The currently hovered plotted marker(s), if any."""
        return tuple(self._points[i] for i in self._hovered if 0 <= i < len(self._points))

    def eventFilter(self, watched, event) -> bool:
        if watched is self.canvas and event.type() in (
                QEvent.Type.Leave, QEvent.Type.Hide):
            self.hide_card()
        return False

    def _on_leave(self, _event=None) -> None:
        self.hide_card()

    def _marker_pixels(self) -> list[tuple[float, float]]:
        ax = self._ax
        if ax is None or not self._points:
            return []
        bottom = blended_transform_factory(ax.transData, ax.transAxes)
        coords: list[tuple[float, float]] = []
        for item in self._points:
            if item.y_data is None:
                px, py = bottom.transform((item.x_data, 0.0))
            else:
                px, py = ax.transData.transform((item.x_data, item.y_data))
            coords.append((float(px), float(py)))
        return coords

    def _dpr(self) -> float:
        dpr = getattr(self.canvas, "device_pixel_ratio", None)
        if callable(dpr):
            dpr = dpr()
        try:
            val = float(dpr) if dpr else 1.0
        except (TypeError, ValueError):
            val = 1.0
        return val if math.isfinite(val) and val > 0 else 1.0

    def _to_global(self, px: float, py: float) -> QPoint:
        dpr = self._dpr()
        qt_x = round(px / dpr)
        qt_y = round(self.canvas.height() - py / dpr)
        return self.canvas.mapToGlobal(QPoint(qt_x, qt_y))

    def _on_motion(self, event) -> None:
        if (event is None or event.x is None or event.y is None
                or self._ax is None or self._plan is None or not self._points):
            self.hide_card()
            return
        if getattr(event, "button", None) is not None:
            self.hide_card()
            return
        coords = self._marker_pixels()
        if not coords:
            self.hide_card()
            return
        ex, ey = float(event.x), float(event.y)
        dpr = self._dpr()
        enter = HOVER_ENTER_PX * dpr
        exit_r = HOVER_EXIT_PX * dpr
        stack_r = STACK_PX * dpr

        dists = [math.hypot(px - ex, py - ey) for px, py in coords]
        nearest = min(range(len(dists)), key=dists.__getitem__)
        nearest_d = dists[nearest]

        current = self._hovered[0] if self._hovered else None
        if current is not None and current < len(dists):
            cur_d = dists[current]
            if cur_d > exit_r and nearest_d > enter:
                self.hide_card()
                return
            if nearest == current:
                return
            if cur_d <= exit_r and nearest_d > cur_d * 0.5:
                return

        if nearest_d > enter:
            self.hide_card()
            return

        nx, ny = coords[nearest]
        stacked = tuple(
            i for i, (px, py) in enumerate(coords)
            if math.hypot(px - nx, py - ny) <= stack_r
        )
        if stacked == self._hovered and self.card.isVisible():
            return
        self._hovered = stacked
        hits = [self._points[i] for i in stacked]
        html_text = sweep_hover_html(self._plan, self._metric_name, hits)
        self.card.show_beside(html_text, self._to_global(nx, ny), owner=self)

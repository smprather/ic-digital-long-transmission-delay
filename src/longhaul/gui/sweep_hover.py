"""Hover readout and configuration dialog for Sweep matplotlib plots.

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
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
from longhaul.gui import format as gui_format
from longhaul.gui.labels import setting_label
from longhaul.gui.theme import current_theme
from longhaul.gui.widgets import CheckListWidget, SectionHeading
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
from longhaul.sweep_spec import PARAMS, HoverSpec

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


def auto_hover_fields(
    plan: SweepPlan,
    plotted_metrics: Sequence[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The Auto hover field lists: every swept parameter and all plotted metrics."""
    params = tuple(dict.fromkeys((
        plan.x_param,
        *(ax.param for ax in plan.spec.group_by),
    )))
    metrics = tuple(dict.fromkeys(plotted_metrics)) or tuple(plan.spec.outputs)
    return params, metrics


def format_x_value(param: str, value) -> str:
    """Human-readable sweep parameter value, honouring global GUI display units."""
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


def _param_value(param: str, pr: PointResult):
    """Extract the typed value of sweep parameter `param` for `pr`."""
    if param == "max_tran_ns":
        return pr.point.max_tran_ns
    if param == "sigma":
        if pr.point.sigma is not None:
            return pr.point.sigma
        if pr.result is not None and pr.result.sigma_multiplier is not None:
            return pr.result.sigma_multiplier
        return None
    val = getattr(pr.route, param, None)
    if val == "":
        return "default" if param in ("predriver", "decap_cell") else None
    return val


def _format_metric(output: outputs.Output, pr: PointResult) -> str:
    if pr.status == "met" and pr.result is not None:
        text = gui_format.format_output(output, output.derive(pr.result), pr.result)
        if output.name == "n_stages" and pr.result.polarity_fix:
            text += f" ({pr.result.polarity_fix})"
        return text
    if pr.status == "cannot_meet":
        return "cannot meet limit"
    return "failed"


def _truncate(text: str, limit: int = _MAX_ERROR_CHARS) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def sweep_hover_html(
    plan: SweepPlan,
    metric_name: str,
    hits: Sequence[PlottedPoint],
    *,
    hover_spec: HoverSpec | None = None,
    plotted_metrics: Sequence[str] = (),
) -> str:
    """Rich HTML for one hovered marker, or several stacked at the same pixel."""
    if not hits:
        return ""
    spec = hover_spec if hover_spec is not None else HoverSpec()
    if spec.auto:
        selected_params, selected_metrics = auto_hover_fields(plan, plotted_metrics)
    else:
        selected_params = spec.params
        selected_metrics = spec.metrics
        if not selected_params and not selected_metrics:
            selected_params = (plan.x_param,)
            selected_metrics = (metric_name,)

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

        primary: list[str] = []
        for param in selected_params:
            val = _param_value(param, pr)
            if val is None:
                continue
            primary.append(row(
                html.escape(setting_label(param)),
                html.escape(format_x_value(param, val)),
                bold=(param == plan.x_param),
            ))

        show_plotted_in_primary = (metric_name in selected_metrics or pr.status != "met")
        if show_plotted_in_primary:
            primary.append(row(y_label, html.escape(_format_metric(output, pr)), bold=True))

        if primary:
            parts.append(
                "<table cellspacing='0' cellpadding='1' style='border-collapse:collapse;'>"
                + "".join(primary)
                + "</table>"
            )

        extra: list[tuple[str, str]] = []
        if pr.status == "met" and pr.result is not None:
            res = pr.result
            for name in selected_metrics:
                if name == metric_name and show_plotted_in_primary:
                    continue
                out = outputs.by_name(name)
                val = out.derive(res)
                if val is None:
                    continue
                extra.append((gui_format.output_label(out, res),
                              _format_metric(out, pr)))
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
            if primary:
                parts.append(
                    f"<div style='border-top:1px solid {border}; margin:4px 0 3px 0;'></div>"
                )
            parts.append(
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
    show_stages = ("n_stages" in selected_metrics and metric_name != "n_stages")
    for hit in sorted(hits, key=lambda h: h.curve_index):
        pr = hit.point
        swatch = f"<span style='color:{hit.color};'>&#9679;</span>"
        name = html.escape(hit.curve_name)
        val = html.escape(_format_metric(output, pr))
        if (show_stages and pr.status == "met"
                and pr.result is not None and pr.result.n_stages is not None):
            val += f" <span style='color:{muted};'>(N={pr.result.n_stages})</span>"
        table_rows.append(row(f"{swatch} {name}", val))
    return (
        header
        + "<table cellspacing='0' cellpadding='1' style='border-collapse:collapse;'>"
        + "".join(table_rows)
        + "</table>"
    )


class SweepHoverDialog(QDialog):
    """Configure which parameters and metrics appear in Sweep plot hover cards."""

    def __init__(
        self,
        spec: HoverSpec,
        *,
        auto_params: Sequence[str],
        auto_metrics: Sequence[str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sweep Hover Data")
        self._auto_params = tuple(dict.fromkeys(auto_params))
        self._auto_metrics = tuple(dict.fromkeys(auto_metrics))
        self._custom_params = tuple(spec.params) if not spec.auto else self._auto_params
        self._custom_metrics = tuple(spec.metrics) if not spec.auto else self._auto_metrics
        self._syncing = False

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        top = QHBoxLayout()
        self.auto_check = QCheckBox("Auto (swept parameters and plotted metrics)")
        self.auto_check.setChecked(spec.auto)
        self.match_button = QPushButton("Match current sweep")
        self.match_button.setToolTip(
            "Check the current swept parameters and selected Metrics to Plot")
        top.addWidget(self.auto_check)
        top.addStretch(1)
        top.addWidget(self.match_button)
        layout.addLayout(top)

        columns = QHBoxLayout()
        columns.setSpacing(12)

        param_col = QVBoxLayout()
        param_col.setSpacing(4)
        param_col.addWidget(SectionHeading("Parameters"))
        self.params_list = CheckListWidget(self)
        swept_set = set(self._auto_params)
        for param in PARAMS:
            label = setting_label(param)
            if param in swept_set:
                label += " (swept)"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, param)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            self.params_list.addItem(item)
        param_col.addWidget(self.params_list, 1)

        metric_col = QVBoxLayout()
        metric_col.setSpacing(4)
        metric_col.addWidget(SectionHeading("Metrics"))
        self.metrics_list = CheckListWidget(self)
        plotted_set = set(self._auto_metrics)
        for out in outputs.REGISTRY:
            if not out.listed:
                continue
            label = gui_format.output_label(out)
            if out.name in plotted_set:
                label += " (plotted)"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, out.name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            self.metrics_list.addItem(item)
        metric_col.addWidget(self.metrics_list, 1)

        columns.addLayout(param_col, 1)
        columns.addLayout(metric_col, 1)
        layout.addLayout(columns, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.ok_button = QPushButton("OK")
        self.ok_button.setProperty("primary", True)
        self.ok_button.setDefault(True)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        layout.addLayout(buttons)

        self.auto_check.toggled.connect(self._on_auto_toggled)
        self.match_button.clicked.connect(self._match_current_sweep)
        self.params_list.itemChanged.connect(self._capture_custom)
        self.metrics_list.itemChanged.connect(self._capture_custom)
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button.clicked.connect(self.accept)

        self._apply_mode(spec.auto)
        self.resize(560, 440)

    def _set_checked(self, widget: CheckListWidget, wanted: Sequence[str]) -> None:
        wanted_set = set(wanted)
        self._syncing = True
        try:
            for i in range(widget.count()):
                item = widget.item(i)
                key = item.data(Qt.ItemDataRole.UserRole)
                item.setCheckState(
                    Qt.CheckState.Checked if key in wanted_set else Qt.CheckState.Unchecked
                )
        finally:
            self._syncing = False

    def _checked(self, widget: CheckListWidget) -> tuple[str, ...]:
        return tuple(
            widget.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(widget.count())
            if widget.item(i).checkState() == Qt.CheckState.Checked
        )

    def _capture_custom(self, *_args) -> None:
        if self._syncing or self.auto_check.isChecked():
            return
        self._custom_params = self._checked(self.params_list)
        self._custom_metrics = self._checked(self.metrics_list)

    def _apply_mode(self, auto: bool) -> None:
        self.params_list.setEnabled(not auto)
        self.metrics_list.setEnabled(not auto)
        self.match_button.setEnabled(not auto)
        if auto:
            self._set_checked(self.params_list, self._auto_params)
            self._set_checked(self.metrics_list, self._auto_metrics)
        else:
            self._set_checked(self.params_list, self._custom_params)
            self._set_checked(self.metrics_list, self._custom_metrics)

    def _on_auto_toggled(self, checked: bool) -> None:
        self._apply_mode(checked)

    def _match_current_sweep(self) -> None:
        self._custom_params = self._auto_params
        self._custom_metrics = self._auto_metrics
        self._apply_mode(False)

    def hover_spec(self) -> HoverSpec:
        if self.auto_check.isChecked():
            return HoverSpec(auto=True)
        return HoverSpec(
            auto=False,
            params=self._checked(self.params_list),
            metrics=self._checked(self.metrics_list),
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
        self._hover_spec: HoverSpec = HoverSpec()
        self._plotted_metrics: tuple[str, ...] = ()
        self._hovered: tuple[int, ...] = ()
        self._cids = (
            canvas.mpl_connect("motion_notify_event", self._on_motion),
            canvas.mpl_connect("figure_leave_event", self._on_leave),
            canvas.mpl_connect("button_press_event", self._on_leave),
        )
        canvas.setMouseTracking(True)
        canvas.installEventFilter(self)

    def set_hover_config(
        self,
        hover_spec: HoverSpec,
        plotted_metrics: Sequence[str],
    ) -> None:
        """Update hover field preferences without repainting the figure."""
        self._hover_spec = hover_spec
        self._plotted_metrics = tuple(plotted_metrics)
        if self._hovered:
            self.hide_card()

    def set_data(
        self,
        ax,
        plan: SweepPlan,
        metric_name: str,
        points: Sequence[PlottedPoint],
        *,
        hover_spec: HoverSpec | None = None,
        plotted_metrics: Sequence[str] | None = None,
    ) -> None:
        """Bind the freshly drawn axes and its plotted markers."""
        self._ax = ax
        self._plan = plan
        self._metric_name = metric_name
        self._points = tuple(points)
        if hover_spec is not None:
            self._hover_spec = hover_spec
        if plotted_metrics is not None:
            self._plotted_metrics = tuple(plotted_metrics)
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
        html_text = sweep_hover_html(
            self._plan,
            self._metric_name,
            hits,
            hover_spec=self._hover_spec,
            plotted_metrics=self._plotted_metrics,
        )
        self.card.show_beside(html_text, self._to_global(nx, ny), owner=self)

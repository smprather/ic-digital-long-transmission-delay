"""Draw a sweep: one plot per output, as matplotlib PNGs and one plotly HTML page.

The PNGs use the object-oriented matplotlib API (a Figure with an Agg canvas),
never pyplot, so importing this module leaves the global backend alone.

The same module owns the one plot style the desktop application draws every plot
with, so Solve, Sweep and Optimize cannot drift apart.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.ticker import MaxNLocator
from matplotlib.transforms import blended_transform_factory

from longhaul import outputs
from longhaul.gui import format as gui_format
from longhaul.gui.labels import setting_label
from longhaul.sweep import PointResult, SweepPlan, curve_label
from longhaul.sweep_spec import NUMERIC

PALETTE_LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17",
                 "#6a4ce2", "#ec4647")
PALETTE_DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23",
                "#9887ef", "#eb6263")
DASHES = ("-", "--", ":", "-.")
FAILED_COLOR = "#dc3c3d"
SURFACE = {False: "#ffffff", True: "#191919"}
INK = {False: "#666666", True: "#9c9c9c"}
GRID = {False: "#e7e7e7", True: "#303030"}

_FIX_MARKER = {"none": "o", "even": "s", "restorer": "^"}
_PLOTLY_DASH = {"-": "solid", "--": "dash", ":": "dot", "-.": "dashdot"}
_X_LABELS = {"length_um": "Length (µm)", "max_tran_ns": "Max transition (ns)",
             "supply_pin_ohms": "Supply R (ohm)", "vdd_boost_pct": "VDD boost (%)"}
_LINE_WIDTH = 1.5
_MARKER_SIZE = 6
# A plot narrower than this cannot show its axis labels and title, so the grid adds
# another column only while every column keeps at least this width.
MIN_PLOT_WIDTH = 300


def plot_columns(width_px: int, count: int, min_width_px: int = MIN_PLOT_WIDTH) -> int:
    """How many plot columns fit in `width_px`, never more than there are plots."""
    if count <= 0:
        return 1
    return max(1, min(count, int(width_px) // max(1, int(min_width_px))))


@dataclass(frozen=True)
class PlotStyle:
    """The colours one plot is drawn with: the figure and axes surfaces, the text and
    grid ink, and the series palette."""

    figure: str
    surface: str
    ink: str
    muted: str
    grid: str
    accent: str
    series: tuple[str, ...]
    failed: str = FAILED_COLOR
    reference: str | None = None
    trace_text: tuple[str, ...] | None = None


def static_style(dark: bool = False) -> PlotStyle:
    """The style of an exported PNG or HTML page, where no widget palette exists."""
    series = PALETTE_DARK if dark else PALETTE_LIGHT
    return PlotStyle(figure=SURFACE[dark], surface=SURFACE[dark],
                     ink=INK[dark], muted=INK[dark], grid=GRID[dark],
                     accent=PALETTE_LIGHT[0], series=series,
                     reference=INK[dark], trace_text=series)


def apply_style(fig, ax, style: PlotStyle) -> None:
    """The shared look of every plot: the theme's surfaces, ink, grid and spines."""
    fig.set_facecolor(style.figure)
    ax.set_facecolor(style.surface)
    ax.xaxis.label.set_color(style.ink)
    ax.yaxis.label.set_color(style.ink)
    ax.tick_params(colors=style.ink)
    ax.grid(True, color=style.grid, linewidth=0.8)
    ax.set_axisbelow(True)
    for side, spine in ax.spines.items():
        spine.set_color(style.grid)
        spine.set_visible(side in ("left", "bottom"))


def curve_style(index: int, dark: bool = False, *,
                style: PlotStyle | None = None) -> tuple[str, str]:
    """(colour, dash) of the index-th curve: the palette round, then the next dash."""
    palette = style.series if style is not None else (PALETTE_DARK if dark else PALETTE_LIGHT)
    return palette[index % len(palette)], DASHES[index // len(palette)]


def _x_scale_and_unit(plan: SweepPlan) -> tuple[float, str | None]:
    """Scale factor and unit symbol for `plan.x_param`, honouring global display units."""
    if plan.x_param == "length_um":
        max_um = max((abs(float(v)) for v in plan.x_values), default=0.0)
        unit, scale = gui_format.length_column_unit(max_um)
        return scale, unit
    if plan.x_param == "max_tran_ns":
        units = gui_format.current_units()
        return units.input_time_scale, units.input_time_unit
    return 1.0, None


def x_position(plan: SweepPlan, x) -> float:
    """Where `x` sits on the axis: scaled numeric value, or index when categorical."""
    if plan.x_param not in NUMERIC:
        return float(plan.x_values.index(x))
    scale, _ = _x_scale_and_unit(plan)
    return float(x) * scale


def x_axis_label(param: str, plan: SweepPlan | None = None) -> str:
    if plan is not None and param == plan.x_param:
        _scale, unit = _x_scale_and_unit(plan)
        if unit:
            return f"{setting_label(param)} ({unit})"
    if param == "length_um":
        unit = gui_format.current_units().input_length_unit
        return f"{setting_label(param)} ({unit})"
    if param == "max_tran_ns":
        unit = gui_format.current_units().input_time_unit
        return f"{setting_label(param)} ({unit})"
    return _X_LABELS.get(param, setting_label(param))


def _fix_key(pr: PointResult) -> str:
    return pr.result.polarity_fix or "none"


def _curve_points(plan: SweepPlan, points: Sequence[PointResult], index: int):
    """The drawn (not cancelled) points of one curve, left to right."""
    curve = plan.curves[index]
    mine = [p for p in points if p.point.curve == curve and p.status != "cancelled"]
    return sorted(mine, key=lambda p: x_position(plan, p.point.x))


def _value(pr: PointResult, name: str) -> float | None:
    if pr.status != "met":
        return None
    v = outputs.by_name(name).derive(pr.result)
    return None if v is None else float(v)


def _y_scale(output: outputs.Output, values: Sequence[float]) -> tuple[float, str]:
    biggest = max((abs(v) for v in values), default=0.0)
    if output.name == "delay_per_um_s":
        unit, scale = gui_format.delay_per_mm_column_unit()
        return scale, unit
    if output.name == "stage_length_um":
        unit, scale = gui_format.length_column_unit(biggest)
        return scale, unit
    if output.display is not None:
        symbol, scale = output.display
        return scale, gui_format.unit_text(symbol)
    if output.unit == "s":
        unit, scale = gui_format.time_column_unit(biggest if values else None)
        return scale, unit
    if output.unit == "um":
        return 1.0, "µm"
    if output.unit == "um2":
        return 1.0, "µm²"
    scale, unit = outputs.si_prefix(biggest, output.unit)
    return scale, gui_format.unit_text(unit)


def _all_values(plan: SweepPlan, points: Sequence[PointResult], name: str) -> list[float]:
    vals = (_value(p, name) for p in points if p.status != "cancelled")
    return [v for v in vals if v is not None]


def draw(ax, plan: SweepPlan, points: Sequence[PointResult], name: str,
         dark: bool = False, style: PlotStyle | None = None) -> None:
    output = outputs.by_name(name)
    factor, unit = _y_scale(output, _all_values(plan, points, name))
    style = style or static_style(dark)
    surface = style.surface
    bottom = blended_transform_factory(ax.transData, ax.transAxes)
    drawn = False
    for i in range(len(plan.curves)):
        color, dash = curve_style(i, style=style)
        pts = _curve_points(plan, points, i)
        xs = [x_position(plan, p.point.x) for p in pts]
        vals = [_value(p, name) for p in pts]
        ys = [math.nan if v is None else v * factor for v in vals]
        if any(v is not None for v in vals):
            drawn = True
            ax.plot(xs, ys, color=color, linestyle=dash, linewidth=_LINE_WIDTH,
                    drawstyle="steps-mid" if name == "n_stages" else "default",
                    gid=f"curve:{i}", zorder=2)
        for fix, shape in _FIX_MARKER.items():
            sel = [(x, y) for x, y, p, v in zip(xs, ys, pts, vals)
                   if v is not None and _fix_key(p) == fix]
            if sel:
                ax.plot(*zip(*sel), linestyle="none", marker=shape, markersize=_MARKER_SIZE,
                        markerfacecolor=color, markeredgecolor=surface, markeredgewidth=1.5,
                        gid=f"met:{fix}", zorder=3)
        for status, kwargs in (
                ("cannot_meet", {"marker": "o", "markerfacecolor": "none", "markeredgecolor": color,
                                     "markeredgewidth": 1.5, "color": color}),
                ("failed", {"marker": "x", "color": style.failed, "markeredgewidth": 1.5})):
            sx = [x for x, p in zip(xs, pts) if p.status == status]
            if sx:
                ax.plot(sx, [0.0] * len(sx), transform=bottom, clip_on=False, linestyle="none",
                        markersize=_MARKER_SIZE, gid=status, zorder=4, **kwargs)
    if not drawn:
        ax.text(0.5, 0.5, "no data", transform=ax.transAxes, ha="center", va="center",
                color=style.muted)
    if plan.x_param not in NUMERIC:
        ax.set_xticks(range(len(plan.x_values)), [str(v) for v in plan.x_values])
    if output.kind == "integer":
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        scaled = [v * factor for v in _all_values(plan, points, name)]
        if scaled:  # whole-number limits, so a flat or narrow plot still has whole ticks
            ax.set_ylim(math.floor(min(scaled)) - 1, math.ceil(max(scaled)) + 1)
    ax.set_xlabel(x_axis_label(plan.x_param, plan), color=style.ink)
    # The metric names the axis; a title would repeat it above the plot.
    ylabel = gui_format.unit_text(output.label)
    ax.set_ylabel(f"{ylabel} ({unit})" if unit else ylabel,
                  color=style.ink)
    apply_style(ax.figure, ax, style)


def legend_handles(plan: SweepPlan, points: Sequence[PointResult], dark: bool = False,
                   style: PlotStyle | None = None) -> tuple[list, list[str]]:
    style = style or static_style(dark)
    handles: list = []
    labels: list[str] = []
    for i, curve in enumerate(plan.curves):
        color, dash = curve_style(i, style=style)
        handles.append(Line2D([], [], color=color, linestyle=dash, linewidth=_LINE_WIDTH))
        labels.append(curve_label(curve))
    ink = style.ink
    statuses = {p.status for p in points}
    fixes = {_fix_key(p) for p in points if p.status == "met"}
    keys = (
        ("cannot meet", "cannot_meet" in statuses,
         {"marker": "o", "markerfacecolor": "none", "markeredgecolor": ink}),
        ("failed", "failed" in statuses, {"marker": "x", "color": style.failed}),
        ("even fix", "even" in fixes, {"marker": "s", "markerfacecolor": ink,
                                           "markeredgecolor": ink}),
        ("restorer fix", "restorer" in fixes, {"marker": "^", "markerfacecolor": ink,
                                                   "markeredgecolor": ink}),
    )
    for label, present, style_kwargs in keys:
        if present:
            handles.append(Line2D([], [], linestyle="none", markersize=_MARKER_SIZE,
                                  **style_kwargs))
            labels.append(label)
    return handles, labels


def write_pngs(directory: Path, plan: SweepPlan, points: Sequence[PointResult],
                names: Sequence[str], dark: bool = False) -> list[Path]:
    paths = []
    style = static_style(dark)
    for name in names:
        fig = Figure(figsize=(6.4, 4.0), dpi=120, layout="constrained",
                     facecolor=style.figure)
        FigureCanvasAgg(fig)
        draw(fig.add_subplot(), plan, points, name, dark, style)
        handles, labels = legend_handles(plan, points, dark, style)
        if handles:  # nothing to say, so no legend space is taken
            legend = fig.legend(handles, labels, loc="outside right upper", frameon=False)
            for text in legend.get_texts():
                text.set_color(style.ink)
        path = Path(directory) / f"{name}.png"
        fig.savefig(path, facecolor=style.figure)
        paths.append(path)
    return paths


def write_html(path: Path, plan: SweepPlan, points: Sequence[PointResult],
               names: Sequence[str]) -> Path:
    """One plotly page, a subplot per output. Hollow bottom markers and the polarity
    shapes are left to the PNGs."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    outs = [outputs.by_name(n) for n in names]
    fig = make_subplots(rows=math.ceil(len(outs) / 3), cols=min(3, len(outs)))
    categorical = plan.x_param not in NUMERIC
    xlabel = x_axis_label(plan.x_param, plan)
    failed_shown = False
    for k, output in enumerate(outs):
        row, col = k // 3 + 1, k % 3 + 1
        factor, unit = _y_scale(output, _all_values(plan, points, output.name))
        met_ys = []
        failed_x, failed_text = [], []
        for i, curve in enumerate(plan.curves):
            color, dash = curve_style(i)
            pts = _curve_points(plan, points, i)
            xs = [x_position(plan, p.point.x) for p in pts]
            ys, text = [], []
            for p in pts:
                v = _value(p, output.name)
                ys.append(None if v is None else v * factor)
                text.append(f"{p.status}: {p.error}" if p.error else p.status)
            met_ys += [y for y in ys if y is not None]
            fig.add_trace(go.Scatter(
                x=xs, y=ys, text=text, mode="lines+markers", name=curve_label(curve),
                legendgroup=curve_label(curve), showlegend=(k == 0), connectgaps=False,
                line={"color": color, "dash": _PLOTLY_DASH[dash], "width": _LINE_WIDTH,
                          "shape": "hv" if output.name == "n_stages" else "linear"},
                marker={"color": color}), row=row, col=col)
            for x, p in zip(xs, pts):
                if p.status == "failed":
                    failed_x.append(x)
                    failed_text.append(f"{curve_label(curve)}: failed: {p.error}")
        if failed_x:
            fig.add_trace(go.Scatter(
                x=failed_x, y=[min(met_ys, default=0.0)] * len(failed_x), text=failed_text,
                mode="markers", name="failed", legendgroup="failed",
                showlegend=not failed_shown, marker_symbol="x", marker_color=FAILED_COLOR),
                row=row, col=col)
            failed_shown = True
        fig.update_xaxes(title_text=xlabel, row=row, col=col)
        ylabel = gui_format.unit_text(output.label)
        fig.update_yaxes(title_text=f"{ylabel} ({unit})" if unit else ylabel,
                         row=row, col=col)
        if categorical:
            fig.update_xaxes(tickvals=list(range(len(plan.x_values))),
                             ticktext=[str(v) for v in plan.x_values], row=row, col=col)
    path = Path(path)
    fig.write_html(path, include_plotlyjs=True, full_html=True)
    return path

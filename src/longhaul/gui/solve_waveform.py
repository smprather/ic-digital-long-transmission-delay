"""Shared Solve-tab end-of-line waveform renderer (GUI canvas + HTML report SVG)."""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

from matplotlib.backends.backend_svg import FigureCanvasSVG
from matplotlib.figure import Figure
from matplotlib.text import Annotation
from matplotlib.transforms import blended_transform_factory

from longhaul.active_deck import CycleTiming
from longhaul.deck import QUIET_S, delay_target_level, stage_edges
from longhaul.gui import format as gui_format
from longhaul.gui.theme import LIGHT_PLOT_STYLE, current_theme, export_plot_style
from longhaul.model import applied_vdd
from longhaul.solve import SolveResult
from longhaul.sweep_plot import PlotStyle, apply_style

# The delay brackets live in a band above the traces, as a fraction of the traces'
# own span, so the delay text never sits on a curve.
WAVE_BAND = 0.42
WAVE_NOTE_BAND = 0.20  # the room below the traces that missing-data notes are written in
# Window labels sit on their own row above the axes, anchored at each window's
# left edge; if a label would still come within LABEL_CLEARANCE_PT of its delay
# label (e.g. a window barely wider than the delay text), it is dropped.
WINDOW_LABEL_GAP_PT = 5.0
WINDOW_LABEL_INSET_PT = 3.0
LABEL_CLEARANCE_PT = 4.0


class _WindowLabel(Annotation):
    """A window label that removes itself when too close to its delay label.

    Measuring at draw time uses the renderer's final constrained layout and
    follows canvas resizes; the shaded band still identifies a dropped window."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._delay_label: Annotation | None = None

    def draw(self, renderer) -> None:
        delay = self._delay_label
        if delay is not None and self.axes is not None:
            pad = LABEL_CLEARANCE_PT * self.axes.figure.dpi / 72.0
            if (self.get_window_extent(renderer).padded(pad)
                    .overlaps(delay.get_window_extent(renderer).padded(pad))):
                self.remove()
                return
        super().draw(renderer)
# Levels this close are one threshold: at a 50% swing target the midpoint, both input
# thresholds and both delay targets are numerically the same line.
LEVEL_TOLERANCE = 1e-9
# Left and right traces closer than this fraction of VDD overlay on screen.
SAME_TRACE = 0.005
THRESHOLD_ROLES = (
    "midpoint", "A input", "B delay target",
    "rise slew low", "rise slew high",
    "fall slew low", "fall slew high",
)


def read_cycle_wave(path: Path) -> list[tuple[float, ...]]:
    """The numeric samples of a decimated cycle waveform, or empty.

    Seven columns (time, victim at A and B, each neighbor's source and far
    end), or nine with both outer far ends appended. One width per file:
    the first numeric row sets it and rows of the other width are skipped.
    """
    try:
        text = path.read_text()
    except OSError:
        return []
    rows = []
    width: int | None = None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) not in (7, 9):
            continue
        if width is None:
            width = len(parts)
        elif len(parts) != width:
            continue
        try:
            rows.append(tuple(float(part) for part in parts))
        except ValueError:
            continue
    return rows


def _wave_x_unit() -> tuple[str, float]:
    """Return `(unit, scale_from_s)` for the waveform time axis."""
    if gui_format.current_units().time == "ps":
        return "ps", 1e12
    return "ns", 1e9


def blank_wave(ax, style: PlotStyle) -> None:
    """The empty waveform state: no ticks, the one muted sentence."""
    x_unit, _ = _wave_x_unit()
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_xlabel(f"Time ({x_unit})")
    ax.set_ylabel("Voltage (V)")
    ax.text(0.5, 0.5, "no waveform recorded", ha="center", va="center",
            transform=ax.transAxes, color=style.muted)


def first_crossing(times: list[float], values: list[float], level: float,
                   direction: str | None = None) -> float | None:
    """The first time `values` crosses `level` in `direction`, interpolated linearly,
    or None when it never does. Never guesses a crossing."""
    for t0, v0, t1, v1 in zip(times, values, times[1:], values[1:]):
        if v0 == v1:
            continue
        if direction == "rise" and v1 < v0:
            continue
        if direction == "fall" and v1 > v0:
            continue
        if (v0 - level) * (v1 - level) <= 0:
            return t0 + (level - v0) * (t1 - t0) / (v1 - v0)
    return None


@dataclass(frozen=True)
class EdgeTrace:
    """One input edge's deck: both traces and the two crossings its delay spans."""

    edge: str
    times: list[float]  # ns
    v_in: list[float]  # node A
    v_end: list[float]  # node B
    arrival: str  # the edge that reaches node B
    level_in: float
    level_out: float
    t_in: float | None  # where node A crosses its threshold, if it ever does
    t_out: float | None  # where node B crosses its delay target
    delay_s: float


def _input_level(tech, edge: str, vdd: float) -> float:
    """The level the deck triggers the input edge at: the Liberty input threshold
    for that edge, as a fraction of VDD."""
    pct = tech.th.input_rise if edge == "rise" else tech.th.input_fall
    return pct / 100 * vdd


def _arrival_edge(result: SolveResult, edge: str, tech) -> str:
    """The edge that reaches node B for the deck driven by `edge`. Every inverting
    stage flips it and a restorer end flips it once more, exactly as the deck does."""
    probe = result.probe
    assert probe is not None
    cell = tech.catalog.get(result.route.vth, result.route.family,
                            result.route.drive)
    arrivals = list(stage_edges(cell, probe.n_stages, edge))
    if probe.end_kind == "restorer":
        arrivals.append("fall" if arrivals[-1] == "rise" else "rise")
    return arrivals[-1]


def _thresholds(tech, result: SolveResult,
                vdd: float) -> list[tuple[float, tuple[str, ...]]]:
    """The levels the plot marks, merged numerically: at a 50% swing target the
    midpoint, both input thresholds and both delay targets are one entry.

    The rise and fall slew thresholds are marked too, so the levels the
    transition measurements use are visible, not just the delay crossings."""
    entries = [(vdd / 2, "midpoint")]
    for edge in ("rise", "fall"):
        entries.append((_input_level(tech, edge, vdd), "A input"))
        entries.append((delay_target_level(tech.cfg, vdd,
                                           _arrival_edge(result, edge, tech)),
                        "B delay target"))
    for edge, low, high in (
            ("rise", tech.th.slew_lower_rise, tech.th.slew_upper_rise),
            ("fall", tech.th.slew_lower_fall, tech.th.slew_upper_fall)):
        entries.append((low / 100.0 * vdd, f"{edge} slew low"))
        entries.append((high / 100.0 * vdd, f"{edge} slew high"))
    merged: list[list] = []
    for level, role in entries:
        for group in merged:
            if abs(level - group[0]) <= LEVEL_TOLERANCE * max(1.0, abs(vdd)):
                group[1].add(role)
                break
        else:
            merged.append([level, {role}])
    return [(level, tuple(r for r in THRESHOLD_ROLES if r in roles))
            for level, roles in sorted(merged, key=lambda group: group[0])]


def _tag(ax, text: str, x: float, y: float, edge: str, colour: str) -> None:
    """A crossing's tag, on the side of the crossing its trace has left."""
    up = edge == "rise"
    ax.annotate(text, (x, y), xytext=(6, -6 if up else 6), textcoords="offset points",
                ha="left", va="top" if up else "bottom", color=colour, fontsize="small")


def _mark_crossings(ax, traces: list[EdgeTrace], style: PlotStyle,
                    noted: bool) -> dict[str, Annotation]:
    """The input and arrival crossings, the tags naming the node and the edge that
    reaches it, and the bracket that spans the delay between them."""
    values = [v for trace in traces for v in (*trace.v_in, *trace.v_end)]
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    bottom = lo - (WAVE_NOTE_BAND if noted else 0.04) * span
    top = hi + WAVE_BAND * span
    ax.set_ylim(bottom, top)
    # The markers span the traces only, so they stop short of the bracket band.
    ymin = (lo - bottom) / (top - bottom)
    ymax = (hi + 0.04 * span - bottom) / (top - bottom)
    text_series = style.trace_text or style.series
    delay_labels: dict[str, Annotation] = {}
    for index, trace in enumerate(traces):
        if trace.t_in is None or trace.t_out is None:
            continue
        colour = style.series[index % len(style.series)]
        text_colour = text_series[index % len(text_series)]
        ax.axvline(trace.t_in, ymin=ymin, ymax=ymax, color=colour, linestyle=":",
                   linewidth=1.0, gid=f"crossing:{trace.edge}:A", zorder=2)
        ax.axvline(trace.t_out, ymin=ymin, ymax=ymax, color=colour, linestyle="--",
                   linewidth=1.0, gid=f"crossing:{trace.edge}:B", zorder=2)
        ax.plot([trace.t_in], [trace.level_in], marker="o", markersize=5, color=colour,
                linestyle="none", gid=f"point:{trace.edge}:A", zorder=4)
        ax.plot([trace.t_out], [trace.level_out], marker="s", markersize=5, color=colour,
                linestyle="none", gid=f"point:{trace.edge}:B", zorder=4)
        _tag(ax, f"A {trace.edge}s", trace.t_in, trace.level_in, trace.edge, text_colour)
        _tag(ax, f"B {trace.arrival}s", trace.t_out, trace.level_out,
             trace.arrival, text_colour)
        y = hi + (0.12 + 0.14 * index) * span
        cap = 0.03 * span
        ax.plot([trace.t_in, trace.t_in, trace.t_out, trace.t_out],
                [y - cap, y, y, y - cap], color=colour, linewidth=1.0,
                gid=f"bracket:{trace.edge}", zorder=3)
        delay_labels[trace.edge] = ax.annotate(
            f"{trace.edge} delay {gui_format.format_time(trace.delay_s)}",
            ((trace.t_in + trace.t_out) / 2, y), xytext=(0, 4),
            textcoords="offset points", ha="center", va="bottom",
            color=text_colour, fontsize="small")
    return delay_labels


@dataclass(frozen=True)
class _SideRoute:
    """One side route to draw, or the left and right ones as one."""

    key: str  # in the artists' gids: left, right, both; outer: lx, rx, bx
    label: str  # in the legend
    short: str  # in the lead title
    source: int | None  # waveform column of its input, unrecorded for an outer route
    far: int  # waveform column of its far end
    colour: str


def _coincide(a: list[float], b: list[float], tolerance: float) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b))


def _side_routes(columns: list[list[float]], result: SolveResult, style: PlotStyle,
                 vdd: float) -> list[_SideRoute]:
    """The side routes in the waveform. A left and right whose traces coincide
    are one entry named "both", so neither hides the other."""
    route = result.route
    tolerance = SAME_TRACE * vdd
    left, right = style.series[1], style.series[2]
    found: list[_SideRoute] = []
    if not (route.shielded or route.sides.mode == "shield"):
        if (_coincide(columns[3], columns[5], tolerance)
                and _coincide(columns[4], columns[6], tolerance)):
            found.append(_SideRoute("both", "both neighbors", "both neighbors",
                                    3, 4, right))
        else:
            found += [_SideRoute("left", "left neighbor", "left", 3, 4, left),
                      _SideRoute("right", "right neighbor", "right", 5, 6, right)]
    if (len(columns) > 8 and not route.shielded
            and route.sides.mode in ("same", "opposite")):
        if _coincide(columns[7], columns[8], tolerance):
            found.append(_SideRoute("bx", "both outer routes", "outer pair",
                                    None, 7, right))
        else:
            found += [_SideRoute("lx", "outer left route", "outer left", None, 7, left),
                      _SideRoute("rx", "outer right route", "outer right",
                                 None, 8, right)]
    return found


def _mark_leads(ax, times: list[float], columns: list[list[float]],
                sides: list[_SideRoute], probe, timing: CycleTiming,
                style: PlotStyle, vdd: float, *, x_scale: float = 1e9) -> None:
    """How far each switching neighbor's far end runs ahead of the victim's,
    both read at VDD/2 inside each window, named in the panel title beside the
    victim's own end-of-line transition."""
    half = vdd / 2
    use_ns = gui_format.current_units().time == "ns"
    rows: list[str] = []
    for edge in ("rise", "fall"):
        start_s, end_s = timing.window(edge)
        inside = [i for i, t in enumerate(times)
                  if start_s * x_scale <= t <= end_s * x_scale]
        window_times = [times[i] for i in inside]
        crossing = {column: first_crossing(window_times,
                                           [columns[column][i] for i in inside], half)
                    for column in range(len(columns)) if column >= 2}
        t_victim = crossing[2]
        parts: list[str] = []
        for side in sides:
            t_far = crossing[side.far]
            if t_victim is None or t_far is None:
                continue
            ax.plot([t_far], [half], marker="o", linestyle="none", color=side.colour,
                    gid=f"lead:{side.key}:{edge}", zorder=4)
            lead_s = (t_victim - t_far) / x_scale
            word = "lead" if lead_s >= 0 else "trail"
            if side.key != "both":
                word += "s"
            mag = (gui_format.format_time(abs(lead_s)) if use_ns
                   else f"{abs(lead_s) * 1e12:.0f} ps")
            parts.append(f"{side.short} {word} by {mag}")
        if not parts:
            continue
        reference = style.reference or style.muted
        ax.plot([t_victim], [half], marker="o", linestyle="none", color=reference,
                gid=f"lead:victim:{edge}", zorder=4)
        trans = probe.tran_rise_s if edge == "rise" else probe.tran_fall_s
        if trans:
            tran_txt = (gui_format.format_time(trans[-1]) if use_ns
                        else f"{trans[-1] * 1e12:.0f} ps")
            parts.append(f"victim tran {tran_txt}")
        rows.append(f"{edge} window: " + ", ".join(parts))
    if rows:
        ax.set_title("\n".join(rows), loc="left", color=style.ink, fontsize="small")


def legend_lines(figure) -> list:
    """The lines the legend lists, in its order: traces first, then the levels."""
    lines = [handle for ax in figure.axes
             for handle in ax.get_legend_handles_labels()[0]]
    lines.sort(key=lambda line: line.get_gid() == "threshold")
    return lines


def fit_legend(figure, style: PlotStyle) -> None:
    """(Re)make the waveform's legend in as many columns as the figure holds.

    A legend's columns are fixed when it is made, so a canvas calls this again
    when it is resized. Traces come first and the threshold levels last: with
    both sides drawn once, the three columns are victim, sides and thresholds.
    """
    handles = legend_lines(figure)
    if not handles:
        return
    for old in list(figure.legends):
        old.remove()
    # Never fewer than two: a taller legend would leave the axes no height.
    for columns in (3, 2):
        legend = figure.legend(handles=handles, loc="outside lower center",
                               ncols=columns, frameon=False, fontsize="small",
                               labelcolor=style.ink)
        if columns == 2 or legend.get_window_extent().width <= figure.bbox.width:
            return
        legend.remove()


def draw_solve_waveform(
    figure: Figure,
    result: SolveResult,
    tech,
    style: PlotStyle | None = None,
) -> tuple[object, object | None, bool]:
    """Draw the Solve waveform onto `figure`.

    `style` defaults to the active GUI theme's plot style; exports pass their
    own fixed style. Returns `(wave_axes, side_axes, has_data)`. Does not call
    `draw_idle()` or set the layout engine so hidden Qt canvases can defer
    layout safely.
    """
    if style is None:
        style = current_theme().plot
    probe = result.probe
    figure.clear()
    vdd = (result.facts.vdd if result.facts is not None else
           applied_vdd(tech.pvt.voltage, result.route.vdd_boost_pct))
    if probe is None:
        ax = figure.add_subplot()
        apply_style(figure, ax, style)
        blank_wave(ax, style)
        return ax, None, False

    ax, side_ax = figure.subplots(2, 1, sharex=True, height_ratios=(3, 2))
    timing = CycleTiming(QUIET_S, result.route.sides.period_ns * 1e-9)
    rows = read_cycle_wave(probe.run_dir / "cycle_wave.dat")
    apply_style(figure, ax, style)
    if not rows:
        side_ax.remove()
        blank_wave(ax, style)
        return ax, None, False

    apply_style(figure, side_ax, style)
    x_unit, x_scale = _wave_x_unit()
    times = [row[0] * x_scale for row in rows]
    columns = [[row[i] for row in rows] for i in range(len(rows[0]))]
    traces: list[EdgeTrace] = []
    notes: list[str] = []
    for edge in ("rise", "fall"):
        start_s, _end_s = timing.window(edge)
        level_in = _input_level(tech, edge, vdd)
        arrival = _arrival_edge(result, edge, tech)
        delay = probe.delay_rise_s if edge == "rise" else probe.delay_fall_s
        inside = [i for i, t in enumerate(times) if t >= start_s * x_scale]
        t_in = first_crossing([times[i] for i in inside],
                              [columns[1][i] for i in inside], level_in, edge)
        if t_in is None:
            notes.append(f"{edge} input: node A never crosses {level_in:.3g} V, "
                         f"so no {edge} delay is marked")
        traces.append(EdgeTrace(
            edge=edge, times=times, v_in=columns[1], v_end=columns[2],
            arrival=arrival, level_in=level_in,
            level_out=delay_target_level(tech.cfg, vdd, arrival),
            t_in=t_in, t_out=None if t_in is None else t_in + delay * x_scale,
            delay_s=delay))

    victim_colour = style.series[0]
    ax.plot(times, columns[1], color=victim_colour, linestyle="--", linewidth=1.0,
            label="victim at A", gid="trace:victim:A", zorder=2)
    ax.plot(times, columns[2], color=victim_colour, linestyle="-", linewidth=1.6,
            label="victim end of line", gid="trace:victim:B", zorder=3)
    side_ax.plot(times, columns[2], color=style.muted, linewidth=1.0,
                 label="victim end of line, for reference", gid="trace:victim:ref",
                 zorder=2)
    sides = _side_routes(columns, result, style, vdd)
    for side in sides:
        if side.source is None:
            side_ax.plot(times, columns[side.far], color=side.colour, linestyle="-.",
                         linewidth=1.0, label=f"{side.label} at B",
                         gid=f"trace:{side.key}:B", zorder=3)
            continue
        side_ax.plot(times, columns[side.source], color=side.colour, linestyle="--",
                     linewidth=1.0, label=f"{side.label} at A",
                     gid=f"trace:{side.key}:A", zorder=2)
        side_ax.plot(times, columns[side.far], color=side.colour, linewidth=1.6,
                     label=f"{side.label} at B", gid=f"trace:{side.key}:B", zorder=3)

    window_labels: dict[str, _WindowLabel] = {}
    top = blended_transform_factory(ax.transData, ax.transAxes)
    for edge, colour in (("rise", style.series[0]), ("fall", style.series[1])):
        start_s, end_s = timing.window(edge)
        for panel in (ax, side_ax):
            panel.axvspan(start_s * x_scale, end_s * x_scale, color=colour, alpha=0.08,
                          zorder=0)
        label = _WindowLabel(
            f"{edge} window", xy=(start_s * x_scale, 1.0), xycoords=top,
            xytext=(WINDOW_LABEL_INSET_PT, WINDOW_LABEL_GAP_PT),
            textcoords="offset points", ha="left", va="bottom",
            color=style.muted, fontsize="small", clip_on=False)
        ax.add_artist(label)
        window_labels[edge] = label

    side_ax.axhline(vdd / 2, color=style.reference or style.muted,
                    linestyle=":", linewidth=0.8, gid="threshold", zorder=1)
    _mark_leads(side_ax, times, columns, sides, probe, timing, style, vdd,
                x_scale=x_scale)
    for level, roles in _thresholds(tech, result, vdd):
        ax.axhline(level, color=style.reference or style.muted, linestyle=":",
                   linewidth=0.8, gid="threshold", zorder=1,
                   label=f"{level / vdd * 100:.4g}% of VDD: " + ", ".join(roles))
    delay_labels = _mark_crossings(ax, traces, style, bool(notes))
    ax.set_xlim(timing.window("rise")[0] * x_scale, timing.window("fall")[1] * x_scale)
    for edge, label in window_labels.items():
        if edge in delay_labels:
            label._delay_label = delay_labels[edge]
    ax.set_ylabel("Victim (V)")
    side_ax.set_xlabel(f"Time ({x_unit})")
    side_ax.set_ylabel("Neighbor routes (V)")
    fit_legend(figure, style)
    if notes:
        ax.text(0.01, 0.01, "\n".join(notes), transform=ax.transAxes, ha="left",
                va="bottom", color=style.muted, fontsize="small")
    return ax, side_ax, True


def render_waveform_svg(
    result: SolveResult,
    tech,
    *,
    theme_mode: str = "dark",
    figsize: tuple[float, float] = (10.5, 5.4),
) -> str | None:
    """Render the Solve waveform to an SVG string, or None when no waveform exists."""
    style = (LIGHT_PLOT_STYLE if theme_mode == "light"
             else export_plot_style(theme_mode))
    figure = Figure(figsize=figsize, dpi=110)
    FigureCanvasSVG(figure)
    _ax, _side_ax, has_data = draw_solve_waveform(figure, result, tech, style)
    if not has_data:
        return None
    figure.set_layout_engine("constrained")
    buf = io.StringIO()
    figure.savefig(buf, format="svg", facecolor=style.figure)
    return buf.getvalue()

# tests/test_sweep_plot.py
import math

import pytest
from helpers import line_plan, two_curve_plan
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from longhaul.sweep_plot import (
    FAILED_COLOR,
    PALETTE_DARK,
    PALETTE_LIGHT,
    curve_style,
    draw,
    legend_handles,
    write_html,
    write_pngs,
    x_axis_label,
    x_position,
)


def fig_ax():
    fig = Figure()
    FigureCanvasAgg(fig)
    return fig, fig.add_subplot()


def by_gid(ax, gid):
    return [a for a in ax.get_children() if a.get_gid() == gid]


def test_cannot_meet_leaves_a_gap_and_a_hollow_marker(pdk):
    plan, points = line_plan(pdk, ["met", "cannot_meet", "met"])
    _, ax = fig_ax()
    draw(ax, plan, points, "delay_worst_s")
    ys = by_gid(ax, "curve:0")[0].get_ydata()
    assert math.isnan(ys[1]) and not math.isnan(ys[0]) and not math.isnan(ys[2])
    assert by_gid(ax, "cannot_meet")[0].get_markerfacecolor() == "none"


def test_failed_points_are_a_red_cross_and_cancelled_are_not_drawn(pdk):
    plan, points = line_plan(pdk, ["met", "failed", "cancelled"])
    _, ax = fig_ax()
    draw(ax, plan, points, "delay_worst_s")
    failed = by_gid(ax, "failed")[0]
    assert failed.get_marker() == "x" and failed.get_color() == FAILED_COLOR
    assert len(by_gid(ax, "cannot_meet")) == 0
    assert len(by_gid(ax, "curve:0")[0].get_xdata()) == 2  # the cancelled point is gone


def test_the_polarity_fix_sets_the_marker_shape(pdk):
    plan, points = line_plan(pdk, ["met", "met", "met"], fixes=[None, "even", "restorer"])
    _, ax = fig_ax()
    draw(ax, plan, points, "delay_worst_s")
    assert [by_gid(ax, f"met:{f}")[0].get_marker() for f in ("none", "even", "restorer")] == [
        "o", "s", "^"]


def test_stages_draw_as_steps(pdk):
    plan, points = line_plan(pdk, ["met"] * 3)
    _, ax = fig_ax()
    draw(ax, plan, points, "n_stages")
    assert by_gid(ax, "curve:0")[0].get_drawstyle() == "steps-mid"


@pytest.mark.parametrize("statuses", [["cannot_meet"] * 3, ["failed", "cancelled", "failed"]])
def test_an_output_with_no_values_says_no_data(pdk, statuses):
    plan, points = line_plan(pdk, statuses)
    _, ax = fig_ax()
    draw(ax, plan, points, "energy_cycle_j")
    assert any(t.get_text() == "no data" for t in ax.texts)


def test_legend_has_a_curve_entry_each_and_status_keys_only_when_present(pdk):
    plan, points = line_plan(pdk, ["met", "met", "met"])
    _, labels = legend_handles(plan, points)
    assert labels == ["all points"]
    plan, points = line_plan(pdk, ["met", "cannot_meet", "failed"])
    assert legend_handles(plan, points)[1] == ["all points", "cannot meet", "failed"]


def test_curve_styles_go_round_the_palette_then_change_the_dash():
    assert curve_style(0) == (PALETTE_LIGHT[0], "-")
    assert curve_style(8) == (PALETTE_LIGHT[0], "--")
    assert curve_style(9, dark=True) == (PALETTE_DARK[1], "--")


def test_lengths_plot_in_um(pdk):
    plan, _ = line_plan(pdk, ["met"] * 3)
    assert x_position(plan, 5000.0) == 5000.0 and x_axis_label("length_um") == "Length (µm)"


def test_write_pngs_writes_one_png_per_output(pdk, tmp_path):
    plan, points = line_plan(pdk, ["met", "cannot_meet", "failed"])
    paths = write_pngs(tmp_path, plan, points, ["delay_worst_s", "n_stages", "energy_cycle_j"])
    assert [p.name for p in paths] == ["delay_worst_s.png", "n_stages.png", "energy_cycle_j.png"]
    assert all(p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" for p in paths)


def test_write_html_has_every_plot_and_curve(pdk, tmp_path):
    plan, points = two_curve_plan(pdk)
    text = write_html(tmp_path / "index.html", plan, points, ["delay_worst_s", "n_stages"]).read_text()
    for label in ("Delay", "Stages", "drive=1", "drive=4", "legendgroup"):
        assert label in text


def drawn_ax(plan, points, name, dark=False):
    fig, ax = fig_ax()
    draw(ax, plan, points, name, dark)
    fig.canvas.draw()
    return ax


def stage_points(pdk, counts):
    from helpers import canned_result

    from longhaul.sweep import PointResult

    plan, points = line_plan(pdk, ["met"] * len(counts))
    return plan, [PointResult(p.route, p.point, canned_result(p.route, 0.5, n_stages=n))
                  for p, n in zip(points, counts)]


@pytest.mark.parametrize("counts", [[3, 3, 3], [1, 30, 60]])
def test_integer_outputs_have_whole_number_ticks(pdk, counts):
    plan, points = stage_points(pdk, counts)
    ax = drawn_ax(plan, points, "n_stages")
    ticks = ax.get_yticks()
    assert len(ticks) >= 2 and all(float(t).is_integer() for t in ticks)
    lo, hi = ax.get_ylim()
    assert lo <= min(counts) and hi >= max(counts) and len(ticks) <= 12


def test_failed_and_cannot_meet_sit_on_the_axis_bottom_without_moving_the_limits(pdk):
    plan, points = line_plan(pdk, ["met", "failed", "cannot_meet"])
    ax = drawn_ax(plan, points, "delay_worst_s")
    lo, _ = ax.get_ylim()
    assert lo > 0  # the markers at y = 0 of the axes did not drag the data limits to 0
    bottom = ax.transAxes.transform((0, 0))[1]
    for gid in ("failed", "cannot_meet"):
        line = by_gid(ax, gid)[0]
        assert line.get_clip_on() is False
        assert line.get_transform().transform((1.0, 0.0))[1] == pytest.approx(bottom, abs=1e-6)
        assert line.get_transform().transform((1.0, 0.0))[0] == pytest.approx(
            ax.transData.transform((1.0, 0.0))[0], abs=1e-6)


def test_a_curve_without_points_keeps_its_colour_slot(pdk):
    from helpers import _plan_points

    plan, _ = two_curve_plan(pdk)
    points = _plan_points(plan, lambda i: "failed" if i < 3 else "met")  # curve 0 has no values
    ax = drawn_ax(plan, points, "delay_worst_s")
    assert by_gid(ax, "curve:0") == []
    assert by_gid(ax, "curve:1")[0].get_color() == PALETTE_LIGHT[1]


def test_html_with_no_data_still_writes(pdk, tmp_path):
    plan, points = line_plan(pdk, ["cannot_meet"] * 3)
    text = write_html(tmp_path / "x.html", plan, points, ["delay_worst_s"]).read_text()
    assert "Delay" in text


def test_dark_mode_uses_the_dark_palette_and_surface(pdk):
    from longhaul.sweep_plot import SURFACE

    plan, points = line_plan(pdk, ["met", "failed", "met"])
    ax = drawn_ax(plan, points, "delay_worst_s", dark=True)
    assert by_gid(ax, "curve:0")[0].get_color() == PALETTE_DARK[0]
    assert ax.get_facecolor()[:3] == pytest.approx(
        tuple(int(SURFACE[True][i:i + 2], 16) / 255 for i in (1, 3, 5)), abs=1e-3)
    assert by_gid(ax, "failed")[0].get_color() == FAILED_COLOR


# --- Task 11: the plot grid follows the available width ------------------------


@pytest.mark.parametrize("width, count, expected", [
    (1200, 4, 4), (780, 4, 2), (640, 4, 2), (600, 4, 2), (590, 4, 1),
    (780, 1, 1), (780, 0, 1), (10, 4, 1),
])
def test_the_column_count_follows_the_width(width, count, expected):
    from longhaul.sweep_plot import plot_columns

    assert plot_columns(width, count) == expected


def test_a_png_without_a_legend_leaves_no_legend_space(pdk, tmp_path, monkeypatch):
    import longhaul.sweep_plot as plot_module

    plan, points = line_plan(pdk, ["met"] * 3)
    seen = []
    real = Figure.legend
    monkeypatch.setattr(Figure, "legend",
                        lambda self, *a, **k: (seen.append(a), real(self, *a, **k))[1])
    write_pngs(tmp_path, plan, points, ["delay_worst_s"])
    assert seen and seen[0][0]  # a labelled plan still gets its legend
    monkeypatch.setattr(plot_module, "legend_handles", lambda *a, **k: ([], []))
    write_pngs(tmp_path, plan, points, ["n_stages"])
    assert len(seen) == 1  # nothing to say, so no legend was drawn


def test_the_metric_names_the_y_axis_not_the_title(pdk):
    plan, points = line_plan(pdk, ["met"] * 3)
    ax = drawn_ax(plan, points, "delay_worst_s")
    assert ax.get_title() == ""
    assert ax.get_ylabel().startswith("Worst nominal delay (") and "ns" in ax.get_ylabel()
    stages = drawn_ax(plan, points, "n_stages")
    assert stages.get_title() == "" and stages.get_ylabel() == "Stages"

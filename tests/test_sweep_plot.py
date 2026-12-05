# tests/test_sweep_plot.py
import math

import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from helpers import line_plan, two_curve_plan
from longhaul.sweep_plot import (FAILED_COLOR, PALETTE_DARK, PALETTE_LIGHT, curve_style, draw,
                                 legend_handles, write_html, write_pngs, x_axis_label,
                                 x_position)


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


def test_lengths_plot_in_mm(pdk):
    plan, _ = line_plan(pdk, ["met"] * 3)
    assert x_position(plan, 5000.0) == 5.0 and x_axis_label("length_um") == "Length (mm)"


def test_write_pngs_writes_one_png_per_output(pdk, tmp_path):
    plan, points = line_plan(pdk, ["met", "cannot_meet", "failed"])
    paths = write_pngs(tmp_path, plan, points, ["delay_worst_s", "n_stages", "energy_cycle_j"])
    assert [p.name for p in paths] == ["delay_worst_s.png", "n_stages.png", "energy_cycle_j.png"]
    assert all(p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" for p in paths)


def test_write_html_has_every_plot_and_curve(pdk, tmp_path):
    plan, points = two_curve_plan(pdk)
    text = write_html(tmp_path / "index.html", plan, points, ["delay_worst_s", "n_stages"]).read_text()
    for label in ("Worst delay", "Stages", "drive=1", "drive=4", "legendgroup"):
        assert label in text

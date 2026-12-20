"""The Optimize scatter widget on its own: encodings, the view, hover and clicks."""

import itertools
import math
from dataclasses import replace

import pytest
from helpers import (
    plot_area_point,
    plot_click,
    plot_double_click,
    plot_drag,
    plot_hover,
    plot_key,
    plot_leave,
    plot_wheel,
    settle_layout,
)
from PyQt6.QtCore import QPointF, Qt

from longhaul.gui import scatter as sc
from longhaul.gui.theme import PLOT_STYLE

# -- encodings ------------------------------------------------------------------


def test_the_front_keeps_points_no_other_point_beats_on_both_axes():
    xs = [1.0, 2.0, 3.0, 2.5, 4.0]
    ys = [5.0, 3.0, 4.0, 1.0, 0.5]
    # (3, 4) is beaten by (2, 3) on both axes; the rest trade one for the other.
    assert sc.front_indices(xs, ys) == (0, 1, 3, 4)


def test_equal_points_share_the_front_and_a_lone_point_is_its_own_front():
    assert sc.front_indices([1.0, 1.0, 2.0], [2.0, 2.0, 3.0]) == (0, 1)
    assert sc.front_indices([7.0], [7.0]) == (0,)
    assert sc.front_indices([], []) == ()


def test_the_front_staircase_steps_right_then_down():
    assert sc.front_steps([1.0, 2.0, 4.0], [5.0, 3.0, 1.0]) == (
        [1.0, 2.0, 2.0, 4.0, 4.0], [5.0, 5.0, 3.0, 3.0, 1.0])


def test_dot_area_is_proportional_to_the_value():
    small, large = sc.dot_diameters([100.0, 400.0])
    assert large == pytest.approx(sc.DOT_MAX_PX)
    assert (large / small) ** 2 == pytest.approx(4.0)


def test_a_missing_or_tiny_value_gets_the_smallest_dot_not_an_error():
    sizes = sc.dot_diameters([None, 0.0, 1e-9, 10.0])
    assert sizes[:3] == [sc.DOT_MIN_PX] * 3
    assert sizes[3] == pytest.approx(sc.DOT_MAX_PX)
    assert sc.dot_diameters([None, None]) == [sc.DOT_MIN_PX] * 2


def test_the_size_key_shows_the_largest_middle_and_smallest_values():
    key = sc.size_key("Area (um2)", [10.0, None, 40.0, 20.0])
    assert key.title == "Area (um2)"
    assert [text for text, _d in key.entries] == ["40", "20", "10"]
    assert key.entries[0][1] == pytest.approx(sc.DOT_MAX_PX)
    assert sc.size_key("Area (um2)", [None]) is None


def test_heat_colours_span_the_scale_and_mark_a_missing_value():
    from PyQt6.QtGui import QColor

    low, mid, high, missing = sc.heat_colours([0.0, 5.0, 10.0, None], 0.0, 10.0)
    assert low == sc.HEAT_STOPS[0]
    assert high == sc.HEAT_STOPS[-1]
    assert mid not in (low, high)
    assert missing == PLOT_STYLE.muted
    # Strong contrast between low and high ends (both luminance and hue separation).
    c_low, c_high = QColor(low), QColor(high)
    rgb_dist = ((c_low.red() - c_high.red()) ** 2
                + (c_low.green() - c_high.green()) ** 2
                + (c_low.blue() - c_high.blue()) ** 2) ** 0.5
    assert rgb_dist > 250
    # One value alone sits mid-scale rather than dividing by a zero span.
    assert sc.heat_colours([3.0], 3.0, 3.0) == [sc.heat_colour(0.5)]


def test_categories_past_the_palette_repeat_lighter_not_darker():
    from PyQt6.QtGui import QColor

    series = ("#336699", "#993366")
    colours = sc.category_colours(list(range(5)), series)
    assert colours[0] == series[0] and colours[1] == series[1]
    assert len(set(colours.values())) == 5
    for first, again in ((0, 2), (2, 4)):
        assert QColor(colours[again]).lightness() > QColor(colours[first]).lightness()


# -- the widget -------------------------------------------------------------------


def flat(view_range):
    """((x0, x1), (y0, y1)) as one tuple, for pytest.approx."""
    return tuple(value for pair in view_range for value in pair)


def a_scene(n=4, **changes):
    xs = tuple(100.0 * (i + 1) for i in range(n))
    ys = tuple(float(n - i) for i in range(n))
    scene = sc.Scene(items=tuple(f"design {i}" for i in range(n)), keys=tuple(range(n)),
                     xs=xs, ys=ys, colours=(PLOT_STYLE.series[0],) * n,
                     sizes=(sc.DOT_PX,) * n, x_label="Delay (ps)", y_label="Energy (pJ)")
    return replace(scene, **changes)


@pytest.fixture
def view(qtbot):
    widget = sc.ScatterView(hover_html=lambda item: f"<b>{item}</b>")
    qtbot.addWidget(widget)
    widget.resize(800, 420)
    with qtbot.waitExposed(widget):
        widget.show()
    widget.set_scene(a_scene())
    settle_layout(widget)
    return widget


def test_opengl_stays_off(view):
    import pyqtgraph as pg

    # The GUI runs on virtual machines with no graphics card.
    assert pg.getConfigOption("useOpenGL") is False
    assert "OpenGL" not in type(view.plot.viewport()).__name__


def test_repeated_scenes_do_not_reinvalidate_unchanged_axes_and_grid(view, monkeypatch):
    bottom = view.plot_item.getAxis("bottom")
    left = view.plot_item.getAxis("left")
    # Put the widget on its log axes first: the repeated scene below is unchanged.
    view.set_scene(a_scene(log_x=True, log_y=True))
    calls = []

    def record(key, obj, name):
        original = getattr(obj, name)

        def spy(*args, **kwargs):
            calls.append((key, args, kwargs))
            return original(*args, **kwargs)

        monkeypatch.setattr(obj, name, spy)

    record("label", view.plot_item, "setLabel")
    record("grid", view.plot_item, "showGrid")
    for name, axis in (("bottom", bottom), ("left", left)):
        record(f"{name}_style", axis, "setStyle")
        record(f"{name}_log", axis, "setLogMode")
        record(f"{name}_blank", axis, "set_blank")
    # New points on the same axes, labels, log mode and non-empty state.
    view.set_scene(a_scene(xs=(50.0, 150.0, 250.0, 350.0),
                           ys=(1.0, 2.0, 3.0, 4.0), log_x=True, log_y=True))
    assert calls == []


def test_labels_empty_and_log_transitions_still_update_the_axes(view, monkeypatch):
    bottom = view.plot_item.getAxis("bottom")
    left = view.plot_item.getAxis("left")
    calls = []

    def record(key, obj, name):
        original = getattr(obj, name)

        def spy(*args, **kwargs):
            calls.append((key, args, kwargs))
            return original(*args, **kwargs)

        monkeypatch.setattr(obj, name, spy)

    record("label", view.plot_item, "setLabel")
    record("grid", view.plot_item, "showGrid")
    for name, axis in (("bottom", bottom), ("left", left)):
        record(f"{name}_style", axis, "setStyle")
        record(f"{name}_log", axis, "setLogMode")
        record(f"{name}_blank", axis, "set_blank")

    # Changed labels are applied once; repeating them is quiet.
    view.set_scene(a_scene(x_label="Area (um2)", y_label="Window (ps)"))
    assert [(key, args[:2]) for key, args, _kwargs in calls if key == "label"] == [
        ("label", ("bottom", "Area (um2)")), ("label", ("left", "Window (ps)"))]
    calls.clear()
    view.set_scene(a_scene(xs=(10.0, 20.0, 30.0, 40.0),
                           x_label="Area (um2)", y_label="Window (ps)"))
    assert calls == []

    # Linear -> log applies only to the axis that changed; log -> linear turns
    # it off before the fit range is shown.
    view.set_scene(a_scene(x_label="Area (um2)", y_label="Window (ps)", log_x=True))
    assert [(key, args) for key, args, _kwargs in calls if key.endswith("_log")] \
        == [("bottom_log", (True,))]
    calls.clear()
    view.set_scene(a_scene(xs=(11.0, 21.0, 31.0, 41.0),
                           x_label="Area (um2)", y_label="Window (ps)", log_x=True))
    assert calls == []
    view.set_scene(a_scene(x_label="Area (um2)", y_label="Window (ps)", log_x=False))
    assert [(key, args) for key, args, _kwargs in calls if key.endswith("_log")] \
        == [("bottom_log", (False,))]

    # Non-empty -> empty hides the axes and clears their labels once.
    calls.clear()
    view.set_scene(sc.Scene(message="nothing yet"))
    assert {key for key, _args, _kwargs in calls if key.endswith("_blank")} == {
        "bottom_blank", "left_blank"}
    assert all(args == (True,) for key, args, _kwargs in calls
               if key.endswith("_blank"))
    assert all(kwargs == {"showValues": False} for key, _args, kwargs in calls
               if key.endswith("_style"))
    assert any(key == "grid" and kwargs == {"x": False, "y": False, "alpha": 1.0}
               for key, _args, kwargs in calls)
    assert not bottom.isVisible() and not left.isVisible()

    # Repeating the empty scene does not touch the axes again.
    calls.clear()
    view.set_scene(sc.Scene(message="still nothing"))
    assert calls == []

    # Empty -> non-empty shows the axes and their labels again.
    view.set_scene(a_scene(x_label="Area (um2)", y_label="Window (ps)"))
    assert all(args == (False,) for key, args, _kwargs in calls
               if key.endswith("_blank"))
    assert all(kwargs == {"showValues": True} for key, _args, kwargs in calls
               if key.endswith("_style"))
    assert any(key == "grid" and kwargs == {"x": True, "y": True, "alpha": 1.0}
               for key, _args, kwargs in calls)
    assert bottom.isVisible() and left.isVisible()
    assert [(key, args[:2]) for key, args, _kwargs in calls if key == "label"] == [
        ("label", ("bottom", "Area (um2)")), ("label", ("left", "Window (ps)"))]


def test_the_fit_is_zero_based_with_headroom_above_and_right(view):
    (x0, x1), (y0, y1) = view.view_range()
    assert x0 == 0 and y0 == 0
    assert x1 == pytest.approx(400.0 * 1.05)
    assert y1 == pytest.approx(4.0 * 1.05)


def test_a_negative_value_is_shown_rather_than_cut_off(view):
    view.set_scene(a_scene(ys=(2.0, -1.0, 3.0, 1.0)))
    (_x0, _x1), (y0, _y1) = view.view_range()
    assert y0 == pytest.approx(-1.0)


def test_an_empty_scene_says_why(view):
    view.set_scene(sc.Scene(message="no feasible candidate yet"))
    assert view._message.textItem.toPlainText() == "no feasible candidate yet"
    assert view.key.texts() == []


def test_a_click_on_a_dot_reports_its_item_and_empty_space_does_not(view, qtbot):
    clicked = []
    view.pointClicked.connect(clicked.append)
    plot_click(view, view.scene_position(2))
    assert clicked == ["design 2"]
    plot_click(view, plot_area_point(view, 0.95, 0.05))
    assert clicked == ["design 2"]


def test_hovering_a_dot_shows_its_card_and_leaving_hides_it(view):
    plot_hover(view, view.scene_position(1))
    assert view.card.isVisible()
    assert view.hovered_item() == "design 1"
    assert "design 1" in view.card.text()
    plot_hover(view, plot_area_point(view, 0.95, 0.05))
    assert not view.card.isVisible()
    plot_hover(view, view.scene_position(1))
    assert view.card.isVisible()
    plot_leave(view)
    assert not view.card.isVisible()


def test_hover_sticks_through_jitter_and_hands_over_to_another_dot(view):
    first = view.scene_position(0)
    plot_hover(view, first)
    assert view.hovered_item() == "design 0"
    first.setX(first.x() + 4)  # past the enter radius' centre, inside the exit radius
    plot_hover(view, first)
    assert view.hovered_item() == "design 0"
    plot_hover(view, view.scene_position(3))
    assert view.hovered_item() == "design 3"


def test_the_card_never_joins_a_layout(view):
    plot_hover(view, view.scene_position(1))
    # A tool window of its own: it cannot push the plot or anything else around.
    assert view.card.isWindow()
    assert view.card.windowFlags() & Qt.WindowType.ToolTip
    assert view.layout().indexOf(view.card) == -1


def test_a_redraw_keeps_the_hover_on_the_same_design(view):
    plot_hover(view, view.scene_position(2))
    view.set_scene(a_scene(items=("a", "b", "c", "d")))  # same keys, new items
    assert view.card.isVisible()
    assert view.hovered_item() == "c"
    view.set_scene(a_scene(keys=(10, 11, 12, 13)))  # the design is gone
    assert not view.card.isVisible()


def test_the_wheel_zooms_about_the_pointer_and_double_click_fits(view):
    fitted = view.view_range()
    at = plot_area_point(view, 0.7, 0.3)
    anchor = view.vb.mapSceneToView(at)
    plot_wheel(view, at, notches=1)
    (x0, x1), (y0, y1) = view.view_range()
    assert (x1 - x0) < 0.95 * (fitted[0][1] - fitted[0][0])
    # The data under the pointer stays under it.
    assert (anchor.x() - x0) / (x1 - x0) == pytest.approx(0.7, abs=0.02)
    assert (y1 - anchor.y()) / (y1 - y0) == pytest.approx(0.3, abs=0.02)
    plot_double_click(view, plot_area_point(view, 0.5, 0.5))
    assert flat(view.view_range()) == pytest.approx(flat(fitted))


def test_a_drag_pans_and_f_fits(view):
    fitted = view.view_range()
    start = plot_area_point(view, 0.5, 0.5)
    end = plot_area_point(view, 0.4, 0.6)  # left and down: the view moves right and up
    plot_drag(view, start, end, Qt.MouseButton.LeftButton)
    (x0, x1), (y0, y1) = view.view_range()
    assert x0 > fitted[0][0] and y0 > fitted[1][0]
    assert (x1 - x0) == pytest.approx(fitted[0][1] - fitted[0][0])
    assert (y1 - y0) == pytest.approx(fitted[1][1] - fitted[1][0])
    plot_key(view, Qt.Key.Key_F, "f")
    assert flat(view.view_range()) == pytest.approx(flat(fitted))


def test_a_right_drag_zooms_to_the_box_it_draws(view):
    fitted = view.view_range()
    seen = []
    plot_drag(view, plot_area_point(view, 0.2, 0.3), plot_area_point(view, 0.8, 0.8),
              Qt.MouseButton.RightButton, check=lambda: seen.append(view.vb.rbScaleBox.isVisible()))
    assert seen == [True], "the zoom box is drawn while dragging"
    assert not view.vb.rbScaleBox.isVisible()
    (x0, x1), (y0, y1) = view.view_range()
    assert (x1 - x0) == pytest.approx(0.6 * (fitted[0][1] - fitted[0][0]), rel=0.05)
    assert (y1 - y0) == pytest.approx(0.5 * (fitted[1][1] - fitted[1][0]), rel=0.05)


def test_the_view_never_drops_below_the_zero_floor(view):
    plot_drag(view, plot_area_point(view, 0.5, 0.5), plot_area_point(view, 0.9, 0.1),
              Qt.MouseButton.LeftButton)
    (x0, _x1), (y0, _y1) = view.view_range()
    assert x0 >= 0 and y0 >= 0


def test_a_user_view_survives_a_redraw_until_an_axis_changes(view):
    view.set_view((100.0, 300.0), (1.0, 3.0))
    view.set_scene(a_scene(colours=(PLOT_STYLE.series[1],) * 4))  # colour only
    assert flat(view.view_range()) == pytest.approx((100.0, 300.0, 1.0, 3.0))
    view.set_scene(a_scene(x_label="Area (um2)"))
    assert flat(view.view_range()) == pytest.approx(flat(view.fitted_range()))


def test_the_selection_ring_follows_its_design_across_redraws(view):
    view.set_selected(2)
    assert view.selected_point() == (300.0, 2.0)
    view.set_scene(a_scene(xs=(10.0, 20.0, 30.0, 40.0)))
    assert view.selected_point() == (30.0, 2.0)
    view.set_selected("no such key")
    assert view.selected_point() is None


def test_marks_are_distinct_and_explained_in_the_key(view):
    view.set_scene(a_scene(best=0, front=(0, 1, 2, 3)))
    view.set_selected(1)
    assert view._ring.opts["symbol"] == "o" and view._best.opts["symbol"] == "star"
    texts = view.key.texts()
    assert {"selected row", "best design", "front of these two axes"} <= set(texts)
    # The front is drawn as a staircase through its points.
    fx, _fy = view._front.getData()
    assert len(fx) == 2 * 4 - 1


def test_the_key_explains_categories_a_heat_scale_and_sizes(view):
    view.set_scene(a_scene(colour_key=sc.CategoryKey("Layer", (("Metal1", "#111111"),
                                                               ("Metal3", "#333333")))))
    assert view.key.texts()[:3] == ["Layer", "Metal1", "Metal3"]
    view.set_scene(a_scene(colour_key=sc.HeatKey("Energy (pJ)", 1.0, 3.0),
                           size_key=sc.size_key("Area (um2)", [1.0, 4.0])))
    texts = view.key.texts()
    assert texts[:4] == ["Energy (pJ)", "3", "2", "1"]
    assert "Size: Area (um2)" in texts


def test_the_key_sits_beside_the_plot(view):
    assert view.key.geometry().left() >= view.plot.geometry().right()


def test_a_log_axis_plots_decades_and_refits(view):
    view.set_view((100.0, 200.0), (1.0, 2.0))
    view.set_scene(a_scene(xs=(10.0, 100.0, 1000.0, 10000.0), log_x=True))
    (x0, x1), _ = view.view_range()
    # View coordinates are decades; the user view was for the linear axis.
    assert x0 == pytest.approx(1.0 - 0.05 * 3) and x1 == pytest.approx(4.0 + 0.05 * 3)
    plot_hover(view, view.scene_position(2))
    assert view.hovered_item() == "design 2"
    assert view.selected_point() is None
    axis = view.plot_item.getAxis("bottom")
    assert axis.logMode
    assert axis.logTickStrings([2.0, math.log10(500)], 1.0, 1.0) == ["100", "500"]


def _drawn_ticks(axis):
    """The tick marks and labels the axis would paint, read back from pyqtgraph's
    own draw specs so this checks what reaches the screen."""
    from PyQt6.QtGui import QImage, QPainter

    image = QImage(400, 400, QImage.Format.Format_ARGB32)
    painter = QPainter(image)
    try:
        _axis_spec, ticks, texts = axis.generateDrawSpecs(painter)
    finally:
        painter.end()
    return ticks, [text for _rect, _flags, text in texts]


def _levels(low, high, pixels=400.0):
    return [(spacing, [round(10 ** v, 9) for v in level])
            for spacing, level in sc.log_ticks(math.log10(low), math.log10(high), pixels)]


def test_a_log_axis_labels_its_decades_and_marks_two_to_nine_between():
    assert _levels(1.0, 100.0) == [
        (sc.LABELLED, [1.0, 10.0, 100.0]),
        (sc.UNLABELLED, [float(m) for m in range(2, 10)] + [10.0 * m for m in range(2, 10)])]


def test_a_crowded_log_axis_marks_its_decades_only():
    assert sc.log_ticks(0.0, 8.0, 200.0)[1] == (sc.UNLABELLED, [])


def test_a_zoom_holding_one_decade_labels_the_steps_too():
    assert _levels(4.5, 35.0) == [(sc.LABELLED, [10.0]),
                                  (sc.LABELLED, [5.0, 6.0, 7.0, 8.0, 9.0, 20.0, 30.0])]


@pytest.mark.parametrize(("low", "high"), [(3.1, 4.6), (15.0, 18.0), (1000.1, 1000.5),
                                            (0.0031, 0.0046)])
def test_a_zoom_inside_a_decade_counts_in_round_steps(low, high):
    levels = sc.log_ticks(math.log10(low), math.log10(high), 400.0)
    assert all(spacing == sc.LABELLED for spacing, level in levels if level)
    numbers = sorted(10 ** v for _spacing, level in levels for v in level)
    assert len(numbers) >= 3
    assert all(low * (1 - 1e-9) <= n <= high * (1 + 1e-9) for n in numbers)
    gaps = [b - a for a, b in itertools.pairwise(numbers)]
    assert max(gaps) == pytest.approx(min(gaps))


def test_log_tick_labels_are_plain_numbers_or_powers_of_ten():
    plain = [sc.log_tick_label(v, plain=True) for v in (0.01, 1.0, 100.0, 1e5, 3.5)]
    assert plain == ["0.01", "1", "100", "100000", "3.5"]
    powers = [sc.log_tick_label(v, plain=False) for v in (1e6, 2e6, 1e-3, 2.5e-5, 9.99999e5)]
    assert powers == ["10\u2076", "2\u00d710\u2076", "10\u207b\u00b3",
                      "2.5\u00d710\u207b\u2075", "10\u2076"]
    # One style per axis: plain while every decade shown is 0.01 to 100000.
    assert sc.plain_decades(1.85, 5.15)
    assert not sc.plain_decades(1.85, 6.15)
    assert not sc.plain_decades(-3.2, 0.5)


def test_a_log_axis_spans_whole_decades_and_labels_them(view):
    view.set_scene(a_scene(xs=(140.0, 900.0, 5000.0, 20000.0), ys=(3.1, 3.6, 4.0, 4.6),
                           log_x=True, log_y=True))
    settle_layout(view)
    (x0, x1), (y0, y1) = view.view_range()
    # The log axis's answer to starting at zero: the decade at or below the least
    # value to the decade at or above the most, with a margin that keeps both end
    # labels (pyqtgraph drops a label that would overhang the axis).
    assert x0 == pytest.approx(2 - 0.05 * 3) and x1 == pytest.approx(5 + 0.05 * 3)
    assert y0 == pytest.approx(0 - 0.05) and y1 == pytest.approx(1 + 0.05)
    ticks, labels = _drawn_ticks(view.plot_item.getAxis("left"))
    # The decades and 2 to 9 between, plus any of 2 to 9 that fall in the margin.
    assert len(ticks) >= 2 + 8
    assert sorted(labels, key=float) == ["1", "10"]
    ticks, labels = _drawn_ticks(view.plot_item.getAxis("bottom"))
    assert len(ticks) >= 4 + 3 * 8
    assert sorted(labels, key=float) == ["100", "1000", "10000", "100000"]


def test_a_log_axis_zoomed_inside_a_decade_keeps_its_labels(view):
    view.set_scene(a_scene(ys=(3.1, 3.6, 4.0, 4.6), log_y=True))
    settle_layout(view)
    view.set_view(view.view_range()[0], (math.log10(3.5), math.log10(3.7)))
    ticks, labels = _drawn_ticks(view.plot_item.getAxis("left"))
    assert len(ticks) >= 3 and len(labels) >= 3
    assert all(3.5 - 1e-9 <= float(label) <= 3.7 + 1e-9 for label in labels)


@pytest.mark.parametrize("axis", ["xs", "ys"])
def test_turning_a_log_axis_off_shows_every_point_again(view, axis):
    """pyqtgraph caps a log axis at 10^308; the linear fit must not be applied
    while the axis is still in log mode, or the points above 308 vanish."""
    values = {axis: (500.0, 900.0, 1500.0, 2100.0)}
    log = {"log_x": True} if axis == "xs" else {"log_y": True}
    view.set_scene(a_scene(**values, **log))
    view.set_scene(a_scene(**values))
    assert flat(view.view_range()) == pytest.approx(flat(view.fitted_range()))


def test_the_card_goes_when_the_pointer_leaves_the_only_nearby_dot(view):
    view.set_scene(a_scene(n=2, xs=(100.0, 1000.0), ys=(1.0, 1.0)))
    settle_layout(view)
    plot_hover(view, view.scene_position(0))
    assert view.hovered_item() == "design 0"
    # Well past the exit radius, inside the plot, and still nearer design 0.
    dot = view.scene_position(0)
    plot_hover(view, QPointF(dot.x() + 150, dot.y() + 100))
    assert view.hovered_item() is None
    assert not view.card.isVisible()


def test_the_key_is_not_rebuilt_for_an_unchanged_signature(view):
    view.set_scene(a_scene(best=0, front=(0, 1, 2, 3)))
    built = list(view.key._dynamic)
    assert built
    # New data, same key signature: the legend widgets survive untouched.
    view.set_scene(a_scene(xs=(10.0, 20.0, 30.0, 40.0), best=2, front=(0, 2)))
    assert len(view.key._dynamic) == len(built)
    assert all(new is old for new, old in zip(view.key._dynamic, built, strict=True))
    # A different key is a different signature and rebuilds the panel.
    view.set_scene(a_scene(colour_key=sc.CategoryKey(
        "Layer", (("Metal1", "#111111"), ("Metal3", "#333333")))))
    assert view.key.texts()[:3] == ["Layer", "Metal1", "Metal3"]
    assert not any(new is old for new in view.key._dynamic for old in built)


def test_key_panel_has_no_fit_button_and_keeps_fit_shortcut(view):
    from PyQt6.QtWidgets import QPushButton

    assert view.key.findChildren(QPushButton) == []
    assert "Double-click or F: fit" in sc.NAVIGATION_HELP


def test_symbol_key_encoding_and_legend_swatches(view):
    assert sc.SYMBOL_SHAPES == ("o", "t1", "s", "d", "x", "+")
    assert "star" not in sc.SYMBOL_SHAPES

    small_map, small_entries = sc.category_symbols(["buf", "inv", "clk"])
    assert [small_map[k] for k in ("buf", "inv", "clk")] == ["o", "t1", "s"]
    assert small_entries == (("buf", "o"), ("inv", "t1"), ("clk", "s"))

    many_cats = [f"d{i}" for i in range(8)]
    big_map, big_entries = sc.category_symbols(many_cats)
    assert [big_map[k] for k in many_cats[:5]] == ["o", "t1", "s", "d", "x"]
    assert all(big_map[k] == "+" for k in many_cats[5:])
    assert big_entries[-1] == ("other (3 more)", "+")

    view.set_scene(a_scene(
        symbols=("o", "t1", "s", "d"),
        symbol_key=sc.SymbolKey("Drive", (("1", "o"), ("2", "t1"), ("4", "s"), ("8", "d"))),
    ))
    texts = view.key.texts()
    assert "Symbol: Drive" in texts
    assert {"1", "2", "4", "8"} <= set(texts)
    assert list(view._dots.data["symbol"]) == ["o", "t1", "s", "d"]

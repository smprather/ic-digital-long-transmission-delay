"""The track plan view and the inline symmetric side-routes editor."""

from dataclasses import replace

import pytest

from longhaul.gui.side_routes import (
    SideRoutesEditor,
    TrackPlanView,
    plan_text,
)
from longhaul.model import default_route, track_geometry
from longhaul.sides import TIMING_LABELS, TIMINGS, SideRoutes


def route(pdk, layer, width_factor=1.0):
    return replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                   layer=layer, width_factor=width_factor)


def test_plan_text_for_the_sketch(pdk):  # Metal1 1.0x, 1.0x
    t = plan_text(track_geometry(pdk.stack, route(pdk, "Metal1")))
    assert (t.space, t.comparison, t.centerlines, t.width) == (
        "0.26 µm", "0.26 µm ≥ 0.18 µm", "0.42 µm", "0.16 µm wire width")


def test_plan_text_exact_fit(pdk):  # Metal1 1.5x
    t = plan_text(track_geometry(pdk.stack, route(pdk, "Metal1", 1.5)))
    assert t.comparison == "0.18 µm = 0.18 µm"


def test_plan_text_skipped_track(pdk):  # Metal2 1.5x
    t = plan_text(track_geometry(pdk.stack, route(pdk, "Metal2", 1.5)))
    assert t.centerlines == "0.96 µm (2 × 0.48 µm)"
    assert t.space == "0.66 µm"


def test_plan_view_draws_every_track_to_scale(qtbot, pdk):
    view = TrackPlanView()
    qtbot.addWidget(view)
    view.resize(560, 300)
    view.set_geometry(track_geometry(pdk.stack, route(pdk, "Metal2", 1.5)))
    xs = view.track_xs()
    assert len(xs) == 5
    left, victim, right = view.wire_rects()
    assert victim.center().x() == pytest.approx(xs[2])
    spacing = xs[1] - xs[0]
    assert victim.width() / spacing == pytest.approx(0.30 / 0.48, rel=0.02)
    assert left.center().x() == pytest.approx(xs[0])
    assert right.center().x() == pytest.approx(xs[4])
    assert "0.66 µm ≥ 0.21 µm" in view.texts()
    assert "0.66 µm" in view.texts()


def test_plan_view_draws_shield_neighbors_at_their_narrow_width(qtbot, pdk):
    view = TrackPlanView()
    qtbot.addWidget(view)
    view.resize(560, 300)
    shielded = replace(route(pdk, "Metal4", 2.0), shielded=True)
    geom = track_geometry(pdk.stack, shielded)
    assert geom.neighbor_width_um == pytest.approx(0.2)
    view.set_geometry(geom)
    left, victim, right = view.wire_rects()
    assert victim.width() == pytest.approx(0.4 * (victim.width() / 0.4))
    # The shield rects are half the victim's width on both sides.
    assert left.width() == pytest.approx(right.width())
    assert left.width() / victim.width() == pytest.approx(0.5, rel=0.02)


def test_plan_view_shows_an_error_instead_of_a_drawing(qtbot):
    view = TrackPlanView()
    qtbot.addWidget(view)
    message = "layer: M2 has no track pitch across its vertical routes in the tech LEF"
    view.set_geometry(None, message)
    assert view.texts() == (message,)
    assert view.track_xs() == ()


def test_editor_round_trips(qtbot):
    editor = SideRoutesEditor()
    qtbot.addWidget(editor)
    emitted = []
    editor.changed.connect(lambda: emitted.append(1))
    entered = SideRoutes(12.5, mode="same", phase_deg=90.0, stagger=0.25)
    editor.set_settings(entered)
    assert emitted == []
    assert editor.settings() == entered
    assert editor.shielded() is False
    editor.set_settings(entered, shielded=True)
    assert editor.shielded() is True and emitted == []


def test_mode_enables_its_fields(qtbot):
    editor = SideRoutesEditor()
    qtbot.addWidget(editor)

    combo = editor.mode_combo
    combo.setCurrentIndex(combo.findData("static0"))
    assert not editor.phase_spin.isEnabled()
    assert editor.stagger_spin.isEnabled()
    combo.setCurrentIndex(combo.findData("same"))
    assert editor.phase_spin.isEnabled()
    assert editor.stagger_spin.isEnabled()
    combo.setCurrentIndex(combo.findData("opposite"))
    assert editor.phase_spin.isEnabled() and editor.stagger_spin.isEnabled()


def test_shielded_checkbox_disables_the_switching_group_and_never_hides_it(qtbot):
    editor = SideRoutesEditor()
    qtbot.addWidget(editor)
    emitted = []
    editor.changed.connect(lambda: emitted.append(1))
    assert editor.shielded_check.text() == "Shielded"
    assert editor.shielded_check.isVisibleTo(editor)
    editor.shielded_check.setChecked(True)
    assert editor.shielded() is True
    assert emitted == [1]
    for widget in (editor.mode_combo, editor.phase_spin, editor.stagger_spin,
                   editor.timing_combo):
        assert not widget.isEnabled()
        assert widget.isVisibleTo(editor)
    # Period still applies to a shielded route's cycle windows.
    assert editor.period_spin.isEnabled()
    editor.shielded_check.setChecked(False)
    assert emitted == [1, 1]
    assert editor.mode_combo.isEnabled() and editor.timing_combo.isEnabled()
    assert editor.phase_spin.isEnabled() and editor.stagger_spin.isEnabled()
    # An external lock keeps the group greyed while visible.
    editor.set_switching_enabled(False)
    assert not editor.mode_combo.isEnabled()
    assert editor.mode_combo.isVisibleTo(editor)
    editor.set_switching_enabled(True)
    assert editor.mode_combo.isEnabled()


def test_editing_emits_changed(qtbot):
    editor = SideRoutesEditor()
    qtbot.addWidget(editor)
    emitted = []
    editor.changed.connect(lambda: emitted.append(1))
    editor.period_spin.setValue(30.0)
    assert emitted == [1]
    combo = editor.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    assert emitted == [1, 1]


def test_editor_tooltips(qtbot):
    editor = SideRoutesEditor()
    qtbot.addWidget(editor)

    mode_tip = ("What both neighbor wires do: switch with the victim, switch "
                "against it, or hold low. A grounded shield is the Shielded "
                "checkbox above.")
    phase_tip = ("Delay of the neighbor's edges after the victim's, as a "
                 "fraction of the period: 180° is half a period.")
    stagger_tip = ("Shift of the neighbor's repeaters toward B, as a fraction "
                   "of a stage. Polarity is set at A, so in an inverter chain "
                   "the stretch before a shifted repeater switches with the "
                   "victim's wire.")
    assert editor.mode_combo.toolTip() == mode_tip
    assert editor.phase_spin.toolTip() == phase_tip
    assert editor.stagger_spin.toolTip() == stagger_tip
    assert "Shielded" == editor.shielded_check.text()
    assert "minimum-width" in editor.shielded_check.toolTip()
    assert editor.period_spin.toolTip() == (
        "Switching period of the victim and its neighbors. Half of it must "
        "exceed the input ramp; a stage count that cannot settle inside a "
        "half-period is reported infeasible.")


def test_the_side_editor_offers_neighbor_timing(qtbot):
    from PyQt6.QtWidgets import QLabel

    editor = SideRoutesEditor()
    qtbot.addWidget(editor)
    assert [editor.timing_combo.itemText(i)
            for i in range(editor.timing_combo.count())] == \
        [TIMING_LABELS[t] for t in TIMINGS]
    assert [editor.timing_combo.itemData(i)
            for i in range(editor.timing_combo.count())] == list(TIMINGS)
    assert "Timing" in [w.text() for w in editor.findChildren(QLabel)]
    assert editor.timing_combo.toolTip() == (
        "Launched together: every route starts at A at the same time and the "
        "simulation decides where the edges meet. This is the real answer for a "
        "bus whose bits launch together.\n\n"
        "Re-aligned at every stage: each neighbor repeater is triggered by a "
        "copy of the victim's signal at the same stage (inverted for opposite "
        "polarity), so the aggressor edges meet the victim's at every stage, as "
        "STA assumes when timing windows overlap. Not physical: use it to see "
        "why STA reports more crosstalk delay than SPICE. Needs phase and "
        "stagger at 0.")
    # Typed phase/stagger; aligned zeroes them and launched restores them.
    editor.phase_spin.setValue(45.0)
    editor.stagger_spin.setValue(0.3)
    editor.timing_combo.setCurrentIndex(editor.timing_combo.findData("aligned"))
    assert editor.settings().timing == "aligned"
    assert editor.settings().phase_deg == 0.0
    assert editor.settings().stagger == 0.0
    assert not editor.phase_spin.isEnabled()
    assert not editor.stagger_spin.isEnabled()
    editor.timing_combo.setCurrentIndex(editor.timing_combo.findData("launched"))
    assert editor.settings().timing == "launched"
    assert editor.phase_spin.isEnabled() and editor.stagger_spin.isEnabled()
    assert editor.phase_spin.value() == 45.0
    assert editor.stagger_spin.value() == 0.3
    # A static0 neighbor is untouched by aligned timing: only phase is disabled.
    combo = editor.mode_combo
    combo.setCurrentIndex(combo.findData("static0"))
    editor.stagger_spin.setValue(0.25)
    editor.timing_combo.setCurrentIndex(editor.timing_combo.findData("aligned"))
    assert editor.settings().mode == "static0"
    assert editor.settings().effective().phase_deg == 0.0
    assert editor.settings().stagger == 0.25
    assert not editor.phase_spin.isEnabled()
    assert editor.stagger_spin.isEnabled()


def test_plan_view_only_when_asked(qtbot):
    plain = SideRoutesEditor()
    qtbot.addWidget(plain)
    assert plain.plan_view is None
    with_plan = SideRoutesEditor(plan=True)
    qtbot.addWidget(with_plan)
    assert isinstance(with_plan.plan_view, TrackPlanView)


def test_plan_view_paints_dashed_track_lines_on_top_of_wires(qtbot):
    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtWidgets import QApplication

    from longhaul.gui.theme import current_theme, install_theme
    from longhaul.model import TrackGeometry

    app = QApplication.instance()
    assert isinstance(app, QApplication)
    prev_theme = current_theme().name
    try:
        install_theme(app, "racing")
        view = TrackPlanView()
        qtbot.addWidget(view)
        view.resize(360, 230)
        geom = TrackGeometry(
            layer="Metal4", direction="horizontal", pitch_um=0.48, offset_um=0.0,
            width_um=0.20, min_space_um=0.21, tracks=2, space_um=0.76,
        )
        view.set_geometry(geom)
        img = QImage(view.size(), QImage.Format.Format_ARGB32)
        img.fill(QColor(current_theme().window))
        view.render(img)

        expected_red = QColor(current_theme().tab_selected_border)
        left_rect, victim_rect, _right_rect = view.wire_rects()
        y_top = int(left_rect.top()) + 1
        y_bot = int(left_rect.bottom()) - 1
        def _is_red(color: QColor) -> bool:
            return (abs(color.red() - expected_red.red()) <= 12
                    and abs(color.green() - expected_red.green()) <= 12
                    and abs(color.blue() - expected_red.blue()) <= 12)

        for x in view.track_xs():
            xi = round(x)
            # Sample down the track line: must have both red dashes (at least 2px
            # wide) AND gaps so it is dashed rather than solid, and visible on
            # top of the yellow victim, navy neighbors, and empty skipped tracks.
            red_ys = [
                y for y in range(y_top, y_bot)
                if _is_red(img.pixelColor(xi, y))
            ]
            non_red_ys = [
                y for y in range(y_top, y_bot)
                if not _is_red(img.pixelColor(xi, y))
            ]
            assert len(red_ys) >= 10, f"missing red track dashes at x={xi}"
            assert len(non_red_ys) >= 10, f"track line at x={xi} is not dashed"
            # Verify >= 2 px line width on a dash pixel.
            mid_dash_y = red_ys[len(red_ys) // 2]
            band = [_is_red(img.pixelColor(xi + dx, mid_dash_y))
                    for dx in (-1, 0, 1)]
            assert sum(band) >= 2
        # Never extends above or below the wire band (no text collision).
        above_y = int(left_rect.top()) - 3
        below_y = int(left_rect.bottom()) + 3
        assert img.pixelColor(round(victim_rect.center().x()), above_y) != expected_red
        assert img.pixelColor(round(victim_rect.center().x()), below_y) != expected_red
    finally:
        install_theme(app, prev_theme)

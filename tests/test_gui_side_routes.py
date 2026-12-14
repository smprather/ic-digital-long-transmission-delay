"""The track plan view and the side-routes dialog."""

from dataclasses import replace

import pytest

from longhaul.gui.side_routes import (
    SideRoutesDialog,
    TrackPlanView,
    plan_text,
)
from longhaul.model import default_route, track_geometry
from longhaul.sides import TIMING_LABELS, TIMINGS, Aggressor, SideRoutes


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


def test_plan_view_shows_an_error_instead_of_a_drawing(qtbot):
    view = TrackPlanView()
    qtbot.addWidget(view)
    message = "layer: M2 has no track pitch across its vertical routes in the tech LEF"
    view.set_geometry(None, message)
    assert view.texts() == (message,)
    assert view.track_xs() == ()


def test_dialog_is_modeless_and_round_trips(qtbot):
    dialog = SideRoutesDialog()
    qtbot.addWidget(dialog)
    assert not dialog.isModal()
    emitted = []
    dialog.changed.connect(lambda: emitted.append(1))
    entered = SideRoutes(False, 12.5, Aggressor("same", 90.0, 0.25), Aggressor("shield"))
    dialog.set_settings(entered)
    assert emitted == []
    assert dialog.settings() == entered


def test_mode_enables_its_fields(qtbot):
    dialog = SideRoutesDialog()
    qtbot.addWidget(dialog)

    def pick(side, mode):
        combo = dialog.mode_combo[side]
        combo.setCurrentIndex(combo.findData(mode))

    pick("left", "shield")
    assert not dialog.phase_spin["left"].isEnabled()
    assert not dialog.stagger_spin["left"].isEnabled()
    pick("left", "static0")
    assert not dialog.phase_spin["left"].isEnabled()
    assert dialog.stagger_spin["left"].isEnabled()
    pick("left", "same")
    assert dialog.phase_spin["left"].isEnabled()
    assert dialog.stagger_spin["left"].isEnabled()


def test_editing_emits_changed(qtbot):
    dialog = SideRoutesDialog()
    qtbot.addWidget(dialog)
    emitted = []
    dialog.changed.connect(lambda: emitted.append(1))
    dialog.period_spin.setValue(30.0)
    assert emitted == [1]
    combo = dialog.mode_combo["right"]
    combo.setCurrentIndex(combo.findData("same"))
    assert emitted == [1, 1]


def test_dialog_tooltips(qtbot):
    dialog = SideRoutesDialog()
    qtbot.addWidget(dialog)

    mode_tip = ("What the neighbor wire does: switch with the victim, switch "
                "against it, hold low, or act as a grounded shield tied down "
                "every shield_tap_um.")
    phase_tip = ("Delay of this neighbor's edges after the victim's, as a "
                 "fraction of the period: 180° is half a period.")
    stagger_tip = ("Shift of this neighbor's repeaters toward B, as a fraction "
                   "of a stage. Polarity is set at A, so in an inverter chain "
                   "the stretch before a shifted repeater switches with the "
                   "victim's wire.")
    for side in ("left", "right"):
        assert dialog.mode_combo[side].toolTip() == mode_tip
        assert dialog.phase_spin[side].toolTip() == phase_tip
        assert dialog.stagger_spin[side].toolTip() == stagger_tip
    assert dialog.period_spin.toolTip() == (
        "Switching period of the victim and its neighbors. Half of it must "
        "exceed the input ramp; a stage count that cannot settle inside a "
        "half-period is reported infeasible.")


def test_the_side_dialog_offers_neighbor_timing(qtbot):
    from PyQt6.QtWidgets import QLabel

    dialog = SideRoutesDialog()
    qtbot.addWidget(dialog)
    assert [dialog.timing_combo.itemText(i)
            for i in range(dialog.timing_combo.count())] == \
        [TIMING_LABELS[t] for t in TIMINGS]
    assert [dialog.timing_combo.itemData(i)
            for i in range(dialog.timing_combo.count())] == list(TIMINGS)
    assert "Neighbor timing" in [w.text() for w in dialog.findChildren(QLabel)]
    assert dialog.timing_combo.toolTip() == (
        "Launched together: every route starts at A at the same time and the "
        "simulation decides where the edges meet. This is the real answer for a "
        "bus whose bits launch together.\n\n"
        "Re-aligned at every stage: each neighbor repeater is triggered by a "
        "copy of the victim's signal at the same stage (inverted for opposite "
        "polarity), so the aggressor edges meet the victim's at every stage, as "
        "STA assumes when timing windows overlap. Not physical: use it to see "
        "why STA reports more crosstalk delay than SPICE. Needs phase and "
        "stagger at 0.")
    # Typed phase/stagger on switching sides, and a static0 right side.
    dialog.phase_spin["left"].setValue(45.0)
    dialog.stagger_spin["left"].setValue(0.3)
    right_mode = dialog.mode_combo["right"]
    right_mode.setCurrentIndex(right_mode.findData("static0"))
    dialog.stagger_spin["right"].setValue(0.25)

    dialog.timing_combo.setCurrentIndex(dialog.timing_combo.findData("aligned"))
    assert dialog.settings().timing == "aligned"
    assert dialog.settings().left.phase_deg == 0.0
    assert dialog.settings().left.stagger == 0.0
    assert not dialog.phase_spin["left"].isEnabled()
    assert not dialog.stagger_spin["left"].isEnabled()
    assert dialog.stagger_spin["right"].isEnabled()  # static0 side untouched
    assert dialog.settings().right.stagger == 0.25

    dialog.timing_combo.setCurrentIndex(dialog.timing_combo.findData("launched"))
    assert dialog.settings().timing == "launched"
    assert dialog.phase_spin["left"].isEnabled()
    assert dialog.stagger_spin["left"].isEnabled()
    assert dialog.phase_spin["left"].value() == 45.0
    assert dialog.stagger_spin["left"].value() == 0.3
    assert dialog.settings().left == Aggressor("opposite", 45.0, 0.3)


def test_plan_view_only_when_asked(qtbot):
    plain = SideRoutesDialog()
    qtbot.addWidget(plain)
    assert plain.plan_view is None
    with_plan = SideRoutesDialog(plan=True)
    qtbot.addWidget(with_plan)
    assert isinstance(with_plan.plan_view, TrackPlanView)

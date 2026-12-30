"""The routing-track plan view and the inline side-routes settings editor."""

from dataclasses import dataclass

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPalette, QPen
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui import format as gui_format
from longhaul.gui.theme import current_theme
from longhaul.gui.widgets import SIDE_ROUTES_HELP
from longhaul.model import TrackGeometry
from longhaul.sides import (
    MODE_LABELS,
    MODES,
    TIMING_LABELS,
    TIMINGS,
    SideRoutes,
)

TIMING_TOOLTIP = (
    "Launched together: every route starts at A at the same time and the "
    "simulation decides where the edges meet. This is the real answer for a "
    "bus whose bits launch together.\n\n"
    "Re-aligned at every stage: each neighbor repeater is triggered by a "
    "copy of the victim's signal at the same stage (inverted for opposite "
    "polarity), so the aggressor edges meet the victim's at every stage, as "
    "STA assumes when timing windows overlap. Not physical: use it to see "
    "why STA reports more crosstalk delay than SPICE. Needs phase and "
    "stagger at 0.")


def format_um(value: float) -> str:
    return gui_format.format_um(value)


@dataclass(frozen=True)
class PlanText:
    space: str
    comparison: str
    centerlines: str
    width: str


def plan_text(geometry: TrackGeometry) -> PlanText:
    centerlines = format_um(geometry.tracks * geometry.pitch_um)
    if geometry.tracks > 1:
        centerlines += f" ({geometry.tracks} × {format_um(geometry.pitch_um)})"
    return PlanText(
        space=format_um(geometry.space_um),
        comparison=(f"{format_um(geometry.space_um)} "
                    f"{'=' if geometry.exact else '≥'} {format_um(geometry.min_space_um)}"),
        centerlines=centerlines,
        width=f"{format_um(geometry.width_um)} wire width")


class TrackPlanView(QWidget):
    """The cross-route track layout: victim and both neighbors to scale."""

    _MARGIN_X = 44.0
    _WIRE_TOP = 32.0
    _BELOW_WIRES = 114.0  # space reserved under the wires for dimensions

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._geometry: TrackGeometry | None = None
        self._error: str | None = None
        self.setMinimumSize(320, 230)

    def set_geometry(self, geometry: TrackGeometry | None,
                     error: str | None = None) -> None:
        self._geometry = geometry
        self._error = error
        self.update()

    def texts(self) -> tuple[str, ...]:
        if self._error is not None:
            return (self._error,)
        if self._geometry is None:
            return ()
        text = plan_text(self._geometry)
        return (text.centerlines, text.centerlines,
                "Left neighbor", "Victim", "Right neighbor",
                text.space, text.space, text.comparison, text.width)

    def _scale(self) -> tuple[float, float] | None:
        """(center x in px, px per µm) fitting the whole span in the width."""
        if self._geometry is None:
            return None
        g = self._geometry
        span = 2 * g.tracks * g.pitch_um + g.width_um
        available = max(self.width() - 2 * self._MARGIN_X, 1.0)
        return (self.width() / 2, available / span)

    def track_xs(self) -> tuple[float, ...]:
        scaled = self._scale()
        if scaled is None or self._geometry is None:
            return ()
        center, scale = scaled
        g = self._geometry
        return tuple(center + i * g.pitch_um * scale
                     for i in range(-g.tracks, g.tracks + 1))

    def wire_rects(self) -> tuple[QRectF, QRectF, QRectF]:
        scaled = self._scale()
        if scaled is None or self._geometry is None:
            return (QRectF(), QRectF(), QRectF())
        center, scale = scaled
        g = self._geometry
        neighbor_width = (g.neighbor_width_um if g.neighbor_width_um is not None
                          else g.width_um)
        top = self._WIRE_TOP
        bottom = max(float(self.height()) - self._BELOW_WIRES, top + 10)
        rects = []
        for track, width in ((-g.tracks, neighbor_width), (0, g.width_um),
                             (g.tracks, neighbor_width)):
            cx = center + track * g.pitch_um * scale
            width_px = width * scale
            rects.append(QRectF(cx - width_px / 2, top, width_px, bottom - top))
        return (rects[0], rects[1], rects[2])

    def paintEvent(self, a0) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._error is not None:
            painter.setPen(self.palette().color(QPalette.ColorRole.BrightText))
            painter.drawText(QRectF(10, 10, self.width() - 20, self.height() - 20),
                             Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                             self._error)
            painter.end()
            return
        if self._geometry is None:
            painter.end()
            return
        g = self._geometry
        text = plan_text(g)
        theme = current_theme()
        left_rect, victim_rect, right_rect = self.wire_rects()
        xs = self.track_xs()
        # The three wires at their true widths.
        painter.setPen(QPen(QColor(theme.border)))
        for rect, fill in ((left_rect, theme.selection), (victim_rect, theme.accent),
                           (right_rect, theme.selection)):
            painter.setBrush(QColor(fill))
            painter.drawRect(rect)
        # Routing track centerlines painted on top of the wire band (bounded to
        # the wire height so they never collide with labels/dimensions above or
        # below). Racing uses its red accent; other themes fall back to a
        # contrasting red that reads clearly over both victim and neighbor fills.
        track_color = (
            theme.tab_selected_border
            if theme.tab_selected_border != theme.accent
            else theme.plot.failed
        )
        pen = QPen(QColor(track_color))
        pen.setWidthF(2.0)
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        pen.setDashPattern([3.0, 2.0])
        painter.setPen(pen)
        for x in xs:
            rx = float(round(x))
            painter.drawLine(QPointF(rx, left_rect.top()), QPointF(rx, left_rect.bottom()))
        palette = self.palette()
        ink = QPen(palette.color(QPalette.ColorRole.WindowText))
        muted_color = palette.color(QPalette.ColorRole.PlaceholderText)
        surface = palette.color(QPalette.ColorRole.Window)
        if muted_color.alpha() == 0 or abs(muted_color.lightness() - surface.lightness()) < 85:
            muted_color = ink.color()
        muted = QPen(muted_color)
        bottom = left_rect.bottom()

        def label(drawn: str, cx: float, y: float, width: float = 220.0) -> None:
            painter.setPen(ink)
            painter.drawText(QRectF(cx - width / 2, y, width, 16),
                             Qt.AlignmentFlag.AlignCenter, drawn)

        def dimension(x1: float, x2: float, y: float) -> None:
            painter.setPen(muted)
            painter.drawLine(QPointF(x1, y), QPointF(x2, y))
            for x in (x1, x2):
                painter.drawLine(QPointF(x, y - 3), QPointF(x, y + 3))

        # Centerline to centerline above the wires, on each side.
        dimension(left_rect.center().x(), victim_rect.center().x(), 24)
        dimension(victim_rect.center().x(), right_rect.center().x(), 24)
        left_mid = (left_rect.center().x() + xs[len(xs) // 2]) / 2
        right_mid = (victim_rect.center().x() + right_rect.center().x()) / 2
        fm = painter.fontMetrics()
        if fm.horizontalAdvance(text.centerlines) + 12 <= (right_mid - left_mid):
            label(text.centerlines, left_mid, 2, max(80.0, right_mid - left_mid - 4))
            label(text.centerlines, right_mid, 2, max(80.0, right_mid - left_mid - 4))
        else:
            # Both spans are symmetric; center one label when two would collide.
            label(text.centerlines, victim_rect.center().x(), 2,
                  max(220.0, self.width() - 16.0))
        # Captions under each wire.
        label("Left neighbor", left_rect.center().x(), bottom + 4, 160)
        label("Victim", victim_rect.center().x(), bottom + 4, 160)
        label("Right neighbor", right_rect.center().x(), bottom + 4, 160)
        # Wire edge to wire edge in each space.
        dimension(left_rect.right(), victim_rect.left(), bottom + 28)
        dimension(victim_rect.right(), right_rect.left(), bottom + 28)
        space_left_mid = (left_rect.right() + victim_rect.left()) / 2
        space_right_mid = (victim_rect.right() + right_rect.left()) / 2
        if fm.horizontalAdvance(text.space) + 12 <= (space_right_mid - space_left_mid):
            label(text.space, space_left_mid, bottom + 32)
            label(text.space, space_right_mid, bottom + 32)
        else:
            label(text.space, victim_rect.center().x(), bottom + 32,
                  max(220.0, self.width() - 16.0))
        # The requested clearance from each victim edge.
        scaled = self._scale()
        clearance_px = g.min_space_um * scaled[1] if scaled is not None else 0
        dimension(victim_rect.left() - clearance_px, victim_rect.left(), bottom + 58)
        dimension(victim_rect.right(), victim_rect.right() + clearance_px, bottom + 58)
        label(text.comparison, victim_rect.center().x(), bottom + 62, 260)
        # The victim's own width.
        dimension(victim_rect.left(), victim_rect.right(), bottom + 86)
        label(text.width, victim_rect.center().x(), bottom + 90, 220)
        painter.end()


class _Combo(QComboBox):
    """A single combo that still accepts the old `["left"]` name, so callers and
    tests written for the two-sided editor keep working."""

    def __getitem__(self, _key):
        return self


class _Spin(QDoubleSpinBox):
    def __getitem__(self, _key):
        return self


class SideRoutesEditor(QWidget):
    """Inline neighbor settings editor shared by all three tabs.

    One symmetric aggressor applies to both sides; a Shielded checkbox replaces
    the switching settings with grounded shields on both sides.
    """

    changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None, *, plan: bool = False) -> None:
        super().__init__(parent)
        self.setAccessibleName("Side routes")
        self.setToolTip(SIDE_ROUTES_HELP)
        self._switching_enabled = True
        # Phase/stagger values typed before aligned timing zeroed them, kept
        # so switching back to launched restores them.
        self._saved_phase_stagger: tuple[float, float] | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.shielded_check = QCheckBox("Shielded", self)
        self.shielded_check.setToolTip(
            "Ground the neighbors on both sides as 1x minimum-width shield wires "
            "tied down every shield_tap_um. The neighbor switching settings do "
            "not apply while shielded.")
        self.shielded_check.toggled.connect(self._on_shielded_toggled)
        layout.addWidget(self.shielded_check)

        sides_grid = QGridLayout()
        sides_grid.setContentsMargins(0, 0, 0, 0)
        sides_grid.setHorizontalSpacing(6)
        sides_grid.setVerticalSpacing(4)
        sides_grid.setColumnStretch(0, 0)
        sides_grid.setColumnStretch(1, 1)

        mode_tip = (
            "What both neighbor wires do: switch with the victim, switch "
            "against it, or hold low. A grounded shield is the Shielded "
            "checkbox above.")
        phase_tip = (
            "Delay of the neighbor's edges after the victim's, as a "
            "fraction of the period: 180° is half a period.")
        stagger_tip = (
            "Shift of the neighbor's repeaters toward B, as a fraction "
            "of a stage. Polarity is set at A, so in an inverter chain "
            "the stretch before a shifted repeater switches with the "
            "victim's wire.")

        for row, text in ((0, "Mode"), (1, "Phase lag"), (2, "Stagger")):
            sides_grid.addWidget(QLabel(text, self), row, 0)

        self.mode_combo = _Combo(self)
        self.mode_combo.setToolTip(mode_tip)
        self.mode_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for mode in MODES:
            self.mode_combo.addItem(MODE_LABELS[mode], mode)
        sides_grid.addWidget(self.mode_combo, 0, 1)
        self.mode_combo.currentIndexChanged.connect(lambda _i: self._mode_changed())
        self.phase_spin = _Spin(self)
        self.phase_spin.setToolTip(phase_tip)
        self.phase_spin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.phase_spin.setRange(0.0, 180.0)
        self.phase_spin.setDecimals(2)
        self.phase_spin.setSingleStep(5.0)
        self.phase_spin.setSuffix(" °")
        self.phase_spin.valueChanged.connect(lambda _v: self.changed.emit())
        sides_grid.addWidget(self.phase_spin, 1, 1)
        self.stagger_spin = _Spin(self)
        self.stagger_spin.setToolTip(stagger_tip)
        self.stagger_spin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.stagger_spin.setRange(0.0, 0.5)
        self.stagger_spin.setDecimals(3)
        self.stagger_spin.setSingleStep(0.05)
        self.stagger_spin.setSuffix(" × stage")
        self.stagger_spin.valueChanged.connect(lambda _v: self.changed.emit())
        sides_grid.addWidget(self.stagger_spin, 2, 1)
        layout.addLayout(sides_grid)

        shared_grid = QGridLayout()
        shared_grid.setContentsMargins(0, 0, 0, 0)
        shared_grid.setHorizontalSpacing(6)
        shared_grid.setVerticalSpacing(4)
        shared_grid.setColumnStretch(0, 0)
        shared_grid.setColumnStretch(1, 1)

        self.timing_combo = _Combo(self)
        self.timing_combo.setToolTip(TIMING_TOOLTIP)
        self.timing_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for timing in TIMINGS:
            self.timing_combo.addItem(TIMING_LABELS[timing], timing)
        self.timing_combo.currentIndexChanged.connect(lambda _i: self._timing_changed())
        timing_label = QLabel("Timing", self)
        timing_label.setBuddy(self.timing_combo)
        shared_grid.addWidget(timing_label, 0, 0)
        shared_grid.addWidget(self.timing_combo, 0, 1)

        self._period_scale = 1.0
        self.period_spin = _Spin(self)
        self.period_spin.setToolTip(
            "Switching period of the victim and its neighbors. Half of it must "
            "exceed the input ramp; a stage count that cannot settle inside a "
            "half-period is reported infeasible.")
        self.period_spin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._apply_period_unit(preserve_value=False)
        self.period_spin.valueChanged.connect(lambda _v: self.changed.emit())
        period_label = QLabel("Period", self)
        period_label.setBuddy(self.period_spin)
        shared_grid.addWidget(period_label, 1, 0)
        shared_grid.addWidget(self.period_spin, 1, 1)
        layout.addLayout(shared_grid)

        # Keep the compatibility mapping names from the old two-sided editor.
        self.mode_combo_map = self.mode_combo
        self.phase_spin_map = self.phase_spin
        self.stagger_spin_map = self.stagger_spin

        self.plan_view: TrackPlanView | None = TrackPlanView(self) if plan else None
        if self.plan_view is not None:
            layout.addWidget(self.plan_view)
        self.set_settings(SideRoutes())

    def shielded(self) -> bool:
        return self.shielded_check.isChecked()

    def set_shielded(self, value: bool) -> None:
        """Set the Shielded checkbox without emitting `changed`."""
        self.shielded_check.blockSignals(True)
        try:
            self.shielded_check.setChecked(bool(value))
        finally:
            self.shielded_check.blockSignals(False)
        self._sync_timing_fields()

    def set_shielded_editable(self, enabled: bool) -> None:
        self.shielded_check.setEnabled(bool(enabled))

    def set_switching_enabled(self, enabled: bool) -> None:
        """External enablement: tabs lock the switching group when shielded is
        fixed true; it stays visible and disabled."""
        self._switching_enabled = bool(enabled)
        self._update_fields()

    def _on_shielded_toggled(self, _checked: bool) -> None:
        self._update_fields()
        self.changed.emit()

    def _mode_changed(self) -> None:
        self._sync_timing_fields()
        self.changed.emit()

    def _timing_changed(self) -> None:
        self._sync_timing_fields()
        self.changed.emit()

    def _sync_timing_fields(self) -> None:
        """Zero phase/stagger under aligned timing, keeping the typed values to
        restore when launched timing (or a non-switching mode) returns; then
        refresh which fields are enabled."""
        aligned = self.timing_combo.currentData() == "aligned"
        switching = self.mode_combo.currentData() in ("same", "opposite")
        if aligned and switching:
            if self._saved_phase_stagger is None:
                self._saved_phase_stagger = (
                    self.phase_spin.value(), self.stagger_spin.value())
            self.phase_spin.setValue(0.0)
            self.stagger_spin.setValue(0.0)
        elif self._saved_phase_stagger is not None:
            phase, stagger = self._saved_phase_stagger
            self._saved_phase_stagger = None
            self.phase_spin.setValue(phase)
            self.stagger_spin.setValue(stagger)
        self._update_fields()

    def _update_fields(self, *_args) -> None:
        shielded = self.shielded()
        active = self._switching_enabled and not shielded
        mode = self.mode_combo.currentData()
        switching = mode in ("same", "opposite")
        aligned_switching = (self.timing_combo.currentData() == "aligned"
                             and switching)
        self.mode_combo.setEnabled(active)
        self.timing_combo.setEnabled(active)
        self.phase_spin.setEnabled(active and switching and not aligned_switching)
        self.stagger_spin.setEnabled(
            active and mode in ("same", "opposite", "static0")
            and not aligned_switching)

    def _apply_period_unit(self, *, preserve_value: bool) -> None:
        units = gui_format.current_units()
        new_scale = units.input_time_scale
        new_unit = units.input_time_unit
        period_ns = (
            self.period_spin.value() / self._period_scale if preserve_value else 0.0
        )
        self.period_spin.blockSignals(True)
        try:
            self._period_scale = new_scale
            if new_unit == "ps":
                self.period_spin.setRange(0.0, 1_000_000_000.0)
                self.period_spin.setDecimals(1)
                self.period_spin.setSingleStep(1000.0)
                self.period_spin.setSuffix(" ps")
            else:
                self.period_spin.setRange(0.0, 1_000_000.0)
                self.period_spin.setDecimals(3)
                self.period_spin.setSingleStep(1.0)
                self.period_spin.setSuffix(" ns")
            if preserve_value:
                self.period_spin.setValue(period_ns * self._period_scale)
        finally:
            self.period_spin.blockSignals(False)

    def refresh_units(self) -> None:
        """Update the Period spinbox suffix/scale for the active global time unit."""
        self._apply_period_unit(preserve_value=True)

    def settings(self) -> SideRoutes:
        timing = self.timing_combo.currentData()
        mode = self.mode_combo.currentData()
        if timing == "aligned" and mode in ("same", "opposite"):
            phase, stagger = 0.0, 0.0
        else:
            phase, stagger = self.phase_spin.value(), self.stagger_spin.value()
        return SideRoutes(period_ns=self.period_spin.value() / self._period_scale,
                          timing=timing, mode=mode, phase_deg=phase, stagger=stagger)

    def set_settings(self, sides: SideRoutes,
                     shielded: bool | None = None) -> None:
        """Fill the controls without emitting `changed`.

        `shielded` updates the checkbox when given; None leaves it as set."""
        widgets: list[QWidget] = [
            self.period_spin, self.timing_combo, self.mode_combo,
            self.phase_spin, self.stagger_spin,
        ]
        if shielded is not None:
            widgets.append(self.shielded_check)
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.period_spin.setValue(sides.period_ns * self._period_scale)
            timing_index = self.timing_combo.findData(sides.timing)
            if timing_index >= 0:
                self.timing_combo.setCurrentIndex(timing_index)
            index = self.mode_combo.findData(sides.mode)
            if index >= 0:
                self.mode_combo.setCurrentIndex(index)
            self.phase_spin.setValue(sides.phase_deg)
            self.stagger_spin.setValue(sides.stagger)
            if shielded is not None:
                self.shielded_check.setChecked(bool(shielded))
            self._saved_phase_stagger = None
            self._sync_timing_fields()
        finally:
            for widget in widgets:
                widget.blockSignals(False)

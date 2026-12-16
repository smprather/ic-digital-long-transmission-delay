"""The routing-track plan view and the inline side-routes settings editor."""

from dataclasses import dataclass

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPalette, QPen
from PyQt6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui import format as gui_format
from longhaul.gui import theme
from longhaul.gui.widgets import SIDE_ROUTES_HELP
from longhaul.model import TrackGeometry
from longhaul.sides import (
    MODE_LABELS,
    MODES,
    TIMING_LABELS,
    TIMINGS,
    Aggressor,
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
        width_px = g.width_um * scale
        top = self._WIRE_TOP
        bottom = max(float(self.height()) - self._BELOW_WIRES, top + 10)
        rects = []
        for track in (-g.tracks, 0, g.tracks):
            cx = center + track * g.pitch_um * scale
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
        left_rect, victim_rect, right_rect = self.wire_rects()
        xs = self.track_xs()
        # Track centerlines, dashed, behind the wires.
        pen = QPen(QColor(theme.BORDER))
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        for x in xs:
            painter.drawLine(QPointF(x, left_rect.top()), QPointF(x, left_rect.bottom()))
        # The three wires at their true widths.
        painter.setPen(QPen(QColor(theme.BORDER)))
        for rect, fill in ((left_rect, theme.SELECTION), (victim_rect, theme.ACCENT),
                           (right_rect, theme.SELECTION)):
            painter.setBrush(QColor(fill))
            painter.drawRect(rect)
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


class SideRoutesEditor(QWidget):
    """Inline neighbor settings editor shared by all three tabs."""

    changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None, *, plan: bool = False) -> None:
        super().__init__(parent)
        self.setAccessibleName("Side routes")
        self.setToolTip(SIDE_ROUTES_HELP)
        self.mode_combo: dict[str, QComboBox] = {}
        self.phase_spin: dict[str, QDoubleSpinBox] = {}
        self.stagger_spin: dict[str, QDoubleSpinBox] = {}
        # Phase/stagger values typed before aligned timing zeroed them, kept
        # so switching back to launched restores them.
        self._saved_phase_stagger: dict[str, tuple[float, float]] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        sides_grid = QGridLayout()
        sides_grid.setContentsMargins(0, 0, 0, 0)
        sides_grid.setHorizontalSpacing(6)
        sides_grid.setVerticalSpacing(4)
        sides_grid.setColumnStretch(0, 0)
        sides_grid.setColumnStretch(1, 1)
        sides_grid.setColumnStretch(2, 1)

        for row, label in ((1, "Mode"), (2, "Phase lag"), (3, "Stagger")):
            sides_grid.addWidget(QLabel(label, self), row, 0)

        mode_tip = (
            "What the neighbor wire does: switch with the victim, switch "
            "against it, hold low, or act as a grounded shield tied down "
            "every shield_tap_um.")
        phase_tip = (
            "Delay of this neighbor's edges after the victim's, as a "
            "fraction of the period: 180° is half a period.")
        stagger_tip = (
            "Shift of this neighbor's repeaters toward B, as a fraction "
            "of a stage. Polarity is set at A, so in an inverter chain "
            "the stretch before a shifted repeater switches with the "
            "victim's wire.")

        for col, (side, title) in enumerate(
                (("left", "Left neighbor"), ("right", "Right neighbor")), start=1):
            heading = QLabel(title, self)
            heading.setProperty("role", "muted")
            sides_grid.addWidget(heading, 0, col)

            combo = QComboBox(self)
            combo.setToolTip(mode_tip)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            for mode in MODES:
                combo.addItem(MODE_LABELS[mode], mode)
            sides_grid.addWidget(combo, 1, col)

            phase = QDoubleSpinBox(self)
            phase.setToolTip(phase_tip)
            phase.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            phase.setRange(0.0, 180.0)
            phase.setDecimals(2)
            phase.setSingleStep(5.0)
            phase.setSuffix(" °")
            sides_grid.addWidget(phase, 2, col)

            stagger = QDoubleSpinBox(self)
            stagger.setToolTip(stagger_tip)
            stagger.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            stagger.setRange(0.0, 0.5)
            stagger.setDecimals(3)
            stagger.setSingleStep(0.05)
            stagger.setSuffix(" × stage")
            sides_grid.addWidget(stagger, 3, col)

            self.mode_combo[side] = combo
            self.phase_spin[side] = phase
            self.stagger_spin[side] = stagger
            combo.currentIndexChanged.connect(
                lambda _i, s=side: self._mode_changed(s))
            phase.valueChanged.connect(lambda _v: self.changed.emit())
            stagger.valueChanged.connect(lambda _v: self.changed.emit())
        layout.addLayout(sides_grid)

        shared_grid = QGridLayout()
        shared_grid.setContentsMargins(0, 0, 0, 0)
        shared_grid.setHorizontalSpacing(6)
        shared_grid.setVerticalSpacing(4)
        shared_grid.setColumnStretch(0, 0)
        shared_grid.setColumnStretch(1, 1)

        self.timing_combo = QComboBox(self)
        self.timing_combo.setToolTip(TIMING_TOOLTIP)
        self.timing_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for timing in TIMINGS:
            self.timing_combo.addItem(TIMING_LABELS[timing], timing)
        self.timing_combo.currentIndexChanged.connect(
            lambda _i: self._timing_changed())
        timing_label = QLabel("Neighbor timing", self)
        timing_label.setBuddy(self.timing_combo)
        shared_grid.addWidget(timing_label, 0, 0)
        shared_grid.addWidget(self.timing_combo, 0, 1)

        self.period_spin = QDoubleSpinBox(self)
        self.period_spin.setToolTip(
            "Switching period of the victim and its neighbors. Half of it must "
            "exceed the input ramp; a stage count that cannot settle inside a "
            "half-period is reported infeasible.")
        self.period_spin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.period_spin.setRange(0.0, 1_000_000.0)
        self.period_spin.setDecimals(3)
        self.period_spin.setSingleStep(1.0)
        self.period_spin.setSuffix(" ns")
        self.period_spin.valueChanged.connect(lambda _v: self.changed.emit())
        period_label = QLabel("Period", self)
        period_label.setBuddy(self.period_spin)
        shared_grid.addWidget(period_label, 1, 0)
        shared_grid.addWidget(self.period_spin, 1, 1)
        layout.addLayout(shared_grid)

        self.plan_view: TrackPlanView | None = TrackPlanView(self) if plan else None
        if self.plan_view is not None:
            layout.addWidget(self.plan_view)
        self.set_settings(SideRoutes())

    def _mode_changed(self, side: str) -> None:
        self._sync_timing_fields()
        self.changed.emit()

    def _timing_changed(self) -> None:
        self._sync_timing_fields()
        self.changed.emit()

    def _sync_timing_fields(self) -> None:
        """Zero a switching side's phase/stagger under aligned timing,
        keeping the typed values to restore when launched timing (or a
        non-switching mode) returns; then refresh which fields are enabled."""
        aligned = self.timing_combo.currentData() == "aligned"
        for side in ("left", "right"):
            switching = self.mode_combo[side].currentData() in ("same", "opposite")
            if aligned and switching:
                if side not in self._saved_phase_stagger:
                    self._saved_phase_stagger[side] = (
                        self.phase_spin[side].value(), self.stagger_spin[side].value())
                self.phase_spin[side].setValue(0.0)
                self.stagger_spin[side].setValue(0.0)
            elif side in self._saved_phase_stagger:
                phase, stagger = self._saved_phase_stagger.pop(side)
                self.phase_spin[side].setValue(phase)
                self.stagger_spin[side].setValue(stagger)
        self._update_fields("left")
        self._update_fields("right")

    def _update_fields(self, side: str) -> None:
        mode = self.mode_combo[side].currentData()
        switching = mode in ("same", "opposite")
        aligned_switching = switching and self.timing_combo.currentData() == "aligned"
        self.phase_spin[side].setEnabled(switching and not aligned_switching)
        self.stagger_spin[side].setEnabled(
            mode in ("same", "opposite", "static0") and not aligned_switching)

    def settings(self) -> SideRoutes:
        timing = self.timing_combo.currentData()

        def aggressor(side: str) -> Aggressor:
            mode = self.mode_combo[side].currentData()
            if timing == "aligned" and mode in ("same", "opposite"):
                return Aggressor(mode=mode, phase_deg=0.0, stagger=0.0)
            return Aggressor(mode=mode,
                             phase_deg=self.phase_spin[side].value(),
                             stagger=self.stagger_spin[side].value())

        return SideRoutes(period_ns=self.period_spin.value(),
                          timing=timing,
                          left=aggressor("left"), right=aggressor("right"))

    def set_settings(self, sides: SideRoutes) -> None:
        """Fill the controls without emitting `changed`."""
        widgets: list[QWidget] = [self.period_spin, self.timing_combo,
                                  *self.mode_combo.values(),
                                  *self.phase_spin.values(),
                                  *self.stagger_spin.values()]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.period_spin.setValue(sides.period_ns)
            timing_index = self.timing_combo.findData(sides.timing)
            if timing_index >= 0:
                self.timing_combo.setCurrentIndex(timing_index)
            for side, aggressor in (("left", sides.left), ("right", sides.right)):
                index = self.mode_combo[side].findData(aggressor.mode)
                if index >= 0:
                    self.mode_combo[side].setCurrentIndex(index)
                self.phase_spin[side].setValue(aggressor.phase_deg)
                self.stagger_spin[side].setValue(aggressor.stagger)
            self._saved_phase_stagger.clear()
            self._sync_timing_fields()
        finally:
            for widget in widgets:
                widget.blockSignals(False)

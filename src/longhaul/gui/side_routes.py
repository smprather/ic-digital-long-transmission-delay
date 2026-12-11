"""The routing-track plan view and the side-routes settings dialog."""

from dataclasses import dataclass

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPalette, QPen
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui import theme
from longhaul.model import TrackGeometry
from longhaul.sides import MODE_LABELS, MODES, Aggressor, SideRoutes


def format_um(value: float) -> str:
    return f"{round(value, 4):g} µm"


@dataclass(frozen=True)
class PlanText:
    gap: str
    comparison: str
    centerlines: str
    width: str


def plan_text(geometry: TrackGeometry) -> PlanText:
    centerlines = format_um(geometry.tracks * geometry.pitch_um)
    if geometry.tracks > 1:
        centerlines += f" ({geometry.tracks} × {format_um(geometry.pitch_um)})"
    return PlanText(
        gap=format_um(geometry.gap_um),
        comparison=(f"{format_um(geometry.gap_um)} "
                    f"{'=' if geometry.exact else '≥'} {format_um(geometry.min_gap_um)}"),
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
                text.gap, text.gap, text.comparison, text.width)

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
        label(text.centerlines, (left_rect.center().x() + xs[len(xs) // 2]) / 2, 2)
        label(text.centerlines, (victim_rect.center().x() + right_rect.center().x()) / 2, 2)
        # Captions under each wire.
        label("Left neighbor", left_rect.center().x(), bottom + 4, 160)
        label("Victim", victim_rect.center().x(), bottom + 4, 160)
        label("Right neighbor", right_rect.center().x(), bottom + 4, 160)
        # Wire edge to wire edge in each gap.
        dimension(left_rect.right(), victim_rect.left(), bottom + 28)
        dimension(victim_rect.right(), right_rect.left(), bottom + 28)
        label(text.gap, (left_rect.right() + victim_rect.left()) / 2, bottom + 32)
        label(text.gap, (victim_rect.right() + right_rect.left()) / 2, bottom + 32)
        # The requested clearance from each victim edge.
        scaled = self._scale()
        clearance_px = g.min_gap_um * scaled[1] if scaled is not None else 0
        dimension(victim_rect.left() - clearance_px, victim_rect.left(), bottom + 58)
        dimension(victim_rect.right(), victim_rect.right() + clearance_px, bottom + 58)
        label(text.comparison, victim_rect.center().x(), bottom + 62, 260)
        # The victim's own width.
        dimension(victim_rect.left(), victim_rect.right(), bottom + 86)
        label(text.width, victim_rect.center().x(), bottom + 90, 220)
        painter.end()


class SideRoutesDialog(QDialog):
    """The neighbor settings, kept modeless so the route stays editable.

    The dialog carries settings only; the tab owns the Active toggle, so
    `settings()` always reports `active=False`.
    """

    changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None, *, plan: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("Side routes")
        self.setModal(False)
        self.mode_combo: dict[str, QComboBox] = {}
        self.phase_spin: dict[str, QDoubleSpinBox] = {}
        self.stagger_spin: dict[str, QDoubleSpinBox] = {}
        layout = QVBoxLayout(self)
        for side, title in (("left", "Left neighbor"), ("right", "Right neighbor")):
            group = QGroupBox(title)
            form = QFormLayout(group)
            combo = QComboBox(group)
            combo.setToolTip(
                "What the neighbor wire does: switch with the victim, switch "
                "against it, hold low, or act as a grounded shield tied down "
                "every shield_tap_um.")
            for mode in MODES:
                combo.addItem(MODE_LABELS[mode], mode)
            form.addRow("Mode", combo)
            phase = QDoubleSpinBox(group)
            phase.setToolTip(
                "Delay of this neighbor's edges after the victim's, as a "
                "fraction of the period: 180° is half a period.")
            phase.setRange(0.0, 180.0)
            phase.setDecimals(2)
            phase.setSingleStep(5.0)
            phase.setSuffix(" °")
            form.addRow("Phase lag", phase)
            stagger = QDoubleSpinBox(group)
            stagger.setToolTip(
                "Shift of this neighbor's repeaters toward B, as a fraction "
                "of a stage. Polarity is set at A, so in an inverter chain "
                "the stretch before a shifted repeater switches with the "
                "victim's wire.")
            stagger.setRange(0.0, 0.5)
            stagger.setDecimals(3)
            stagger.setSingleStep(0.05)
            stagger.setSuffix(" × stage")
            form.addRow("Stagger", stagger)
            self.mode_combo[side] = combo
            self.phase_spin[side] = phase
            self.stagger_spin[side] = stagger
            combo.currentIndexChanged.connect(
                lambda _i, s=side: self._mode_changed(s))
            phase.valueChanged.connect(lambda _v: self.changed.emit())
            stagger.valueChanged.connect(lambda _v: self.changed.emit())
            layout.addWidget(group)
            self._update_fields(side)
        period_form = QFormLayout()
        self.period_spin = QDoubleSpinBox(self)
        self.period_spin.setToolTip(
            "Switching period of the victim and its neighbors. Half of it must "
            "exceed the input ramp; a stage count that cannot settle inside a "
            "half-period is reported infeasible.")
        self.period_spin.setRange(0.0, 1_000_000.0)
        self.period_spin.setDecimals(3)
        self.period_spin.setSingleStep(1.0)
        self.period_spin.setSuffix(" ns")
        self.period_spin.valueChanged.connect(lambda _v: self.changed.emit())
        period_form.addRow("Period (ns)", self.period_spin)
        layout.addLayout(period_form)
        self.plan_view: TrackPlanView | None = TrackPlanView(self) if plan else None
        if self.plan_view is not None:
            layout.addWidget(self.plan_view)
        self.set_settings(SideRoutes())

    def _mode_changed(self, side: str) -> None:
        self._update_fields(side)
        self.changed.emit()

    def _update_fields(self, side: str) -> None:
        mode = self.mode_combo[side].currentData()
        self.phase_spin[side].setEnabled(mode in ("same", "opposite"))
        self.stagger_spin[side].setEnabled(mode in ("same", "opposite", "static0"))

    def settings(self) -> SideRoutes:
        def aggressor(side: str) -> Aggressor:
            return Aggressor(mode=self.mode_combo[side].currentData(),
                             phase_deg=self.phase_spin[side].value(),
                             stagger=self.stagger_spin[side].value())

        return SideRoutes(active=False, period_ns=self.period_spin.value(),
                          left=aggressor("left"), right=aggressor("right"))

    def set_settings(self, sides: SideRoutes) -> None:
        """Fill the controls without emitting `changed`."""
        widgets: list[QWidget] = [self.period_spin,
                                  *self.mode_combo.values(),
                                  *self.phase_spin.values(),
                                  *self.stagger_spin.values()]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.period_spin.setValue(sides.period_ns)
            for side, aggressor in (("left", sides.left), ("right", sides.right)):
                index = self.mode_combo[side].findData(aggressor.mode)
                if index >= 0:
                    self.mode_combo[side].setCurrentIndex(index)
                self.phase_spin[side].setValue(aggressor.phase_deg)
                self.stagger_spin[side].setValue(aggressor.stagger)
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self._update_fields("left")
        self._update_fields("right")

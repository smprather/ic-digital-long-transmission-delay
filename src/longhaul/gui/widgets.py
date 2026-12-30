"""Quantized slider widgets with a tick and a value label for every quantum."""

from decimal import Decimal
import itertools
import math
from collections.abc import Callable, Sequence

from PyQt6.QtCore import QLocale, QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen, QValidator
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QSizePolicy, QSlider, QStyle, QStyleOptionSlider, QVBoxLayout, QWidget,
)

from longhaul.grid import decimals, index_of, value_at
from longhaul.config import Range
from longhaul.gui import format as gui_format
from longhaul.gui.theme import current_theme

LABEL_GAP_PX = 6
MINOR_TICK_PX = 4
MAJOR_TICK_PX = 8
MIN_DRAWN_TICK_PX = 3  # below this spacing minor ticks would just smear into a bar
MAX_STEPS = 10_000  # a max box that would make more steps than this is rejected
NAME_WIDTH = 80
VALUE_WIDTH = 104
MAX_BOX_WIDTH = 64
MAX_TRACK_TICKS = 10  # at most about ten tick marks, major and minor, per track

LAYER_BELOW_HELP = (
    "Layer below the route, used to calculate wire capacitance. "
    "Choose the adjacent routing layer below or FOX (continuous conductive substrate)."
)
LAYER_ABOVE_HELP = (
    "Adjacent routing layer above the route, used to calculate wire capacitance. "
    "Choose none to omit metal above the route."
)
BELOW_DENSITY_HELP = (
    "Normalized track occupancy on the routing layer below (0.1 to 1.0). "
    "1.0 populates every min-width track on pitch; FOX substrate is always 100% solid."
)
ABOVE_DENSITY_HELP = (
    "Normalized track occupancy on the routing layer above (0.1 to 1.0). "
    "1.0 populates every min-width track on pitch."
)
BELOW_SCALE_HELP = (
    "Switching on the signal routes in the layer below, as an effective Miller "
    "factor on the cap to them: above 1 they switch against the route, below 1 "
    "with it, 1 is quiet. The substrate is never scaled."
)
ABOVE_SCALE_HELP = (
    "Switching on the signal routes in the layer above, as an effective Miller "
    "factor on the cap to them: above 1 they switch against the route, below 1 "
    "with it, 1 is quiet."
)
DENSITY_UNSUPPORTED_HELP = (
    "Metal density is disabled because the active RC backend does not model "
    "partial-density routing layers."
)
FOX_DENSITY_HELP = (
    "FOX (substrate) is always a continuous 100% conductive reference layer."
)
NONE_ABOVE_DENSITY_HELP = (
    "No metal layer is selected above the route."
)
SIDE_ROUTES_HELP = (
    "Neighbor wires beside the victim wire, always simulated: what each side "
    "does, its phase and stagger, neighbor timing, and the cycle period."
)

# Grid columns shared by every slider row of a window.
COL_NAME, COL_TRACK, COL_VALUE, COL_MAX_LABEL, COL_MAX_BOX = range(5)
GRID_COLUMNS = 5


def bottom_bar(save, save_as, load, extras: Sequence[QWidget], status: QLabel) -> QHBoxLayout:
    """Every tab's bottom bar: the file trio, its result actions, then the status line."""
    bar = QHBoxLayout()
    for widget in (save, save_as, load, *extras):
        bar.addWidget(widget)
    bar.addWidget(status, 1)
    return bar


def set_running_indicator(label: QLabel, running: bool) -> None:
    """Colour a status/activity label as the theme's running indicator."""
    style = f"color: {current_theme().status_running};" if running else ""
    if label.styleSheet() != style:
        label.setStyleSheet(style)


def labelled_row(label: str, widget: QWidget, unit: str | QLabel = "",
                 *, label_width: int = NAME_WIDTH) -> QHBoxLayout:
    """A named field row: fixed-width label, left-packed control, optional unit."""
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    name = QLabel(label)
    name.setMinimumWidth(max(NAME_WIDTH, label_width))
    name.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    name.setBuddy(widget)
    row.addWidget(name)
    row.addWidget(widget)
    if isinstance(unit, QLabel):
        unit.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(unit)
    elif unit:
        unit_label = QLabel(unit)
        unit_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(unit_label)
    row.addStretch(1)
    return row


class SectionHeading(QWidget):
    """The Solve tab's teal section heading, with an optional muted hint line."""

    def __init__(self, title: str, hint: str | None = None,
                 parent: QWidget | None = None, *, large: bool = False) -> None:
        super().__init__(parent)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        self.title_label = QLabel(title)
        self.title_label.setProperty("role", "heading")
        font = QFont(self.title_label.font())
        font.setBold(True)
        if large:
            # Only the labels separating the setup's main sections (Objective,
            # Fixed Parameters, ...) get the bump; subsections below them keep
            # the plain size and let the teal heading colour set them off.
            size = font.pointSizeF()
            font.setPointSizeF(size + 2.0 if size > 0 else 13.0)
        self.title_label.setFont(font)
        column.addWidget(self.title_label)
        self.hint_label = QLabel(hint or "")
        self.hint_label.setProperty("role", "muted")
        self.hint_label.setWordWrap(True)
        self.hint_label.setVisible(bool(hint))
        if hint:
            column.addWidget(self.hint_label)

    def text(self) -> str:
        return self.title_label.text()

    def hint_text(self) -> str:
        return self.hint_label.text()


class CheckListWidget(QListWidget):
    """A checkable QListWidget where clicking anywhere on a row toggles it.

    Clicking directly on the checkbox indicator lets Qt's own delegate toggle it
    once; clicking the label or empty space on the same row toggles it once too.
    Dragging off the pressed row cancels the toggle.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._press_item = None
        # Track the real pointer so checkbox hover styling updates immediately.
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_item = self.itemAt(event.position().toPoint())
        else:
            self._press_item = None
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        pressed = self._press_item
        self._press_item = None
        if event.button() == Qt.MouseButton.LeftButton and pressed is not None:
            item = self.itemAt(event.position().toPoint())
            flags = item.flags() if item is not None else Qt.ItemFlag.NoItemFlags
            can_toggle = (
                item is pressed
                and bool(flags & Qt.ItemFlag.ItemIsUserCheckable)
                and bool(flags & Qt.ItemFlag.ItemIsEnabled)
            )
            if can_toggle:
                before = item.checkState()
                super().mouseReleaseEvent(event)
                if item.checkState() == before:
                    item.setCheckState(
                        Qt.CheckState.Unchecked
                        if before == Qt.CheckState.Checked
                        else Qt.CheckState.Checked
                    )
                return
        super().mouseReleaseEvent(event)


class TokenCombo(QComboBox):
    """A combo with display labels and file tokens; setCurrentText accepts both."""

    def setCurrentText(self, text: str | None) -> None:
        if text is None:
            return
        index = self.findText(text)
        if index < 0:
            index = self.findData(text)
        if index < 0:
            index = self.findData(text.lower())
        if index >= 0:
            self.setCurrentIndex(index)


class PlaneRow(QWidget):
    """The Metal below/above enable checkbox and its layer combo.

    The checkbox is a view over the route encoding: checked uses the combo's
    token; unchecked means `sentinel` (FOX/none, or the fox/none rule in the
    rule-based tabs). The combo lists only the non-sentinel choices, and keeps
    the last choice so checking again restores it (or `default`).
    """

    changed = pyqtSignal()

    def __init__(self, label: str, *, sentinel: str,
                 display: Callable[[str], str] | None = None,
                 accessible_name: str | None = None,
                 tooltip: str | None = None) -> None:
        super().__init__()
        self.sentinel = sentinel
        self._display = display or (lambda token: token)
        self._choices: list[str] = []
        self._sentinel_available = True
        self._last: str | None = None
        self._default: str | None = None
        self._suppress = False
        self.check = QCheckBox(label)
        self.combo = TokenCombo()
        if accessible_name is not None:
            self.combo.setAccessibleName(accessible_name)
        if tooltip is not None:
            self.combo.setToolTip(tooltip)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.addWidget(self.check)
        self.row.addWidget(self.combo, 1)
        self.check.toggled.connect(self._on_toggled)
        self.combo.currentIndexChanged.connect(self._on_combo_changed)
        self._apply_enabled()

    def is_sentinel(self, token: str | None) -> bool:
        if token is None:
            return False
        if token == self.sentinel:
            return True
        return self.sentinel.lower() == "fox" and token.lower() == "fox"

    def current_token(self) -> str | None:
        data = self.combo.currentData()
        if isinstance(data, str):
            return data
        text = self.combo.currentText()
        return text or None

    def value(self) -> str:
        if not self.check.isChecked():
            return self.sentinel
        token = self.current_token()
        return token if token is not None else self.sentinel

    @staticmethod
    def _pick(choices: Sequence[str], *candidates: str | None) -> str | None:
        for candidate in candidates:
            if candidate is not None and candidate in choices:
                return candidate
        return None

    def configure(self, choices: Sequence[str], wanted: str | None = None, *,
                  sentinel_available: bool = True, fallback: str | None = None,
                  default: str | None = None, reset: bool = False) -> str:
        """Set the offered non-sentinel choices and the current encoding."""
        choices = [c for c in choices if not self.is_sentinel(c)]
        if default is not None:
            self._default = default
        if reset:
            self._last = self._default if self._default in choices else None
        sentinel_wanted = self.is_sentinel(wanted)
        if choices:
            if not sentinel_wanted and wanted in choices:
                self._last = wanted
            elif ((not sentinel_wanted and wanted is not None)
                  or self._last not in choices):
                self._last = self._pick(choices, fallback, self._default)
            selected = self._pick(choices, self._last, fallback, self._default)
            if selected is None:
                selected = choices[0]
            self._last = selected
            if sentinel_available and (sentinel_wanted or wanted is None):
                checked = False
            else:
                checked = True
        else:
            selected = None
            checked = False
        self._choices = choices
        self._sentinel_available = sentinel_available
        self._suppress = True
        try:
            self.check.blockSignals(True)
            self.combo.blockSignals(True)
            self.check.setChecked(checked)
            self.combo.clear()
            for token in choices:
                self.combo.addItem(self._display(token), token)
            if selected is not None:
                self.combo.setCurrentIndex(choices.index(selected))
        finally:
            self.combo.blockSignals(False)
            self.check.blockSignals(False)
            self._suppress = False
        self._apply_enabled()
        return self.value()

    def _apply_enabled(self) -> None:
        has_metal = bool(self._choices)
        self.check.setEnabled(has_metal and self._sentinel_available)
        self.combo.setEnabled(has_metal and self.check.isChecked())

    def _on_toggled(self, _checked: bool) -> None:
        self._apply_enabled()
        if not self._suppress:
            self.changed.emit()

    def _on_combo_changed(self, _index: int) -> None:
        if self._suppress:
            return
        token = self.current_token()
        if token in self._choices:
            self._last = token
        if self.check.isChecked():
            self.changed.emit()


def locale_number(text: str) -> float:
    """One number from text, in the C form or in the current locale's own.

    The C form is tried first, so a value written programmatically (always `repr`)
    reads back exactly in any locale; a comma decimal point, which only a locale
    produces, is read the way that locale means it."""
    text = text.strip()
    try:
        return float(text)
    except ValueError:
        pass
    value, ok = QLocale().toDouble(text)
    if not ok:
        raise ValueError(f"{text!r} is not a number")
    return value


def locale_length_number(text: str) -> float:
    """One length from text: the active decimal separator, never grouping.

    A single-value length field has one spelling, so the locale's grouping
    separator is refused rather than guessed at. `1.234` under `de_DE` is
    grouped text, not a decimal, and both the field validator and the route
    parser reject it; a programmatic value is displayed with the active decimal
    separator, so it round-trips exactly."""
    text = text.strip()
    if not text:
        raise ValueError("a number is required")
    locale = QLocale()
    separator, grouping = locale.decimalPoint(), locale.groupSeparator()
    if any(ch.isspace() for ch in text):
        raise ValueError(f"{text!r} must not contain grouping spaces")
    if grouping and grouping != separator and grouping in text:
        raise ValueError(f"{text!r} must not contain grouping separators")
    if separator == ",":
        if "." in text:
            raise ValueError(f"{text!r} must use the decimal comma, not a dot")
        text = text.replace(",", ".")
    elif separator == ".":
        if "," in text:
            raise ValueError(f"{text!r} must not contain grouping separators")
    else:
        if "." in text or "," in text:
            raise ValueError(f"{text!r} must not contain grouping separators")
        text = text.replace(separator, ".")
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{text!r} is not a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{text!r} is not a finite number")
    return value


def read_length(text: str) -> float:
    """Read a finite positive route length from a single-value editor."""
    value = locale_length_number(text)
    if value <= 0:
        raise ValueError(f"must be positive, got {value:g}")
    return value


def format_length(value: float) -> str:
    """`value` with the active decimal separator and no grouping."""
    text = repr(float(value))
    separator = QLocale().decimalPoint()
    return text.replace(".", separator) if separator != "." else text


def read_input_length(text: str) -> float:
    """Read a route length in the active input length unit (`µm` or `mm`), returning `µm`."""
    value = read_length(text)
    if gui_format.current_units().input_length_unit == "mm":
        return float(Decimal(repr(value)) * Decimal("1000"))
    return value


def format_input_length(length_um: float) -> str:
    """Format a canonical route length (`µm`) in the active input length unit (`µm` or `mm`)."""
    if gui_format.current_units().input_length_unit == "mm":
        scaled = float(Decimal(repr(float(length_um))) * Decimal("1e-3"))
        return format_length(scaled)
    return format_length(length_um)


class LengthValidator(QValidator):
    """A length field: digits with the active decimal separator, no grouping."""

    def validate(self, text: str, pos: int):
        text = text.strip()
        if not text or text in ("-", "+"):
            return QValidator.State.Intermediate, text, pos
        try:
            value = locale_length_number(text)
        except ValueError:
            separator = QLocale().decimalPoint()
            if text.endswith(separator) and text[:-1].replace(separator, "").isdigit():
                return QValidator.State.Intermediate, text, pos
            return QValidator.State.Invalid, text, pos
        # Leave zero editable so a user can type the leading digit of a fraction.
        state = QValidator.State.Acceptable if value > 0 else QValidator.State.Intermediate
        return state, text, pos


def label_stride(n_steps: int, px_per_step: float, label_px: float) -> int:
    """Smallest of 1, 2, 5, 10, 20, 50, ... whose label spacing is at least `label_px`."""
    for decade in itertools.count():
        for base in (1, 2, 5):
            stride = base * 10 ** decade
            if stride >= n_steps or stride * px_per_step >= label_px:
                return stride
    raise AssertionError("unreachable")


def _label_strides(n_steps: int) -> list[int]:
    """The strides that can label interior positions: 1, 2, 5, 10, ... below n_steps."""
    out = []
    for decade in itertools.count():
        for base in (1, 2, 5):
            stride = base * 10 ** decade
            if stride >= n_steps:
                return out
            out.append(stride)
    raise AssertionError("unreachable")


def even_labels(n_steps: int, stride: int, start: int = 0) -> list[int]:
    """Indices to label: every `stride`-th index of the absolute-multiple grid, ends included.

    Labels sit on values that are absolute multiples of the step, so on a range
    whose minimum is not a multiple they start at an offset (`start` is exactly
    that offset). Both ends are always labelled.
    """
    last = max(n_steps, 0)
    phase = start % stride if stride else 0
    interior = {k for k in range(phase, last, stride) if 0 < k < last}
    return sorted({0, last, *interior}) if last > 0 else [0]


def _next_stride(stride: int) -> int:
    """The next of 1, 2, 5, 10, 20, 50, ... after `stride`."""
    return stride * 5 // 2 if str(stride)[0] == "2" else stride * 2


class _Slider(QSlider):
    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.setTickPosition(QSlider.TickPosition.NoTicks)
        # One position is one defined step; the wheel and arrow keys use it.
        self.setSingleStep(1)
        # PageUp/PageDown land on labelled values, set by the owning row.
        self._page_positions: list[int] | None = None
        self.setMinimumHeight(24)

    def set_page_positions(self, positions: list[int] | None) -> None:
        self._page_positions = positions

    def wheelEvent(self, event) -> None:
        """One step per wheel notch, never a page or a style-defined jump."""
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta == 0 or not self.isEnabled():
            event.ignore()
            return
        direction = 1 if delta > 0 else -1
        if event.inverted():
            direction = -direction
        self.setValue(self.value() + direction * self.singleStep())
        event.accept()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown) and self._page_positions:
            here = self.value()
            if key == Qt.Key.Key_PageUp:
                higher = [p for p in self._page_positions if p > here]
                target = higher[0] if higher else here
            else:
                lower = [p for p in self._page_positions if p < here]
                target = lower[-1] if lower else here
            if target != here:
                self.setValue(target)
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        """One-colour groove and an arrow handle, in the active theme's slots.

        The platform styles draw either a filled "volume" bar or a handle too
        dark to see against a dark window, so the slider paints both itself.
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        theme = current_theme()
        enabled = self.isEnabled()
        palette = self.palette()
        groove = palette.color(QPalette.ColorRole.Mid)
        handle = palette.color(QPalette.ColorRole.Accent if enabled
                               else QPalette.ColorRole.Mid)
        edge = palette.color(QPalette.ColorRole.Dark)
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self)
        y = rect.center().y()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(groove)
        painter.drawRoundedRect(QRectF(3.0, y - 2.0, self.width() - 6.0, 4.0), 2.0, 2.0)
        # The pointer faces the ticks painted immediately below this widget.
        # Keep the groove uniform on both sides of the handle (these are
        # parameter selectors, not volume/fill controls).
        x = self.tick_x(self.value())
        half, base, shoulder = 7.0, y - 8.0, y + 1.0
        arrow = [QPointF(x, y + 10.0), QPointF(x + half, shoulder),
                 QPointF(x + half, base), QPointF(x - half, base),
                 QPointF(x - half, shoulder)]
        painter.setBrush(handle)
        painter.setPen(QPen(edge, 1.0))
        painter.drawPolygon(*arrow)
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(theme.focus_ring)))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 3, 3)
        painter.end()

    def tick_x(self, value: int) -> float:
        """x of the handle centre for `value`, from the style's own geometry."""
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        style = self.style()
        groove = style.subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self)
        handle = style.subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self)
        span = max(groove.width() - handle.width(), 0)
        offset = QStyle.sliderPositionFromValue(
            self.minimum(), self.maximum(), value, span, False)
        return groove.x() + handle.width() / 2 + offset


class _TickStrip(QWidget):
    """Ticks and value labels under a slider, aligned with its handle centres."""

    strideChanged = pyqtSignal(int)

    def __init__(self, slider: _Slider) -> None:
        super().__init__()
        self._slider = slider
        self._texts: list[str] = []
        self._phase: int | None = None  # first interior label position at stride 1
        self._stride = 1
        metrics = QFontMetrics(self.font())
        self.setFixedHeight(MAJOR_TICK_PX + metrics.height() + 3)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_model(self, texts: list[str], first_labeled: int = 0) -> None:
        """`texts[k]` labels position k; interior labels step from `first_labeled`.

        `first_labeled` is the phase: an index (possibly negative or past the end)
        where a label would fall at every stride, so labels land on absolute
        multiples of the label spacing rather than counting from index 0.
        """
        self._texts = texts
        self._phase = first_labeled
        self._labels: list[int] = []
        self._update_stride()
        self.update()

    def stride(self) -> int:
        self._update_stride()
        return self._stride

    def labelled(self) -> list[int]:
        return self._labelled_steps()

    def _labelled_steps(self) -> list[int]:
        """The indices that carry a label at the current stride. O(n / stride)."""
        return list(self._labels)

    def _label_indices(self, stride: int) -> list[int]:
        """The label indices a given stride would produce. O(n / stride)."""
        phase = 0 if self._phase is None else self._phase
        return even_labels(len(self._texts) - 1, stride, phase)

    def minor_ticks(self) -> list[int]:
        """Unlabelled short ticks on a finer grid, keeping the total tick marks
        on the track to about MAX_TRACK_TICKS and the spacing drawable."""
        n = len(self._texts) - 1
        if n < 1:
            return []
        budget = MAX_TRACK_TICKS - len(self._labels)
        base = self._tick_stride()
        if budget <= 0 or base <= 0:
            return []
        stride = max(base, math.ceil(n / max(1, budget)))
        labelled = set(self._labels)
        while stride < n:
            out = [k for k in range(stride, n, stride) if k not in labelled]
            if len(out) <= budget:
                return out
            stride += 1
        return []

    def _tick_stride(self) -> int:
        """Minor-tick spacing in steps, or 0 when ticks would smear into a bar."""
        px = self._px_per_step()
        if px <= 0:
            return 0
        return max(1, math.ceil(MIN_DRAWN_TICK_PX / px))

    def _rects(self, stride: int | None = None) -> list[tuple[int, float, float]]:
        """(k, left, right) of each label as painted, after clamping into the strip."""
        metrics = QFontMetrics(self.font())
        out = []
        for k in self._labels if stride is None else self._label_indices(stride):
            text = self._texts[k]
            width = metrics.horizontalAdvance(text)
            x = self._slider.tick_x(k)
            left = min(max(x - width / 2, 0), max(self.width() - width, 0))
            out.append((k, left, left + width))
        return out

    def label_rects(self) -> list[QRectF]:
        """The painted label rectangles, in strip coordinates."""
        height = QFontMetrics(self.font()).height()
        self._update_stride()
        return [QRectF(left, MAJOR_TICK_PX, right - left, height)
                for _k, left, right in self._rects()]

    @staticmethod
    def _overlaps_rects(rects) -> bool:
        return any(b[1] - a[2] < LABEL_GAP_PX / 2 for a, b in itertools.pairwise(rects))

    def _overlaps(self, stride: int) -> bool:
        return self._overlaps_rects(self._rects(stride))

    def _px_per_step(self) -> float:
        n = len(self._texts) - 1
        if n < 1:
            return 0.0
        return (self._slider.tick_x(n) - self._slider.tick_x(0)) / n

    def _update_stride(self) -> None:
        n = len(self._texts) - 1
        if n < 1:
            self._labels = [0]
            return
        metrics = QFontMetrics(self.font())
        widest = max((metrics.horizontalAdvance(t) for t in self._texts), default=0)
        start = label_stride(n, self._px_per_step(), widest + LABEL_GAP_PX)
        # Walk the strides upwards until the labels do not overlap, and cap the
        # count to about MAX_TRACK_TICKS. Clamping an end label into the strip
        # shifts it off its tick, so the first stride that fits is the one to use.
        cap_stride = max(1, math.ceil(n / (MAX_TRACK_TICKS - 1)))
        stride = max(start, cap_stride)
        phase = 0 if self._phase is None else self._phase
        while True:
            labels = even_labels(n, stride, phase)
            rects = []
            for k in labels:
                text = self._texts[k]
                width = metrics.horizontalAdvance(text)
                x = self._slider.tick_x(k)
                left = min(max(x - width / 2, 0), max(self.width() - width, 0))
                rects.append((k, left, left + width))
            if (len(labels) <= MAX_TRACK_TICKS
                    and not self._overlaps_rects(rects)) or stride >= n:
                break
            stride += 1
        if stride >= n:
            stride, labels = n, [0, n]
        self._labels = labels
        if stride != self._stride:
            self._stride = stride
            self.strideChanged.emit(stride)

    def resizeEvent(self, event) -> None:
        self._update_stride()
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        self._update_stride()
        painter = QPainter(self)
        palette = self.palette()
        major_pen = palette.color(QPalette.ColorRole.WindowText)
        minor_pen = palette.color(QPalette.ColorRole.Mid)
        accent = palette.color(QPalette.ColorRole.Accent)
        active = self._slider.value() if self._slider.isEnabled() else None
        metrics = painter.fontMetrics()
        # Labelled ticks and their text: one pass over the labelled indices only.
        for k in self._labels:
            text = self._texts[k]
            x = self._slider.tick_x(k)
            painter.setPen(accent if k == active else major_pen)
            painter.drawLine(round(x), 0, round(x), MAJOR_TICK_PX)
            width = metrics.horizontalAdvance(text)
            left = min(max(x - width / 2, 0), max(self.width() - width, 0))
            painter.drawText(QRectF(left, MAJOR_TICK_PX, width, metrics.height()),
                             Qt.AlignmentFlag.AlignCenter, text)
        painter.setPen(minor_pen)
        for k in self.minor_ticks():
            x = self._slider.tick_x(k)
            painter.drawLine(round(x), 0, round(x), MINOR_TICK_PX)
        # The chosen value gets a tick even when the scale omits nearby ticks.
        if active is not None and self._texts and active not in self._labels:
            x = round(self._slider.tick_x(active))
            painter.setPen(accent)
            painter.drawLine(x, 0, x, MAJOR_TICK_PX)
        painter.end()


class _Track(QWidget):
    """A slider with its tick strip below."""

    def __init__(self) -> None:
        super().__init__()
        self.slider = _Slider()
        self.strip = _TickStrip(self.slider)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.slider)
        column.addWidget(self.strip)
        self.slider.valueChanged.connect(lambda _: self.strip.update())
        self.strip.strideChanged.connect(self.slider.setPageStep)
        self.strip.strideChanged.connect(
            lambda _stride: self.slider.set_page_positions(self.strip.labelled()))
        self.slider.setPageStep(1)


class _Row:
    """Mixin: place the name, track and read-out widgets in a (possibly shared) grid."""

    def set_label_width(self, width: int) -> None:
        self._name_label.setMinimumWidth(max(NAME_WIDTH, width))

    def label_width_hint(self) -> int:
        return self._name_label.sizeHint().width()

    def _build_row(self, grid: QGridLayout | None, row: int, label: str,
                   track: _Track, readout: QLabel | QLineEdit,
                   *, unit_label: QLabel | None = None,
                   label_width: int = NAME_WIDTH,
                   wrap_label: bool = False) -> QGridLayout:
        if grid is None:
            grid = QGridLayout(self)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(6)
        grid.setColumnStretch(COL_TRACK, 1)
        name = QLabel(label)
        name_width = max(NAME_WIDTH, label_width)
        if wrap_label:
            name.setWordWrap(True)
            name.setFixedWidth(name_width)
        else:
            name.setMinimumWidth(name_width)
            name.setFixedHeight(track.slider.sizeHint().height())
        readout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        readout.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        name.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        top = Qt.AlignmentFlag.AlignTop
        grid.addWidget(name, row, COL_NAME, alignment=top)
        grid.addWidget(track, row, COL_TRACK)
        left_top = Qt.AlignmentFlag.AlignLeft | top
        if unit_label is not None:
            unit_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            unit_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            value_box = QHBoxLayout()
            value_box.setContentsMargins(0, 0, 0, 0)
            value_box.setSpacing(4)
            value_box.addWidget(readout)
            value_box.addWidget(unit_label)
            grid.addLayout(value_box, row, COL_VALUE, alignment=left_top)
        else:
            grid.addWidget(readout, row, COL_VALUE, alignment=left_top)
        self._name_label = name
        self._fit_readout(readout, readout.text())
        return grid

    @staticmethod
    def _should_show_readout(strip: _TickStrip, *, force: bool = False) -> bool:
        """Show the readout whenever any track stop is unlabelled or overridden."""
        if force:
            return True
        total = len(strip._texts)
        return total <= 0 or len(strip.labelled()) < total

    @staticmethod
    def _fit_readout(readout: QLabel | QLineEdit, text: str) -> None:
        """Size the value box to its text, not a fixed column width."""
        metrics = QFontMetrics(readout.font())
        padding = 14 if isinstance(readout, QLineEdit) else 4
        readout.setFixedWidth(max(metrics.horizontalAdvance(text) + padding, 12))


class FloatSlider(_Row, QWidget):
    """A quantized slider with a value read-out and a box that sets its maximum.

    The grid is `anchor + k * step`, anchored at `rng.min`. Stepping the slider is
    an editing convenience that lands on the grid; a value delivered from a file or
    a candidate is kept exactly as delivered, on the grid or not.
    """

    valueChanged = pyqtSignal(float)

    def __init__(self, label: str, unit: str, rng: Range,
                 grid: QGridLayout | None = None, row: int = 0, *,
                 editable_max: bool = True,
                 editable_value: bool = True,
                 wrap_label: bool = False) -> None:
        super().__init__()
        self._unit = "× min" if unit == "x min" else unit
        self._display_scale = 1.0
        self._step = rng.step
        self._anchor = rng.min
        self._lo = 0  # absolute grid indices: value = anchor + index * step
        self._d = decimals(rng.min, rng.step)
        self._display_d = self._d
        self._hi = self._index(rng.max)
        self._idx = min(max(self._index(rng.default), self._lo), self._hi)
        self._exact: float | None = None  # a delivered value that is off the grid
        self._editable_value = editable_value

        self.track = _Track()
        self._track = self.track  # kept for the tests that reach into it
        self._slider = self.track.slider
        self._slider.setSingleStep(1)
        self._readout: QLabel | QLineEdit = QLineEdit() if editable_value else QLabel()
        self._readout.setAccessibleName(label)
        self._unit_label: QLabel | None = (
            QLabel(self._unit) if (editable_value and self._unit) else None)
        if isinstance(self._readout, QLineEdit):
            self._readout.editingFinished.connect(self._on_value_edited)
            if self._unit_label is not None:
                self._unit_label.setFixedHeight(self._readout.sizeHint().height())
        max_box = QLineEdit() if editable_max else None
        self._max_box = max_box
        if not editable_value:
            val_h = (max_box.sizeHint().height() if max_box is not None
                     else self._slider.sizeHint().height())
            self._readout.setFixedHeight(val_h)
        grid = self._build_row(grid, row, label, self._track, self._readout,
                               unit_label=self._unit_label,
                               wrap_label=wrap_label)
        self._row_widgets: list[QWidget] = [self._name_label, self._track, self._readout]
        if self._unit_label is not None:
            self._row_widgets.append(self._unit_label)
        if max_box is not None:
            max_box.setObjectName("max")
            max_box.setFixedWidth(MAX_BOX_WIDTH)
            max_label = QLabel("Max")
            max_label.setFixedHeight(max_box.sizeHint().height())
            max_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            top = Qt.AlignmentFlag.AlignTop
            grid.addWidget(max_label, row, COL_MAX_LABEL, alignment=top)
            grid.addWidget(max_box, row, COL_MAX_BOX, alignment=top)
            max_box.editingFinished.connect(self._on_max_edited)
            self._row_widgets.extend([max_label, max_box])

        self._slider.valueChanged.connect(self._on_slider)
        self.track.strip.strideChanged.connect(lambda _stride: self._sync_readout_visibility())
        self._refresh()

    def setEnabled(self, enabled: bool) -> None:
        super().setEnabled(enabled)
        for widget in self._row_widgets:
            widget.setEnabled(enabled)
        self._track.strip.update()

    def setToolTip(self, text: str) -> None:
        super().setToolTip(text)
        for widget in self._row_widgets:
            widget.setToolTip(text)

    # -- grid arithmetic ----------------------------------------------------------

    def _index(self, value: float) -> int:
        return index_of(value, self._anchor, self._step)

    def _at(self, index: int) -> float:
        return value_at(self._anchor, self._step, index)

    # -- public -------------------------------------------------------------------

    def value(self) -> float:
        return self._at(self._idx) if self._exact is None else self._exact

    def minimum(self) -> float:
        return self._at(self._lo)

    def maximum(self) -> float:
        return self._at(self._hi)

    def labelled_values(self) -> list[float]:
        return [self._at(self._lo + k) for k in self._track.strip.labelled()]

    def setValue(self, value: float, *, preserve_exact: bool = False) -> None:
        value = float(value)
        if not math.isfinite(value):
            return
        low, high = self._at(self._lo), self._at(self._hi)
        stepped = min(max(value, low), high)
        index = min(max(self._index(stepped), self._lo), self._hi)
        value = value if preserve_exact else stepped
        snapped = self._at(index)
        on_grid = (snapped == value if preserve_exact else
                   math.isclose(snapped, value, rel_tol=1e-9, abs_tol=1e-9))
        exact = None if on_grid else value
        if index == self._idx and exact == self._exact:
            return
        self._idx = index
        self._exact = exact
        self._refresh()
        self.valueChanged.emit(self.value())

    def setBounds(self, low: float, high: float) -> None:
        """Both bounds should be grid values; others snap to the nearest grid value."""
        if not (math.isfinite(low) and math.isfinite(high) and high > low):
            return
        lo, hi = self._index(low), self._index(high)
        if hi <= lo or hi - lo > MAX_STEPS:
            return
        before = self.value()
        self._lo, self._hi = lo, hi
        self._idx = min(max(self._idx, lo), hi)
        # A delivered value survives a range change while it is still inside it.
        if self._exact is not None and not (self._at(lo) <= self._exact <= self._at(hi)):
            self._exact = None
        self._refresh()
        if self.value() != before:
            self.valueChanged.emit(self.value())

    def setDisplayUnit(self, unit: str, scale: float = 1.0) -> None:
        """Change the displayed unit and scale while keeping canonical values unchanged."""
        self._unit = "× min" if unit == "x min" else unit
        self._display_scale = float(scale)
        self._display_d = decimals(
            self._anchor * self._display_scale, self._step * self._display_scale)
        if self._unit_label is not None:
            self._unit_label.setText(self._unit)
        self._refresh()

    # -- internals ----------------------------------------------------------------

    def _display_value(self, canonical: float) -> float:
        return canonical * self._display_scale

    def _refresh(self) -> None:
        n = self._hi - self._lo
        self._slider.blockSignals(True)
        self._slider.setRange(0, n)
        self._slider.setValue(self._idx - self._lo)
        self._slider.blockSignals(False)
        unit = f" {self._unit}" if self._unit else ""
        if self._exact is not None:
            if self._display_scale == 1.0:
                shown = repr(self._exact)
            else:
                shown = f"{self._display_value(self._exact):g}"
        else:
            shown = f"{self._display_value(self.value()):.{self._display_d}f}"
        full = f"{shown}{unit}"
        if isinstance(self._readout, QLineEdit):
            self._readout.setText(shown)
            self._readout.setToolTip(full)
            self._fit_readout(self._readout, shown)
        else:
            self._readout.setText(full)
            self._readout.setToolTip(full)
            self._fit_readout(self._readout, full)
        if self._max_box is not None:
            self._max_box.setText(
                f"{self._display_value(self.maximum()):.{self._display_d}f}")
        texts = [f"{self._display_value(self._at(self._lo + k)):.{self._display_d}f}"
                 for k in range(n + 1)]
        # Interior labels sit on absolute multiples of the label spacing (0.25,
        # 0.50, ... rather than 0.30, 0.55, ... off a 0.05 minimum). The phase is
        # the index where the value would be 0; even_labels takes it modulo the
        # stride, so a negative index is fine.
        phase = -round(self._at(self._lo) / self._step)
        self.track.strip.set_model(texts, phase)
        # PageUp/PageDown land on labelled values rather than a fixed stride.
        self._slider.set_page_positions(self.track.strip.labelled())
        self._sync_readout_visibility()

    def _sync_readout_visibility(self) -> None:
        show = (isinstance(self._readout, QLineEdit)
                or self._exact is not None
                or self._should_show_readout(self.track.strip))
        self._readout.setVisible(show)
        if self._unit_label is not None:
            self._unit_label.setVisible(show)

    def _on_slider(self, pos: int) -> None:
        self.setValue(self._at(self._lo + pos))

    def _on_value_edited(self) -> None:
        if not isinstance(self._readout, QLineEdit):
            return
        text = self._readout.text().strip()
        if self._unit:
            text = text.removesuffix(self._unit).strip()
        try:
            shown_value = locale_number(text)
            value = shown_value / self._display_scale
        except ValueError:
            value = math.nan
        if self.minimum() <= value <= self.maximum():
            self.setValue(value, preserve_exact=True)
            self._refresh()
            return
        if value != self.value():
            self._refresh()
            lo = self._display_value(self.minimum())
            hi = self._display_value(self.maximum())
            self._readout.setToolTip(f"Enter a value from {lo:g} to {hi:g}")

    def _on_max_edited(self) -> None:
        box = self._max_box
        if box is None:
            return
        try:
            new_max = locale_number(box.text()) / self._display_scale
        except ValueError:
            new_max = math.nan
        if math.isfinite(new_max):
            # Bound the text before turning it into a slider index: a finite
            # 1e308 divided by a 0.05 step is an infinite float, and converting
            # that to an int aborts the Qt slot.
            if new_max <= self.minimum():
                # A range that snaps to one value is not a range: say so.
                box.setToolTip("range must span at least one step")
            elif new_max > self._at(self._lo + MAX_STEPS):
                box.setToolTip(f"range must span at most {MAX_STEPS} steps")
            else:
                high = self._index(new_max)
                if 0 < high - self._lo <= MAX_STEPS:
                    self.setBounds(self.minimum(), self._at(high))
                    box.setToolTip("")
                    return
                if high <= self._lo:
                    box.setToolTip("range must span at least one step")
                else:
                    box.setToolTip(f"range must span at most {MAX_STEPS} steps")
        box.setText(f"{self._display_value(self.maximum()):.{self._display_d}f}")


class ChoiceSlider(_Row, QWidget):
    """A discrete slider over named choices, with a tick and label at every choice."""

    changed = pyqtSignal(str)

    def __init__(self, label: str, choices: Sequence[str],
                 grid: QGridLayout | None = None, row: int = 0) -> None:
        super().__init__()
        self._choices: list[str] = list(choices)
        self.track = _Track()
        self._track = self.track  # kept for the tests that reach into it
        self._slider = self.track.slider
        self._readout = QLabel()
        self._build_row(grid, row, label, self._track, self._readout)
        self._readout.setFixedHeight(self._slider.sizeHint().height())
        self._slider.valueChanged.connect(self._on_slider)
        self.track.strip.strideChanged.connect(lambda _stride: self._sync_readout_visibility())
        self._apply(0)

    def value(self) -> str:
        return self._choices[self._slider.value()]

    def setValue(self, value: str) -> None:
        self._slider.setValue(self._choices.index(value))

    def setChoices(self, choices: Sequence[str], keep: str | None = None) -> None:
        """Replace the choices; keep `keep` if present, else the first. Never emits."""
        self._choices = list(choices)
        self._apply(self._choices.index(keep) if keep in self._choices else 0)

    def labelled_choices(self) -> list[str]:
        return [self._choices[k] for k in self._track.strip.labelled()]

    def _apply(self, index: int) -> None:
        self._slider.blockSignals(True)
        self._slider.setRange(0, max(len(self._choices) - 1, 0))
        self._slider.setValue(index)
        self._slider.blockSignals(False)
        text = self._choices[index] if self._choices else ""
        self._readout.setText(text)
        self._fit_readout(self._readout, text)
        self.track.strip.set_model(list(self._choices), 0)
        self._slider.set_page_positions(self.track.strip.labelled())
        self._sync_readout_visibility()

    def _sync_readout_visibility(self) -> None:
        self._readout.setVisible(self._should_show_readout(self.track.strip))

    def _on_slider(self, index: int) -> None:
        text = self._choices[index]
        self._readout.setText(text)
        self._fit_readout(self._readout, text)
        self.changed.emit(text)

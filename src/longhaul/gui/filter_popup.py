"""Column-filter controls: a header with funnel buttons and the two popups."""

from PyQt6.QtCore import QEvent, QPoint, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QContextMenuEvent,
    QHelpEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyleOptionHeader,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from longhaul.errors import PlanError
from longhaul.gui.table_filter import Excluded, Range
from longhaul.gui.widgets import CheckListWidget, locale_number
from longhaul.optimize_spec import format_value, parse_number

FUNNEL_WIDTH = 16
FUNNEL_MARGIN = 4
FUNNEL_GAP = 2  # between the funnel and a sort arrow on its right
NO_VALUE = "(no value)"  # how the checklist shows an empty cell


class FilterHeader(QHeaderView):
    """A horizontal header with a small funnel at the right edge of filterable columns.

    A press inside the funnel emits `funnelClicked` and is consumed; every other
    press goes to QHeaderView so clicking the header still sorts. Labels sit at
    the left and a filterable section is widened by the funnel, so the funnel
    never covers the label or the sort arrow.
    """

    funnelClicked = pyqtSignal(int, QPoint)
    contextMenuRequested = pyqtSignal(QPoint)

    def __init__(self, orientation: Qt.Orientation = Qt.Orientation.Horizontal,
                 parent: QWidget | None = None) -> None:
        super().__init__(orientation, parent)
        self._filterable: set[int] = set()
        self._active: set[int] = set()
        self._funnel_pressed = False
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._viewport().setMouseTracking(True)

    def _viewport(self) -> QWidget:
        viewport = self.viewport()
        assert viewport is not None
        return viewport

    def set_filterable(self, sections: set[int]) -> None:
        if set(sections) == self._filterable:
            return
        self._filterable = set(sections)
        self._viewport().update()

    def set_active(self, sections: set[int]) -> None:
        self._active = set(sections)
        self._viewport().update()

    def active_sections(self) -> set[int]:
        return set(self._active)

    def filterable_sections(self) -> set[int]:
        return set(self._filterable)

    def _style(self) -> QStyle:
        style = self.style()
        assert style is not None
        return style

    def arrow_rect(self, section: int) -> QRect:
        """Where the style draws `section`'s sort arrow, sorted or not."""
        option = QStyleOptionHeader()
        self.initStyleOption(option)
        option.rect = QRect(self.sectionViewportPosition(section), 0,
                            self.sectionSize(section), max(1, self._viewport().height()))
        option.section = section
        option.sortIndicator = QStyleOptionHeader.SortIndicator.SortDown
        return self._style().subElementRect(QStyle.SubElement.SE_HeaderArrow, option, self)

    def funnel_rect(self, section: int) -> QRect:
        """The funnel's clickable area for `section`, in viewport coordinates.

        Left of the sort arrow when the style puts the arrow at the right edge,
        so sorting by a filtered column shows both.
        """
        left = self.sectionViewportPosition(section)
        width = self.sectionSize(section)
        if self.isSectionHidden(section) or width <= 0:
            return QRect()
        right = left + width - FUNNEL_MARGIN
        arrow = self.arrow_rect(section)
        if arrow.isValid() and arrow.left() > left + width // 2:
            right = min(right, arrow.left() - FUNNEL_GAP)
        return QRect(right - FUNNEL_WIDTH, 0, FUNNEL_WIDTH, max(1, self._viewport().height()))

    def sectionSizeFromContents(self, logicalIndex: int) -> QSize:
        size = super().sectionSizeFromContents(logicalIndex)
        if logicalIndex in self._filterable:
            size.setWidth(size.width() + FUNNEL_WIDTH + FUNNEL_GAP)
        return size

    def viewportEvent(self, e: QEvent | None) -> bool:
        if e is not None and e.type() == QEvent.Type.ContextMenu \
                and isinstance(e, QContextMenuEvent):
            self.contextMenuRequested.emit(e.globalPos())
            return True
        if e is not None and e.type() == QEvent.Type.ToolTip and isinstance(e, QHelpEvent):
            section = self.logicalIndexAt(e.pos())
            if section in self._filterable and self.funnel_rect(section).contains(e.pos()):
                QToolTip.showText(e.globalPos(), "Filter this column", self._viewport())
                return True
        return super().viewportEvent(e)

    def paintEvent(self, e: QPaintEvent | None) -> None:
        super().paintEvent(e)
        if not self._filterable:
            return
        painter = QPainter(self._viewport())
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            for section in sorted(self._filterable):
                if not 0 <= section < self.count() or self.isSectionHidden(section):
                    continue
                rect = self.funnel_rect(section)
                if rect.width() <= 0:
                    continue
                active = section in self._active
                colour = self.palette().color(
                    QPalette.ColorRole.Highlight if active else QPalette.ColorRole.Mid)
                if not active:
                    colour.setAlpha(110)
                x0 = float(rect.x() + 3)
                y0 = rect.center().y() - 4.5
                path = QPainterPath()
                path.moveTo(x0, y0)
                path.lineTo(x0 + 10.0, y0)
                path.lineTo(x0 + 6.0, y0 + 4.5)
                path.lineTo(x0 + 6.0, y0 + 9.0)
                path.lineTo(x0 + 4.0, y0 + 9.0)
                path.lineTo(x0 + 4.0, y0 + 4.5)
                path.closeSubpath()
                painter.setBrush(QBrush(colour))
                painter.drawPath(path)
        finally:
            painter.end()

    def mousePressEvent(self, e: QMouseEvent | None) -> None:
        if e is not None and e.button() == Qt.MouseButton.LeftButton:
            pos = e.position().toPoint()
            section = self.logicalIndexAt(pos)
            if 0 <= section < self.count() and section in self._filterable \
                    and self.funnel_rect(section).contains(pos):
                self._funnel_pressed = True
                self.funnelClicked.emit(
                    section, self._viewport().mapToGlobal(pos))
                e.accept()
                return
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e: QMouseEvent | None) -> None:
        if self._funnel_pressed:
            self._funnel_pressed = False
            if e is not None:
                e.accept()
            return
        super().mouseReleaseEvent(e)


class DiscretePopup(QFrame):
    """A checklist of a discrete column's values with counts and All/None/Invert."""

    chosen = pyqtSignal(object)

    def __init__(self, header: str, values: list[tuple[str, int]],
                 excluded: frozenset[str], parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.header = header
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        title = QLabel(header)
        layout.addWidget(title)
        self.list = CheckListWidget()
        self.list.setMaximumHeight(260)
        for label, count in values:
            item = QListWidgetItem(f"{label or NO_VALUE} ({count})")
            item.setData(Qt.ItemDataRole.UserRole, label)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked if label in excluded
                               else Qt.CheckState.Checked)
            self.list.addItem(item)
        layout.addWidget(self.list)
        links = QHBoxLayout()
        self.all_button = QPushButton("All")
        self.none_button = QPushButton("None")
        self.invert_button = QPushButton("Invert")
        for button in (self.all_button, self.none_button, self.invert_button):
            button.setFlat(True)
            links.addWidget(button)
        links.addStretch(1)
        layout.addLayout(links)
        buttons = QHBoxLayout()
        self.clear_button = QPushButton("Clear")
        self.apply_button = QPushButton("Apply")
        buttons.addStretch(1)
        buttons.addWidget(self.clear_button)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)
        self.all_button.clicked.connect(lambda: self._check_all(True))
        self.none_button.clicked.connect(lambda: self._check_all(False))
        self.invert_button.clicked.connect(self._invert)
        self.clear_button.clicked.connect(self._clear)
        self.apply_button.clicked.connect(self._apply)
        self.setMinimumWidth(220)

    def items(self) -> list[QListWidgetItem]:
        found: list[QListWidgetItem] = []
        for index in range(self.list.count()):
            item = self.list.item(index)
            assert item is not None
            found.append(item)
        return found

    def _check_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for item in self.items():
            item.setCheckState(state)

    def _invert(self) -> None:
        for item in self.items():
            item.setCheckState(
                Qt.CheckState.Unchecked if item.checkState() == Qt.CheckState.Checked
                else Qt.CheckState.Checked)

    def unchecked(self) -> frozenset[str]:
        return frozenset(item.data(Qt.ItemDataRole.UserRole) for item in self.items()
                         if item.checkState() != Qt.CheckState.Checked)

    def _apply(self) -> None:
        unchecked = self.unchecked()
        self.chosen.emit(Excluded(unchecked) if unchecked else None)
        self.close()

    def _clear(self) -> None:
        self.chosen.emit(None)
        self.close()


def _unit(header: str) -> str:
    if header.endswith(")") and " (" in header:
        return header[header.rindex(" (") + 2:-1]
    return ""


class RangePopup(QFrame):
    """Inclusive min/max fields in a column's display unit, with keep-missing."""

    chosen = pyqtSignal(object)

    def __init__(self, header: str, current: Range | None,
                 data: tuple[float, float] | None, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.header = header
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        title = QLabel(header)
        layout.addWidget(title)
        fields = QHBoxLayout()
        self.min_edit = QLineEdit()
        self.max_edit = QLineEdit()
        if current is not None:
            if current.lo is not None:
                self.min_edit.setText(format_value(current.lo))
            if current.hi is not None:
                self.max_edit.setText(format_value(current.hi))
        fields.addWidget(QLabel("min"))
        fields.addWidget(self.min_edit)
        fields.addWidget(QLabel("max"))
        fields.addWidget(self.max_edit)
        layout.addLayout(fields)
        self.shown_label = QLabel(self._shown_text(data))
        layout.addWidget(self.shown_label)
        self.keep_missing = QCheckBox("Keep rows with no value")
        if current is not None:
            self.keep_missing.setChecked(current.keep_missing)
        layout.addWidget(self.keep_missing)
        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        buttons = QHBoxLayout()
        self.clear_button = QPushButton("Clear")
        self.apply_button = QPushButton("Apply")
        buttons.addStretch(1)
        buttons.addWidget(self.clear_button)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)
        self.clear_button.clicked.connect(self._clear)
        self.apply_button.clicked.connect(self._apply)
        self.min_edit.returnPressed.connect(self._apply)
        self.max_edit.returnPressed.connect(self._apply)
        self.setMinimumWidth(250)

    def _shown_text(self, data: tuple[float, float] | None) -> str:
        if data is None:
            return "shown: n/a"
        lo, hi = data
        unit = _unit(self.header)
        suffix = f" {unit}" if unit else ""
        return f"shown: {format_value(lo)} .. {format_value(hi)}{suffix}"

    def _bound(self, text: str, label: str) -> float | None:
        if not text.strip():
            return None
        return parse_number(text, label, number=locale_number)

    def _apply(self) -> None:
        try:
            lo = self._bound(self.min_edit.text(), "min")
            hi = self._bound(self.max_edit.text(), "max")
        except PlanError as exc:
            self.error_label.setText(str(exc))
            return
        if lo is not None and hi is not None and lo > hi:
            self.error_label.setText("min must not be above max")
            return
        self.error_label.setText("")
        self.chosen.emit(Range(lo=lo, hi=hi, keep_missing=self.keep_missing.isChecked()))
        self.close()

    def _clear(self) -> None:
        self.chosen.emit(None)
        self.close()

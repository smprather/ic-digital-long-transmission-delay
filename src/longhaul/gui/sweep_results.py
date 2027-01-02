"""Interactive results table for a sweep."""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PyQt6.QtCore import QPoint, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
from longhaul.column_layout import SWEEP_COLUMN_IDS, SWEEP_CORE_METRICS, arrange
from longhaul.gui import format as gui_format
from longhaul.gui.filter_popup import DiscretePopup, FilterHeader, RangePopup
from longhaul.gui.labels import setting_choice_label
from longhaul.gui.sweep_pg import point_key
from longhaul.gui.table_filter import (
    ColumnFilter,
    Excluded,
    Range,
    data_range,
    is_discrete,
    passes,
    summary,
    values_with_counts,
)
from longhaul.gui.theme import current_theme
from longhaul.sweep import PointResult, SweepPlan, point_error
from longhaul.sweep_spec import NUMERIC, PARAMS


def _decode_filter(data: object) -> ColumnFilter | None:
    if isinstance(data, (Excluded, Range)):
        return data
    if not isinstance(data, dict):
        return None
    if data.get("kind") == "excluded":
        values = data.get("values")
        if isinstance(values, list) and all(isinstance(v, str) for v in values):
            return Excluded(frozenset(values))
    if data.get("kind") == "range":
        lo, hi = data.get("lo"), data.get("hi")
        keep = data.get("keep_missing", False)
        if not isinstance(keep, bool):
            return None
        for bound in (lo, hi):
            if bound is None:
                continue
            if type(bound) not in (int, float) or not -math.inf < bound < math.inf:
                return None
        if lo is not None and hi is not None and lo > hi:
            return None
        if "lo" in data or "hi" in data or "keep_missing" in data:
            return Range(lo, hi, keep)
    return None


def _tuple_key(value):
    if isinstance(value, (tuple, list)):
        return tuple(_tuple_key(part) for part in value)
    return value


def _rescale(bounds: Range, factor: float) -> Range:
    return Range(None if bounds.lo is None else bounds.lo * factor,
                 None if bounds.hi is None else bounds.hi * factor,
                 bounds.keep_missing)


def _scale(output: outputs.Output, values: Sequence[float]) -> tuple[float, str]:
    biggest = max((abs(v) for v in values), default=0.0)
    if output.name == "delay_per_um_s":
        unit, scale = gui_format.delay_per_mm_column_unit()
    elif output.name == "stage_length_um":
        unit, scale = gui_format.length_column_unit(biggest)
    elif output.display is not None:
        unit, scale = output.display
        unit = gui_format.unit_text(unit)
    elif output.unit == "s":
        unit, scale = gui_format.time_column_unit(biggest if values else None)
    elif output.unit == "um":
        unit, scale = "µm", 1.0
    elif output.unit == "um2":
        unit, scale = "µm²", 1.0
    else:
        scale, unit = outputs.si_prefix(biggest, output.unit)
        unit = gui_format.unit_text(unit)
    return scale, unit


@dataclass(frozen=True)
class _Column:
    key: str
    header: str
    text: Callable
    plot: Callable | None = None
    discrete: bool = False
    heat: bool = False
    scale: float = 1.0


class _Item(QTableWidgetItem):
    def __init__(self, text, value):
        super().__init__(text)
        self.value = value

    def __lt__(self, other):
        a, b = self.value, getattr(other, "value", None)
        if a is None or b is None:
            if a is None and b is None:
                return self.text() < other.text()
            table = self.tableWidget()
            header = table.horizontalHeader() if table else None
            descending = header and header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            return a is None if descending else b is None
        return a < b


class SweepResultsTable(QWidget):
    columnsRequested = pyqtSignal()
    columnLayoutChanged = pyqtSignal(list, list)
    pointSelected = pyqtSignal(object)
    solveRequested = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.plan: SweepPlan | None = None
        self.points: list[PointResult] = []
        self.metrics: list[str] = []
        self._columns: list[_Column] = []
        self._order: tuple[str, ...] = ()
        self._hidden: tuple[str, ...] = ()
        self._configured = False
        self._columns_fitted = False
        self._layout_key: tuple | None = None
        self._column_filters: dict[str, ColumnFilter] = {}
        self.filter_popup = None
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Show"))
        self.show_combo = QComboBox()
        self.show_combo.addItems(["All", "Met", "Unsolvable"])
        bar.addWidget(self.show_combo)
        self.remove_filters_button = QPushButton("Remove filters")
        bar.addWidget(self.remove_filters_button)
        self.filter_status = QLabel()
        bar.addWidget(self.filter_status)
        bar.addStretch()
        self.columns_button = QPushButton("Columns…")
        self.columns_button.clicked.connect(self.columnsRequested.emit)
        bar.addWidget(self.columns_button)
        self.solve_button = QPushButton("Solve selected")
        self.solve_button.setEnabled(False)
        bar.addWidget(self.solve_button)
        layout.addLayout(bar)
        self.table = QTableWidget()
        self.header = FilterHeader(parent=self.table)
        self.table.setHorizontalHeader(self.header)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        layout.addWidget(self.table)
        self.show_combo.currentIndexChanged.connect(self._refresh)
        self.remove_filters_button.clicked.connect(self.remove_filters)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self._solve())
        self.solve_button.clicked.connect(self._solve)
        self.header.setSectionsMovable(True)
        self.header.sectionMoved.connect(self._on_column_section_moved)
        self.header.contextMenuRequested.connect(self._show_column_context_menu)
        self.header.funnelClicked.connect(self._open_filter_popup)
        self._refresh()

    def column_labels(self) -> dict[str, str]:
        return {c.key: c.header for c in self._columns if c.key != "#"}

    def column_layout(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the effective full layout, including the automatic defaults."""
        return self._order, self._hidden

    def set_column_layout(self, order: Sequence[str], hidden: Sequence[str], *,
                          configured: bool = True) -> None:
        """Apply a picker layout silently, or follow the plan and plots when unconfigured."""
        self._configured = configured
        self._order = tuple(order) if configured else ()
        self._hidden = tuple(hidden) if configured else ()
        self._refresh()

    def default_hidden_columns(self) -> tuple[str, ...]:
        visible = {"status", "reason", *SWEEP_CORE_METRICS, *self.metrics}
        if self.plan is not None:
            visible.add(self.plan.x_param)
            visible.update(axis.param for axis in self.plan.spec.group_by)
        return tuple(key for key in SWEEP_COLUMN_IDS if key not in visible)

    def _resolve_layout(self) -> None:
        if self._configured:
            order, hidden = arrange(SWEEP_COLUMN_IDS, SWEEP_COLUMN_IDS, self._order, self._hidden)
            if len(hidden) == len(order):
                hidden.discard(order[0])
        else:
            order = list(SWEEP_COLUMN_IDS)
            hidden = set(self.default_hidden_columns())
        self._order = tuple(order)
        self._hidden = tuple(key for key in order if key in hidden)

    def _apply_layout(self) -> None:
        sections = {c.key: i for i, c in enumerate(self._columns)}
        with QSignalBlocker(self.header):
            for visual, key in enumerate(("#", *self._order)):
                logical = sections[key]
                current = self.header.visualIndex(logical)
                if current != visual:
                    self.header.moveSection(current, visual)
                self.header.setSectionHidden(logical, key in self._hidden)

    def _on_column_section_moved(self, logical: int, old: int, new: int) -> None:
        if 0 in (logical, old, new):
            with QSignalBlocker(self.header):
                self.header.moveSection(new, old)
            return
        self._order = tuple(self._columns[self.header.logicalIndex(i)].key
                            for i in range(1, self.header.count()))
        self._hidden = tuple(key for key in self._order if key in self._hidden)
        self._configured = True
        self._layout_key = None
        self.columnLayoutChanged.emit(list(self._order), list(self._hidden))

    def _hide_column(self, key: str) -> None:
        if key in self._hidden or len(self._order) - len(self._hidden) <= 1:
            return
        self.set_column_layout(self._order, (*self._hidden, key))
        self.columnLayoutChanged.emit(list(self._order), list(self._hidden))

    def _reset_columns(self) -> None:
        self.set_column_layout((), (), configured=False)
        self.columnLayoutChanged.emit([], [])

    def _build_column_menu(self, logical: int) -> QMenu:
        menu = QMenu(self)
        key = self._columns[logical].key
        hide = menu.addAction("Hide column")
        assert hide is not None
        hide.setEnabled(len(self._order) - len(self._hidden) > 1)
        hide.triggered.connect(lambda: self._hide_column(key))
        menu.addAction("Columns…", self.columnsRequested.emit)
        menu.addAction("Show all core columns", self._reset_columns)
        return menu

    def _show_column_context_menu(self, global_pos: QPoint) -> None:
        viewport = self.header.viewport()
        assert viewport is not None
        logical = self.header.logicalIndexAt(viewport.mapFromGlobal(global_pos))
        if logical <= 0:
            return
        menu = self._build_column_menu(logical)
        menu.exec(global_pos)
        menu.deleteLater()

    def _parameter_column(self, name: str) -> _Column:
        units = gui_format.current_units()
        scale = {"length_um": units.input_length_scale,
                 "max_tran_ns": units.input_time_scale}.get(name, 1.0)

        def value(p: PointResult):
            if self.plan is not None and name == self.plan.x_param:
                v = p.point.x
            elif name == "max_tran_ns":
                v = p.point.max_tran_ns
            elif name == "sigma":
                v = p.point.sigma
                if v is None and p.result is not None:
                    v = getattr(p.result, "sigma_multiplier", None)
            else:
                v = dict(p.point.curve).get(name, getattr(p.route, name, None))
            return v * scale if name in NUMERIC and v is not None else v

        def text(p: PointResult) -> str:
            v = value(p)
            return "" if v is None else (f"{v:g}" if isinstance(v, float) else str(v))

        return _Column(name, setting_choice_label(name), text,
                       value if name in NUMERIC else None, name not in NUMERIC, scale=scale)

    def _metric_column(self, name: str) -> _Column:
        output = outputs.by_name(name)
        values = {}
        # A hidden metric can still have an active filter. Keep its scale and
        # predicate live, but skip unused derivations during streaming updates.
        if name not in self._hidden or name in self._column_filters:
            for p in self.points:
                if p.result is not None and p.status == "met":
                    v = output.derive(p.result)
                    if v is not None and (isinstance(v, str) or math.isfinite(v)):
                        values[id(p)] = v
        numeric = output.kind != "text"
        scale, unit = _scale(output, list(values.values()) if numeric else [])

        def number(p: PointResult) -> float | None:
            v = values.get(id(p))
            return None if v is None else v * scale

        def text(p: PointResult) -> str:
            if not numeric:
                return str(values.get(id(p), ""))
            n = number(p)
            return "" if n is None else f"{n:.4g}"

        title = output.label.strip()
        label = f"{title} ({unit})" if unit else title
        return _Column(name, label, text, number if numeric else None, not numeric, numeric, scale)

    def _make_columns(self) -> list[_Column]:
        indices = {id(p): i for i, p in enumerate(self.points, 1)}
        columns = [_Column("#", "#", lambda p: str(indices[id(p)]), lambda p: indices[id(p)]),
                   _Column("status", "Status", lambda p: p.status, discrete=True),
                   _Column("reason", "Reason", lambda p: point_error(p) or "", discrete=True)]
        for key in SWEEP_COLUMN_IDS:
            if key in PARAMS:
                columns.append(self._parameter_column(key))
            elif key not in ("status", "reason"):
                columns.append(self._metric_column(key))
        return columns

    def set_points(self, plan: SweepPlan | None, points: Sequence[PointResult],
                   metrics: Sequence[str]) -> None:
        self.plan, self.points, self.metrics = plan, list(points), list(metrics)
        self._refresh()

    def _refresh(self, *args, selected_key=None):
        selected = self.selected_point()
        if selected_key is None and selected is not None:
            selected_key = point_key(selected)
        vertical = self.table.verticalScrollBar()
        horizontal = self.table.horizontalScrollBar()
        assert vertical is not None and horizontal is not None
        top, left = vertical.value(), horizontal.value()
        updates = self.table.updatesEnabled()
        self.table.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(self.table):
                self._fill(selected_key)
                vertical.setValue(top)
                horizontal.setValue(left)
        finally:
            if not self.table.isSortingEnabled():
                self.table.setSortingEnabled(True)
            self.table.setUpdatesEnabled(updates)

    def _fill(self, selected_key) -> None:
        sort = self.header.sortIndicatorSection(), self.header.sortIndicatorOrder()
        self._resolve_layout()
        previous = self._columns
        self._columns = self._make_columns()
        columns = {c.key: c for c in self._columns}
        # Ranges are entered in display units. Preserve the physical bounds
        # when auto-scaling or a preference change relabels a live column.
        for old in previous:
            active = self._column_filters.get(old.key)
            scale = columns[old.key].scale
            if isinstance(active, Range) and scale != old.scale:
                self._column_filters[old.key] = _rescale(active, scale / old.scale)
        shown = [p for p in self.points if (self.show_combo.currentText() == "All"
                 or (p.status == "met") == (self.show_combo.currentText() == "Met"))
                 and passes(p, self._column_filters, columns)]
        self.table.setSortingEnabled(False)
        self.table.clearSelection()
        if not previous:
            self.table.setColumnCount(len(self._columns))
        if [c.header for c in previous] != [c.header for c in self._columns]:
            self.table.setHorizontalHeaderLabels([c.header for c in self._columns])
        if self._layout_key is None or self._layout_key[1:] != (self._order, self._hidden):
            self._apply_layout()
        if not previous:
            self.header.set_filterable(set(range(1, len(self._columns))))
        if not 0 <= sort[0] < len(self._columns) or self.header.isSectionHidden(sort[0]):
            sort = (0, sort[1])
            self.header.setSortIndicator(*sort)
        self.table.setRowCount(len(shown))
        visible = {i: c for i, c in enumerate(self._columns) if not self.header.isSectionHidden(i)}
        ranges = {i: data_range(shown, c) for i, c in visible.items() if c.heat}
        stops = current_theme().heat_stops
        for row, p in enumerate(shown):
            for col, c in visible.items():
                value = c.plot(p) if c.plot else None
                item = self.table.item(row, col)
                if item is None:
                    item = _Item(c.text(p), value)
                    self.table.setItem(row, col, item)
                else:
                    assert isinstance(item, _Item)
                    item.setText(c.text(p))
                    item.value = value
                item.setData(Qt.ItemDataRole.UserRole, p)
                bounds = ranges.get(col)
                if bounds and value is not None and math.isfinite(value) and stops:
                    lo, hi = bounds
                    index = round((value - lo) / (hi - lo) * (len(stops) - 1)) if hi > lo else 0
                    color = QColor(stops[index])
                    color.setAlpha(70)
                    item.setBackground(color)
                elif c.heat:
                    item.setBackground(QBrush())
        self.header.set_active({i for i, c in enumerate(self._columns)
                                if c.key in self._column_filters})
        self.table.setSortingEnabled(True)
        layout_key = (tuple(c.header for c in self._columns), self._order, self._hidden)
        if layout_key != self._layout_key or (shown and not self._columns_fitted):
            self.table.resizeColumnsToContents()
            self._layout_key = layout_key
            if shown:
                self._columns_fitted = True
        if selected_key is not None:
            self._select_key(selected_key, scroll=False)
        self.solve_button.setEnabled(self.selected_point() is not None)
        labels = {c.header: self._column_filters[c.key] for c in self._columns
                  if c.key in self._column_filters}
        self.filter_status.setText(f"showing {len(shown)} of {len(self.points)} · "
                                   f"{summary(labels, list(labels))}")

    def _selection_changed(self):
        p = self.selected_point()
        self.solve_button.setEnabled(p is not None)
        self.pointSelected.emit(p)

    def _solve(self):
        p = self.selected_point()
        if p is not None:
            self.solveRequested.emit(p)

    def selected_point(self) -> PointResult | None:
        selection = self.table.selectionModel()
        assert selection is not None
        rows = selection.selectedRows()
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        return None if item is None else item.data(Qt.ItemDataRole.UserRole)

    def select_point(self, pr_or_key) -> bool:
        if pr_or_key is None:
            with QSignalBlocker(self.table):
                self.table.clearSelection()
                self.table.setCurrentCell(-1, -1)
            self.solve_button.setEnabled(False)
            return False
        key = point_key(pr_or_key) if isinstance(pr_or_key, PointResult) else pr_or_key
        return self._select_key(key, scroll=True)

    def _select_key(self, key: tuple, *, scroll: bool) -> bool:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and point_key(item.data(Qt.ItemDataRole.UserRole)) == key:
                blocker = QSignalBlocker(self.table)
                self.table.selectRow(row)
                if scroll:
                    self.table.scrollToItem(item)
                del blocker
                self.solve_button.setEnabled(True)
                return True
        return False

    def _filter_key(self, name: str) -> str | None:
        return next((c.key for c in self._columns if name in (c.key, c.header)), None)

    def column_filters(self):
        return dict(self._column_filters)

    def set_column_filter(self, header: str, column_filter: ColumnFilter | None):
        key = self._filter_key(header)
        if key is None:
            return
        if column_filter is None:
            self._column_filters.pop(key, None)
        else:
            self._column_filters[key] = column_filter
        self._refresh()

    def remove_filters(self):
        self._column_filters.clear()
        self._refresh()

    def _open_filter_popup(self, section: int, pos: QPoint):
        if not 0 <= section < len(self._columns):
            return
        col = self._columns[section]
        columns = {c.key: c for c in self._columns}
        views = [p for p in self.points if (self.show_combo.currentText() == "All" or
                 (p.status == "met") == (self.show_combo.currentText() == "Met"))
                 and passes(p, self._column_filters, columns, skip=col.key)]
        current = self._column_filters.get(col.key)
        if self.filter_popup is not None:
            self.filter_popup.close()
            self.filter_popup.deleteLater()
        if is_discrete(col):
            excluded = current.values if isinstance(current, Excluded) else frozenset()
            popup = DiscretePopup(col.header, values_with_counts(views, col, excluded),
                                  excluded, self)
        else:
            popup = RangePopup(col.header, current if isinstance(current, Range) else None,
                               data_range(views, col), self)
        popup.chosen.connect(lambda value: self.set_column_filter(col.key, value))
        self.filter_popup = popup
        popup.move(pos)
        popup.show()

    def clear(self):
        self.set_points(None, [], [])

    def refresh_units(self):
        self._refresh()

    def refresh_theme(self):
        self._refresh()

    def capture_state(self) -> dict:
        p = self.selected_point()
        filters = {}
        for key, active in self._column_filters.items():
            if isinstance(active, Excluded):
                filters[key] = {"kind": "excluded", "values": sorted(active.values)}
            else:
                filters[key] = {"kind": "range", "lo": active.lo, "hi": active.hi,
                                "keep_missing": active.keep_missing}
        state = {
            "show": self.show_combo.currentText(),
            "sort": (self.header.sortIndicatorSection(), self.header.sortIndicatorOrder().value),
            "column_filters": filters,
            "range_scales": {c.key: c.scale for c in self._columns
                             if isinstance(self._column_filters.get(c.key), Range)},
            "selected_key": point_key(p) if p else None,
        }

        if self._configured:
            state.update(column_order=self._order, hidden_columns=self._hidden)
        return state

    def restore_state(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        order, hidden = data.get("column_order", ()), data.get("hidden_columns", ())
        if (isinstance(order, (list, tuple)) and isinstance(hidden, (list, tuple))
                and (order or hidden) and all(isinstance(k, str) for k in (*order, *hidden))):
            self._configured = True
            self._order, self._hidden = tuple(order), tuple(hidden)
        with QSignalBlocker(self.show_combo):
            show = data.get("show")
            self.show_combo.setCurrentText(show if isinstance(show, str) else "All")
        self._column_filters.clear()
        filters = data.get("column_filters")
        scales = data.get("range_scales")
        current = {c.key: c.scale for c in self._columns}
        if isinstance(filters, dict):
            for name, raw in filters.items():
                key = self._filter_key(name)
                active = _decode_filter(raw)
                if key is None or active is None:
                    continue
                if isinstance(active, Range) and isinstance(scales, dict):
                    scale = scales.get(key)
                    if type(scale) in (int, float) and 0 < scale < math.inf:
                        active = _rescale(active, current[key] / scale)
                self._column_filters[key] = active
        sort = data.get("sort")
        if (isinstance(sort, (tuple, list)) and len(sort) == 2 and isinstance(sort[0], int)
                and 0 <= sort[0] < len(self._columns) and sort[1] in (0, 1)):
            self.header.setSortIndicator(sort[0], Qt.SortOrder(sort[1]))
        self.select_point(None)
        self._refresh()
        selected = _tuple_key(data.get("selected_key"))
        if isinstance(selected, tuple) and len(selected) == 2:
            self.select_point(selected)

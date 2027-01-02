"""GUI editor for `config.toml`, organized by configuration section."""

import math
import os
from collections.abc import Callable, Mapping, Sequence

from PyQt6.QtCore import QPoint, QRect, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from longhaul.column_layout import OPTIMIZE_COLUMN_IDS, SWEEP_COLUMN_IDS, arrange
from longhaul.config import (
    DEFAULT_MESH,
    REDUCE_ALGORITHMS,
    Config,
    LayerSetting,
    LsfSettings,
    parse_lsf_settings,
    parse_reduce_merge_options,
)
from longhaul.config_update import update_reduce_settings
from longhaul.errors import ConfigError
from longhaul.gui.editor import editor_tooltip, open_in_editor
from longhaul.gui.theme import current_theme

_HANDLE_WIDTH = 28


class _ColumnGripDelegate(QStyledItemDelegate):
    """Draw a 6-dot drag grip handle on the right edge of each column row."""

    def __init__(self, list_widget: _ColumnListWidget) -> None:
        super().__init__(list_widget)
        self._list = list_widget

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index) -> None:
        if painter is None:
            return
        full_rect = option.rect
        text_option = QStyleOptionViewItem(option)
        text_option.rect = full_rect.adjusted(0, 0, -_HANDLE_WIDTH, 0)
        super().paint(painter, text_option, index)

        handle_rect = QRect(
            full_rect.right() - _HANDLE_WIDTH + 1,
            full_rect.top(),
            _HANDLE_WIDTH,
            full_rect.height(),
        )
        theme = current_theme()
        hovered = (index.row() == self._list._hover_handle_row)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        color = QColor(theme.ink if (hovered or selected) else theme.muted)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        cx = handle_rect.center().x()
        cy = handle_rect.center().y()
        for dx in (-3.0, 3.0):
            for dy in (-4.5, 0.0, 4.5):
                painter.drawEllipse(round(cx + dx - 1.5), round(cy + dy - 1.5), 3, 3)
        painter.restore()


class _ColumnListWidget(QListWidget):
    """Checklist whose rows reorder strictly by dragging the right-side grip handle."""

    reordered = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hover_handle_row = -1
        self._dragging_handle = False
        self._drag_source_row = -1
        self._drop_indicator_row: int | None = None
        self.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDropIndicatorShown(False)
        self.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        viewport = self.viewport()
        assert viewport is not None
        viewport.setMouseTracking(True)
        viewport.setCursor(Qt.CursorShape.ArrowCursor)
        self.setItemDelegate(_ColumnGripDelegate(self))

    def _drop_row(self, pos: QPoint) -> int:
        """Gap index in ``0..count()`` where a drop at ``pos`` will insert."""
        count = self.count()
        if count == 0:
            return 0
        index = self.indexAt(pos)
        if index.isValid():
            rect = self.visualRect(index)
            return index.row() if pos.y() < rect.center().y() else index.row() + 1
        return 0 if pos.y() <= 0 else count

    def _drop_line_y(self, row: int) -> int | None:
        count = self.count()
        model = self.model()
        viewport = self.viewport()
        if count == 0 or model is None or viewport is None:
            return None
        if row <= 0:
            rect = self.visualRect(model.index(0, 0))
            return max(3, rect.top() + 1) if rect.isValid() else None
        if row >= count:
            rect = self.visualRect(model.index(count - 1, 0))
            return min(viewport.height() - 4, rect.bottom()) if rect.isValid() else None
        rect = self.visualRect(model.index(row, 0))
        return rect.top() if rect.isValid() else None

    def _set_drop_indicator_row(self, row: int | None) -> None:
        if row != self._drop_indicator_row:
            self._drop_indicator_row = row
            viewport = self.viewport()
            if viewport is not None:
                viewport.update()

    def _move_row_to_gap(self, src: int, gap: int) -> bool:
        """Move ``src`` to insertion gap ``gap`` in ``0..count()``. Returns True if moved."""
        count = self.count()
        if src < 0 or src >= count:
            return False
        gap = max(0, min(count, gap))
        if gap in (src, src + 1):
            return False
        dst = gap - 1 if gap > src else gap
        item = self.takeItem(src)
        if item is None:
            return False
        self.insertItem(dst, item)
        self.setCurrentRow(dst)
        self.reordered.emit()
        return True

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        row = self._drop_indicator_row
        if row is None:
            return
        y = self._drop_line_y(row)
        viewport = self.viewport()
        if y is None or viewport is None:
            return
        color = QColor(current_theme().accent)
        painter = QPainter(viewport)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(color, 2)
        painter.setPen(pen)
        left = 6
        right = viewport.width() - 6
        painter.drawLine(left, y, right, y)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(left - 3, y - 3, 6, 6)
        painter.drawEllipse(right - 3, y - 3, 6, 6)
        painter.end()

    def handle_rect(self, row: int) -> QRect:
        """Rect of the right-side drag handle for ``row``, in viewport coordinates."""
        index = self.model().index(row, 0) if self.model() is not None else None
        if index is None or not index.isValid():
            return QRect()
        rect = self.visualRect(index)
        if not rect.isValid():
            return QRect()
        return QRect(
            rect.right() - _HANDLE_WIDTH + 1,
            rect.top(),
            _HANDLE_WIDTH,
            rect.height(),
        )

    def _row_at_handle(self, pos: QPoint) -> int:
        index = self.indexAt(pos)
        if not index.isValid():
            return -1
        rect = self.visualRect(index)
        if rect.right() - _HANDLE_WIDTH + 1 <= pos.x() <= rect.right():
            return index.row()
        return -1

    def _set_cursor_for(self, pos: QPoint) -> None:
        viewport = self.viewport()
        if viewport is None:
            return
        row = self._row_at_handle(pos)
        if row != self._hover_handle_row:
            self._hover_handle_row = row
            viewport.update()
        if self._dragging_handle:
            viewport.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif row >= 0:
            viewport.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            viewport.setCursor(Qt.CursorShape.ArrowCursor)

    def mouseMoveEvent(self, event) -> None:
        self._set_cursor_for(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_handle_row != -1:
            self._hover_handle_row = -1
            viewport = self.viewport()
            if viewport is not None:
                viewport.update()
        if not self._dragging_handle:
            viewport = self.viewport()
            if viewport is not None:
                viewport.setCursor(Qt.CursorShape.ArrowCursor)
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        pos = event.position().toPoint()
        handle_row = self._row_at_handle(pos)
        on_handle = event.button() == Qt.MouseButton.LeftButton and handle_row >= 0
        self._dragging_handle = on_handle
        self._drag_source_row = handle_row if on_handle else -1
        self._set_cursor_for(pos)
        super().mousePressEvent(event)

    def startDrag(self, supportedActions) -> None:
        if not self._dragging_handle:
            return
        try:
            super().startDrag(supportedActions)
        finally:
            self._dragging_handle = False
            self._drag_source_row = -1
            self._set_drop_indicator_row(None)
            viewport = self.viewport()
            if viewport is not None:
                pos = viewport.mapFromGlobal(viewport.cursor().pos())
                self._set_cursor_for(pos)

    def dragEnterEvent(self, event) -> None:
        if event.source() is not self:
            event.ignore()
            return
        self._set_drop_indicator_row(self._drop_row(event.position().toPoint()))
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragMoveEvent(self, event) -> None:
        if event.source() is not self:
            event.ignore()
            return
        self._set_drop_indicator_row(self._drop_row(event.position().toPoint()))
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dragLeaveEvent(self, event) -> None:
        self._set_drop_indicator_row(None)
        super().dragLeaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging_handle = False
        self._drag_source_row = -1
        self._set_drop_indicator_row(None)
        super().mouseReleaseEvent(event)
        self._set_cursor_for(event.position().toPoint())

    def dropEvent(self, event) -> None:
        self._set_drop_indicator_row(None)
        if event.source() is not self:
            event.ignore()
            return
        pos = event.position().toPoint()
        src = self._drag_source_row if self._drag_source_row >= 0 else self.currentRow()
        gap = self._drop_row(pos)
        self._dragging_handle = False
        self._drag_source_row = -1
        self._move_row_to_gap(src, gap)
        # Prevent QAbstractItemView::startDrag from calling clearOrRemove() on MoveAction
        # since we already moved the row atomically above.
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        self._set_cursor_for(pos)

_ALGO_LABELS = {
    "none": "none (full unreduced RC netlist)",
    "ticer": "ticer (RC time-constant elimination)",
    "merge": "merge (collapse small resistors)",
    "lump": "lump (compact RC networks)",
    "ideal-cell": "ideal-cell (short wiring and merge MOSFETs)",
}


class ReduceSettingsPage(QWidget):
    """Settings page for `[spice.lpe.reduce]` (driver cells and decaps)."""

    edited = pyqtSignal()

    def __init__(self, cfg: Config, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cfg = cfg

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Configure <b>[spice.lpe.reduce]</b> applied identically to driver "
            "cells and decap cells."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.algorithm_combo = QComboBox(self)
        for algo in REDUCE_ALGORITHMS:
            self.algorithm_combo.addItem(_ALGO_LABELS.get(algo, algo), algo)
        self.algorithm_combo.setToolTip(
            "RC netlist reduction algorithm applied after cell LPE extraction"
        )
        form.addRow("Algorithm", self.algorithm_combo)

        self.tau_edit = QLineEdit(self)
        self.tau_edit.setPlaceholderText("e.g. 1e-14")
        self.tau_edit.setToolTip("Time constant threshold tau in seconds (used by ticer)")
        form.addRow("Time constant τ (s)", self.tau_edit)

        self.max_fill_spin = QSpinBox(self)
        self.max_fill_spin.setRange(0, 1_000_000)
        self.max_fill_spin.setToolTip(
            "Maximum new fill-in edges per eliminated node (used by ticer)"
        )
        form.addRow("Max fill", self.max_fill_spin)

        self.r_threshold_edit = QLineEdit(self)
        self.r_threshold_edit.setPlaceholderText("e.g. 0.0")
        self.r_threshold_edit.setToolTip(
            "Maximum series resistor value in ohms collapsed by merge"
        )
        form.addRow("R threshold (Ω)", self.r_threshold_edit)

        self.short_body_check = QCheckBox("Short body/bulk terminals to matching rail")
        self.short_body_check.setToolTip(
            "Pass --short-body-to-rail to tie MOS body nodes cleanly to VDD/VSS"
        )
        form.addRow("", self.short_body_check)

        self.merge_devices_combo = QComboBox(self)
        for label, policy in (("Algorithm default", None), ("Enabled", True), ("Disabled", False)):
            self.merge_devices_combo.addItem(label, policy)
        form.addRow("Parallel MOSFET merging", self.merge_devices_combo)
        self.merge_keys_edit = QLineEdit(self)
        self.merge_keys_edit.setPlaceholderText("Exact match")
        self.merge_keys_edit.setToolTip("Comma-separated parameters that must match")
        form.addRow("Merge key parameters", self.merge_keys_edit)
        self.merge_bucket_edit = QLineEdit(self)
        self.merge_bucket_edit.setToolTip("Maximum fingers per group. Use 0 for no limit.")
        form.addRow("Merge bucket size", self.merge_bucket_edit)
        self.merge_sort_edit = QLineEdit(self)
        self.merge_sort_edit.setToolTip("Optional parameter to sort by before splitting buckets")
        form.addRow("Merge sort parameter", self.merge_sort_edit)


        self.hint_label = QLabel("")
        self.hint_label.setWordWrap(True)
        form.addRow("", self.hint_label)
        layout.addLayout(form)
        layout.addStretch(1)

        self.load_from(cfg)

        self.algorithm_combo.currentIndexChanged.connect(self._on_algo_changed)
        self.algorithm_combo.currentIndexChanged.connect(lambda *_: self.edited.emit())
        self.tau_edit.textChanged.connect(lambda *_: self.edited.emit())
        self.max_fill_spin.valueChanged.connect(lambda *_: self.edited.emit())
        self.r_threshold_edit.textChanged.connect(lambda *_: self.edited.emit())
        self.short_body_check.toggled.connect(lambda *_: self.edited.emit())
        self.merge_devices_combo.currentIndexChanged.connect(lambda *_: self.edited.emit())
        for edit in (self.merge_keys_edit, self.merge_bucket_edit, self.merge_sort_edit):
            edit.textChanged.connect(lambda *_: self.edited.emit())


    def _on_algo_changed(self) -> None:
        algo = self.algorithm_combo.currentData()
        reducing = algo != "none"
        self.tau_edit.setEnabled(algo == "ticer")
        self.max_fill_spin.setEnabled(algo == "ticer")
        self.r_threshold_edit.setEnabled(algo == "merge")
        self.short_body_check.setEnabled(reducing)
        for control in (self.merge_devices_combo, self.merge_keys_edit,
                        self.merge_bucket_edit, self.merge_sort_edit):
            control.setEnabled(reducing)
        env_override = os.environ.get("LONGHAUL_REDUCER", "").strip()
        if not reducing:
            note = "Reduction disabled: full RC netlists will be simulated directly."
        elif algo == "ticer":
            note = "ticer reads τ and max fill."
        elif algo == "merge":
            note = "merge reads R threshold."
        elif algo == "lump":
            note = "lump keeps compact resistive paths between device terminals."
        else:
            note = "ideal-cell shorts extracted wiring and merges compatible MOSFETs and caps."
        if reducing and env_override:
            note += f" Note: $LONGHAUL_REDUCER is set ({env_override})."
        self.hint_label.setText(note)

    def load_from(self, cfg: Config) -> None:
        """Populate controls from `cfg`."""
        self._cfg = cfg
        idx = self.algorithm_combo.findData(cfg.reduce_algorithm)
        if idx >= 0:
            self.algorithm_combo.setCurrentIndex(idx)
        self.tau_edit.setText(f"{cfg.reduce_tau:g}")
        self.max_fill_spin.setValue(int(cfg.reduce_max_fill))
        self.r_threshold_edit.setText(f"{cfg.reduce_r_threshold:g}")
        self.short_body_check.setChecked(bool(cfg.reduce_short_body_to_rail))
        self.merge_devices_combo.setCurrentIndex(
            self.merge_devices_combo.findData(cfg.reduce_merge_devices))
        self.merge_keys_edit.setText(", ".join(cfg.reduce_merge_key_params))
        self.merge_bucket_edit.setText(str(cfg.reduce_merge_bucket))
        self.merge_sort_edit.setText(cfg.reduce_merge_sort_param)
        self._on_algo_changed()

    def values(self) -> dict:
        """Validate and return typed `[spice.lpe.reduce]` settings."""
        algorithm = str(self.algorithm_combo.currentData())
        if algorithm == "ticer":
            try:
                tau = float(self.tau_edit.text().strip())
            except ValueError:
                raise ConfigError("spice.lpe.reduce.tau must be a finite number > 0") from None
            if not (math.isfinite(tau) and tau > 0):
                raise ConfigError(f"spice.lpe.reduce.tau must be finite and > 0, got {tau!r}")
        else:
            tau = float(self._cfg.reduce_tau)
        max_fill = int(self.max_fill_spin.value())
        if algorithm == "merge":
            try:
                r_threshold = float(self.r_threshold_edit.text().strip())
            except ValueError:
                raise ConfigError("spice.lpe.reduce.r_threshold must be a finite number >= 0") from None
            if not (math.isfinite(r_threshold) and r_threshold >= 0):
                raise ConfigError(
                    f"spice.lpe.reduce.r_threshold must be finite and >= 0, got {r_threshold!r}")
        else:
            r_threshold = float(self._cfg.reduce_r_threshold)
        merge_options = self._cfg.reduce_merge_options()
        if algorithm != "none":
            try:
                bucket = int(self.merge_bucket_edit.text())
            except ValueError:
                raise ConfigError("spice.lpe.reduce.merge_bucket must be an integer") from None
            keys = self.merge_keys_edit.text().strip()
            table = {"merge_bucket": bucket, "merge_key_params": keys.split(",") if keys else [],
                     "merge_sort_param": self.merge_sort_edit.text()}
            policy = self.merge_devices_combo.currentData()
            if policy is not None:
                table["merge_devices"] = policy
            merge_options = parse_reduce_merge_options(table)
        return {
            "algorithm": algorithm,
            "tau": tau,
            "max_fill": max_fill,
            "r_threshold": r_threshold,
            "short_body_to_rail": bool(self.short_body_check.isChecked()),
            "merge_options": merge_options,
        }


class ExecutionSettingsPage(QScrollArea):
    """Local simulator capacity and LSF settings for every farm run."""

    edited = pyqtSignal()
    _DEFAULT_LSF = LsfSettings(enabled=False, queue="", project=None, max_jobs=20,
                               memory_mb=1024, timeout_s=600.0)
    _FIELDS = (
        ("queue", "Queue (-q)", str),
        ("max_jobs", "Max pending + running jobs", int),
        ("project", "Project (-P)", str),
        ("slots", "Slots per job (-n)", int),
        ("memory_mb", "Memory reservation (-R, MB)", int),
        ("memory_limit_mb", "Memory limit (-M, MB)", int),
        ("select", "Resource selection (-R)", str),
        ("timeout_s", "Job timeout (-W, seconds)", float),
        ("poll_interval_s", "Status polling (seconds)", float),
        ("grace_s", "Shared-file grace period (seconds)", float),
        ("pilot_idle_min", "Pilot idle exit (min, 0 = one job per simulation)", float),
        ("pilot_host", "Pilot TCP host (default: this machine's FQDN)", str),
        ("pilot_port", "Pilot TCP port (0 = OS-chosen; fixed for firewalls)", int),
        ("pilot_pending_limit_min",
         "Pilot pending time limit (-ptl, min; 0 = off)", float),
        ("env", "Forwarded environment variable names", str),
    )

    def __init__(self, cfg: Config, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        body = QWidget()
        self.setWidget(body)
        layout = QVBoxLayout(body)
        local_form = QFormLayout()
        self.local_max_jobs_edit = QLineEdit()
        self.local_max_jobs_edit.setToolTip(
            "0 uses automatic scheduling. A positive limit caps simultaneous "
            "local simulator launches across Solve, Sweep and Optimize."
        )
        local_form.addRow("Max local jobs (0 = automatic)", self.local_max_jobs_edit)
        self.deck_timeout_edit = QLineEdit()
        self.deck_timeout_edit.setToolTip(
            "Sets spice.deck_timeout_min in config.toml: per-deck simulator "
            "timeout in minutes for ngspice, Spectre and the drive measurement "
            "(0 = no timeout)."
        )
        local_form.addRow("Deck timeout (min, 0 = none)", self.deck_timeout_edit)
        layout.addLayout(local_form)

        self.lsf_enabled = QCheckBox("Enable LSF for Solve, Sweep and Optimize")
        layout.addWidget(self.lsf_enabled)
        hint = QLabel("With LSF enabled, Solve, Sweep and Optimize run on the farm. "
                      "Pilots hold each slot between simulations for "
                      "pilot_idle_min minutes; 0 uses one job per simulation.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.lsf_fields = QWidget()
        form = QFormLayout(self.lsf_fields)
        form.setContentsMargins(0, 0, 0, 0)
        self.fields = {}
        for key, label, _ in self._FIELDS:
            edit = QLineEdit()
            form.addRow(label, edit)
            self.fields[key] = edit
            edit.textChanged.connect(self._notify_edited)
        self.fields["queue"].setPlaceholderText("Site queue name")
        self.fields["select"].setPlaceholderText("e.g. type==X86_64")
        self.fields["env"].setPlaceholderText("e.g. CDS_LIC_FILE, SPICE_LIB_DIR")
        self.fields["timeout_s"].setToolTip(
            "Includes queue time. Longhaul rounds up to whole minutes for bsub -W."
        )
        self.fields["pilot_idle_min"].setToolTip(
            "Minutes a pilot job waits for its next simulation before exiting. "
            "0 disables pilots and submits one LSF job per simulation."
        )
        self.fields["pilot_host"].setToolTip(
            "Host name or address the pilot TCP server binds to and pilots "
            "connect to (default: this machine's fully qualified host name)."
        )
        self.fields["pilot_port"].setToolTip(
            "TCP port for pilot connections. 0 lets the OS choose one (written "
            "to <pool>/endpoint.json); set a fixed port where a firewall allows "
            "only specific ports."
        )
        self.fields["pilot_pending_limit_min"].setToolTip(
            "Minutes a pilot may stay pending before LSF cancels it (bsub -ptl). "
            "0 leaves it off; applied only when this LSF supports -ptl."
        )
        self.stage_inputs = QCheckBox("Stage input files in the run’s farm directory")
        form.addRow(self.stage_inputs)
        layout.addWidget(self.lsf_fields)
        layout.addStretch(1)

        self.local_max_jobs_edit.textChanged.connect(self._notify_edited)
        self.deck_timeout_edit.textChanged.connect(self._notify_edited)
        self.stage_inputs.toggled.connect(self._notify_edited)
        self.lsf_enabled.toggled.connect(self.lsf_fields.setEnabled)
        self.lsf_enabled.toggled.connect(self._notify_edited)
        self.load_from(cfg)

    def _notify_edited(self, *_args) -> None:
        self.edited.emit()

    def load_from(self, cfg: Config) -> None:
        self._configured = cfg.execution_lsf is not None
        lsf = cfg.execution_lsf or self._DEFAULT_LSF
        self.local_max_jobs_edit.setText(str(cfg.local_max_jobs))
        self.deck_timeout_edit.setText(f"{cfg.deck_timeout_min:g}")
        self.lsf_enabled.setChecked(lsf.enabled)
        self.lsf_fields.setEnabled(lsf.enabled)
        self.stage_inputs.setChecked(lsf.stage_inputs)
        for key, edit in self.fields.items():
            value = getattr(lsf, key)
            if key == "env":
                value = ", ".join(value)
            edit.setText("" if value is None else str(value))

    @staticmethod
    def _number(text: str, parse, name: str):
        try:
            return parse(text)
        except ValueError:
            kind = "an integer" if parse is int else "a number"
            raise ConfigError(f"{name} must be {kind}") from None

    def values(self) -> dict:
        local = self._number(self.local_max_jobs_edit.text(), int, "execution.local_max_jobs")
        if local < 0:
            raise ConfigError("execution.local_max_jobs must be at least 0")
        timeout = self._number(self.deck_timeout_edit.text(), float,
                               "spice.deck_timeout_min")
        if not (math.isfinite(timeout) and timeout >= 0):
            raise ConfigError(
                f"spice.deck_timeout_min must be finite and >= 0, got {timeout!r}")
        enabled = self.lsf_enabled.isChecked()
        lsf = None
        if enabled or self._configured:
            table = {"enabled": enabled, "stage_inputs": self.stage_inputs.isChecked()}
            for key, _, parse in self._FIELDS:
                text = self.fields[key].text().strip()
                if key == "env":
                    table[key] = text.replace(",", " ").split()
                elif parse is str:
                    table[key] = text
                elif key != "memory_limit_mb" or text:
                    table[key] = self._number(text, parse, f"execution.lsf.{key}")
            lsf = parse_lsf_settings(table)
        return {"local_max_jobs": local, "deck_timeout_min": timeout,
                "execution_lsf": lsf}


class OptimizeTablePage(QWidget):
    """Settings page for `[gui]` Optimize or Sweep results table columns."""

    edited = pyqtSignal()

    HINT = "Drag the handle on the right to reorder; uncheck to hide. Rank is always first."

    def __init__(
        self,
        cfg: Config,
        parent: QWidget | None = None,
        labels: Mapping[str, str] | None = None,
        *,
        column_ids: tuple[str, ...] = OPTIMIZE_COLUMN_IDS,
        order_key: str = "optimize_column_order",
        hidden_key: str = "optimize_hidden_columns",
        default_hidden: Callable[[], Sequence[str]] | None = None,
        table_name: str = "Optimize",
        hint: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._loading = False
        self._labels: dict[str, str] = dict(labels or {})
        self._column_ids = column_ids
        self._order_key = order_key
        self._hidden_key = hidden_key
        self._default_hidden = default_hidden
        self._automatic: tuple[list[str], list[str]] | None = None
        layout = QVBoxLayout(self)
        intro = QLabel(
            f"Choose which columns the <b>{table_name}</b> results table "
            "shows, and their order."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.list = _ColumnListWidget(self)
        layout.addWidget(self.list, 1)
        self.hint_label = QLabel(self.HINT if hint is None else hint)
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        self.load_from(cfg, labels)
        self.list.itemChanged.connect(self._on_item_changed)
        self.list.reordered.connect(self._on_rows_moved)
        model = self.list.model()
        assert model is not None
        model.rowsMoved.connect(self._on_rows_moved)

    def _emit_edited(self) -> None:
        if not self._loading:
            self.edited.emit()

    def _on_rows_moved(self, *_args) -> None:
        self._emit_edited()

    def _on_item_changed(self, item: QListWidgetItem | None) -> None:
        if self._loading or item is None:
            return
        checked = 0
        for index in range(self.list.count()):
            entry = self.list.item(index)
            assert entry is not None
            if entry.checkState() == Qt.CheckState.Checked:
                checked += 1
        if checked == 0 and item.checkState() != Qt.CheckState.Checked:
            self.list.blockSignals(True)
            try:
                item.setCheckState(Qt.CheckState.Checked)
            finally:
                self.list.blockSignals(False)
        self._emit_edited()

    def load_from(self, cfg: Config, labels: Mapping[str, str] | None = None) -> None:
        if labels is not None:
            self._labels = dict(labels)
        self._loading = True
        try:
            self.list.blockSignals(True)
            self.list.clear()
            saved_order = getattr(cfg, self._order_key)
            saved_hidden = getattr(cfg, self._hidden_key)
            self._automatic = None
            if self._default_hidden and not (saved_order or saved_hidden):
                saved_hidden = self._default_hidden()
                self._automatic = (list(self._column_ids), list(saved_hidden))
            order, hidden = arrange(
                self._column_ids, self._column_ids, saved_order, saved_hidden)
            hidden = set(hidden)
            if order and not (set(order) - hidden):
                hidden.discard(order[0])
            for key in order:
                item = QListWidgetItem(self._labels.get(key, key))
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setFlags(
                    (item.flags() | Qt.ItemFlag.ItemIsUserCheckable
                     | Qt.ItemFlag.ItemIsDragEnabled)
                    & ~Qt.ItemFlag.ItemIsDropEnabled)
                item.setCheckState(
                    Qt.CheckState.Unchecked if key in hidden
                    else Qt.CheckState.Checked)
                item.setToolTip("Drag the handle on the right to reorder; uncheck to hide")
                self.list.addItem(item)
        finally:
            self.list.blockSignals(False)
            self._loading = False

    def values(self) -> dict:
        order: list[str] = []
        hidden: list[str] = []
        for index in range(self.list.count()):
            item = self.list.item(index)
            assert item is not None
            key = str(item.data(Qt.ItemDataRole.UserRole))
            order.append(key)
            if item.checkState() != Qt.CheckState.Checked:
                hidden.append(key)
        # Applying unrelated settings should keep automatic Sweep visibility.
        if self._automatic == (order, hidden):
            return {self._order_key: [], self._hidden_key: []}
        return {
            self._order_key: order,
            self._hidden_key: hidden,
        }


class ConfigDialog(QDialog):
    """Modeless dialog for editing `config.toml` settings in sections."""

    reduce_applied = pyqtSignal(dict)

    def __init__(self, parent, *, cfg: Config,
                 on_apply=None, on_validate=None,
                 column_labels=None,
                 sweep_column_labels=None,
                 sweep_default_hidden: Callable[[], Sequence[str]] | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("configDialog")
        self.setModal(False)
        self.setWindowTitle("Configure config.toml")
        self.setMinimumWidth(540)
        self._cfg = cfg
        self._on_apply = on_apply
        self._on_validate = on_validate
        self._column_labels = column_labels
        self._sweep_column_labels = sweep_column_labels

        layout = QVBoxLayout(self)
        path_row = QHBoxLayout()
        self.path_label = QLabel(f"Config file: {cfg.path}")
        self.path_label.setWordWrap(True)
        path_row.addWidget(self.path_label, 1)
        self.open_editor_button = QPushButton("Open in editor", self)
        self.open_editor_button.setToolTip(editor_tooltip("config.toml"))
        self.open_editor_button.clicked.connect(self._open_in_editor)
        path_row.addWidget(self.open_editor_button)
        layout.addLayout(path_row)

        self.tabs = QTabWidget(self)
        self.reduce_page = ReduceSettingsPage(cfg, self)
        self.tabs.addTab(self.reduce_page, "LPE Reducer")

        search_page = QWidget(self)
        search_layout = QVBoxLayout(search_page)
        search_form = QFormLayout()
        self.probe_window_edit = QLineEdit(str(cfg.probe_window), search_page)
        self.probe_window_edit.setToolTip("Sets solve.probe_window in config.toml")
        search_form.addRow("Parallel stage probes", self.probe_window_edit)
        self.stimulus_ramp_edit = QLineEdit(str(cfg.stimulus_ramp_ns), search_page)
        self.stimulus_ramp_edit.setToolTip("Sets solve.stimulus_ramp_ns in config.toml")
        search_form.addRow("Stimulus ramp (ns)", self.stimulus_ramp_edit)
        self.mesh_edit = QLineEdit(
            "auto" if cfg.mesh == DEFAULT_MESH else f"{cfg.mesh:g}", search_page)
        self.mesh_edit.setToolTip(
            'Sets path.mesh in config.toml: "auto" sizes pieces from the coarse '
            "measured worst transition, or enter a maximum piece length in um")
        search_form.addRow("Wire mesh (auto or max µm)", self.mesh_edit)
        self.tran_step_divisor_edit = QLineEdit(
            f"{cfg.tran_step_divisor.default:g}", search_page)
        divisor_note = ""
        if cfg.tran_step_divisor.layers:
            divisor_note = "; per-layer overrides: " + ", ".join(
                f"{name}={value:g}" for name, value in sorted(
                    cfg.tran_step_divisor.layers.items()))
        self.tran_step_divisor_edit.setToolTip(
            "Sets solve.tran_step_divisor in config.toml (step = coarse worst "
            "transition / divisor, > 1)" + divisor_note)
        search_form.addRow("Transition step divisor", self.tran_step_divisor_edit)
        self.mesh_rc_fraction_edit = QLineEdit(
            f"{cfg.mesh_rc_fraction.default:g}", search_page)
        fraction_note = ""
        if cfg.mesh_rc_fraction.layers:
            fraction_note = "; per-layer overrides: " + ", ".join(
                f"{name}={value:g}" for name, value in sorted(
                    cfg.mesh_rc_fraction.layers.items()))
        self.mesh_rc_fraction_edit.setToolTip(
            "Sets path.mesh_rc_fraction in config.toml (auto mesh RC fraction, "
            "0 < f < 1)" + fraction_note)
        search_form.addRow("Mesh RC fraction", self.mesh_rc_fraction_edit)
        self.max_tran_range_low_edit = QLineEdit(
            str(cfg.max_tran_range_ns[0]), search_page)
        self.max_tran_range_low_edit.setToolTip(
            "Sets the low bound of solve.max_tran_range_ns in config.toml")
        search_form.addRow("Max transition range low (ns)", self.max_tran_range_low_edit)
        self.max_tran_range_high_edit = QLineEdit(
            str(cfg.max_tran_range_ns[1]), search_page)
        self.max_tran_range_high_edit.setToolTip(
            "Sets the high bound of solve.max_tran_range_ns in config.toml")
        search_form.addRow("Max transition range high (ns)", self.max_tran_range_high_edit)
        search_layout.addLayout(search_form)
        search_hint = QLabel(
            "Maximum stage counts per round of the aimed search. Use 1 for sequential "
            "probes or 2 to check N and N−1 together when both are available. "
            "With 3 or more, the search can also check N+1. Available workers cap "
            "parallel probes. Optimize runs one probe at a time per candidate."
        )
        search_hint.setWordWrap(True)
        search_layout.addWidget(search_hint)
        search_layout.addStretch(1)
        self.tabs.addTab(search_page, "Stage Search")
        self.execution_page = ExecutionSettingsPage(cfg, self)
        self.tabs.addTab(self.execution_page, "Execution")
        self.optimize_table_page = OptimizeTablePage(
            cfg, self, labels=self._column_label_map())
        self.tabs.addTab(self.optimize_table_page, "Optimize Table")
        self.sweep_table_page = OptimizeTablePage(
            cfg, self,
            labels=self._sweep_column_label_map(),
            column_ids=SWEEP_COLUMN_IDS,
            default_hidden=sweep_default_hidden,
            order_key="sweep_column_order",
            hidden_key="sweep_hidden_columns",
            table_name="Sweep",
            hint="Drag the handle on the right to reorder; uncheck to hide. # is always first.",
        )
        self.tabs.addTab(self.sweep_table_page, "Sweep Table")
        layout.addWidget(self.tabs, 1)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.apply_button = QPushButton("Apply", self)
        self.apply_button.setToolTip(
            "Apply settings in memory for this session and use them for the next solve"
        )
        self.apply_button.clicked.connect(self._apply_only)

        self.save_button = QPushButton("Save to config.toml", self)
        self.save_button.setProperty("primary", True)
        self.save_button.setToolTip(
            "Write changes to config.toml (keeping comments and a new numbered "
            ".bak backup) and apply to this session"
        )
        self.save_button.clicked.connect(self._save_and_apply)

        self.reset_button = QPushButton("Reset", self)
        self.reset_button.clicked.connect(self._reset)

        self.close_button = QPushButton("Close", self)
        self.close_button.clicked.connect(self.close)

        buttons.addStretch(1)
        buttons.addWidget(self.reset_button)
        buttons.addWidget(self.apply_button)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

        self.reduce_page.edited.connect(self._clear_status)
        self.execution_page.edited.connect(self._clear_status)
        self.optimize_table_page.edited.connect(self._clear_status)
        self.sweep_table_page.edited.connect(self._clear_status)
        self.probe_window_edit.textChanged.connect(self._clear_status)
        for edit in (self.stimulus_ramp_edit, self.max_tran_range_low_edit,
                     self.max_tran_range_high_edit, self.mesh_edit,
                     self.tran_step_divisor_edit, self.mesh_rc_fraction_edit):
            edit.textChanged.connect(self._clear_status)
        self._refresh_save_enabled()

    def _column_label_map(self) -> dict[str, str]:
        if callable(self._column_labels):
            return dict(self._column_labels())
        if isinstance(self._column_labels, Mapping):
            return dict(self._column_labels)
        return {}

    def _sweep_column_label_map(self) -> dict[str, str]:
        if callable(self._sweep_column_labels):
            return dict(self._sweep_column_labels())
        if isinstance(self._sweep_column_labels, Mapping):
            return dict(self._sweep_column_labels)
        return {}

    def _refresh_save_enabled(self) -> None:
        p = self._cfg.path
        exists = p.is_file()
        writable = exists and os.access(p, os.W_OK)
        self.save_button.setEnabled(writable)
        self.open_editor_button.setEnabled(exists)
        self.open_editor_button.setToolTip(
            editor_tooltip("config.toml") if exists else f"{p} does not exist")
        if not writable:
            self.save_button.setToolTip(f"{p} does not exist or is not writable")
        else:
            self.save_button.setToolTip(
                "Write changes to config.toml (keeping comments and a new numbered "
                ".bak backup) and apply to this session"
            )

    def _open_in_editor(self) -> None:
        ok, error = open_in_editor(self._cfg.path)
        if not ok:
            self.status_label.setText(f"error: {error}")
        else:
            self.status_label.setText(f"Opened {self._cfg.path} in editor.")

    def _clear_status(self) -> None:
        self.status_label.setText("")

    def refresh_from(self, cfg: Config) -> None:
        """Reload controls from `cfg`."""
        self._cfg = cfg
        self.path_label.setText(f"Config file: {cfg.path}")
        self.reduce_page.load_from(cfg)
        self.execution_page.load_from(cfg)
        self.probe_window_edit.setText(str(cfg.probe_window))
        self.stimulus_ramp_edit.setText(f"{cfg.stimulus_ramp_ns:g}")
        self.max_tran_range_low_edit.setText(f"{cfg.max_tran_range_ns[0]:g}")
        self.max_tran_range_high_edit.setText(f"{cfg.max_tran_range_ns[1]:g}")
        self.mesh_edit.setText(
            "auto" if cfg.mesh == DEFAULT_MESH else f"{cfg.mesh:g}")
        self.tran_step_divisor_edit.setText(f"{cfg.tran_step_divisor.default:g}")
        self.mesh_rc_fraction_edit.setText(f"{cfg.mesh_rc_fraction.default:g}")
        self.optimize_table_page.load_from(cfg, self._column_label_map())
        self.sweep_table_page.load_from(cfg, self._sweep_column_label_map())
        self._refresh_save_enabled()

    def refresh_columns_from(self, cfg: Config) -> None:
        """Reload only the table column pages, keeping other tabs' edits."""
        self._cfg = cfg
        self.path_label.setText(f"Config file: {cfg.path}")
        self.optimize_table_page.load_from(cfg, self._column_label_map())
        self.sweep_table_page.load_from(cfg, self._sweep_column_label_map())
        self._refresh_save_enabled()

    def _reset(self) -> None:
        self.refresh_from(self._cfg)
        self.status_label.setText("Reset to current active configuration.")

    def _settings(self) -> dict:
        try:
            probe_window = int(self.probe_window_edit.text())
        except ValueError:
            probe_window = 0
        if probe_window < 1:
            raise ConfigError("solve.probe_window must be an integer of at least 1")
        try:
            stimulus_ramp = float(self.stimulus_ramp_edit.text().strip())
        except ValueError:
            raise ConfigError(
                "solve.stimulus_ramp_ns must be a finite positive number") from None
        if not (math.isfinite(stimulus_ramp) and stimulus_ramp > 0):
            raise ConfigError(
                f"solve.stimulus_ramp_ns must be finite and > 0, got {stimulus_ramp!r}")
        limits = []
        for edit, which in ((self.max_tran_range_low_edit, "low"),
                            (self.max_tran_range_high_edit, "high")):
            try:
                value = float(edit.text().strip())
            except ValueError:
                raise ConfigError(
                    "solve.max_tran_range_ns must hold two finite positive "
                    f"numbers, got non-number {which}") from None
            if not (math.isfinite(value) and value > 0):
                raise ConfigError(
                    "solve.max_tran_range_ns must hold two finite positive "
                    f"numbers, got {which} {value!r}")
            limits.append(value)
        low, high = limits
        if low >= high:
            raise ConfigError(
                f"solve.max_tran_range_ns must have low < high, got {low!r}..{high!r}")
        mesh_text = self.mesh_edit.text().strip()
        if mesh_text == DEFAULT_MESH:
            mesh: str | float = DEFAULT_MESH
        else:
            try:
                mesh = float(mesh_text)
            except ValueError:
                raise ConfigError(
                    'config key path.mesh must be "auto" or a finite number of um '
                    f"above 0, got {mesh_text!r}") from None
            if not (math.isfinite(mesh) and mesh > 0):
                raise ConfigError(
                    'config key path.mesh must be "auto" or a finite number of um '
                    f"above 0, got {mesh_text!r}")
        try:
            divisor = float(self.tran_step_divisor_edit.text().strip())
        except ValueError:
            raise ConfigError(
                "config key solve.tran_step_divisor must be a finite number > 1") from None
        if not (math.isfinite(divisor) and divisor > 1):
            raise ConfigError(
                f"config key solve.tran_step_divisor must be a finite number > 1, "
                f"got {divisor!r}")
        try:
            fraction = float(self.mesh_rc_fraction_edit.text().strip())
        except ValueError:
            raise ConfigError(
                "config key path.mesh_rc_fraction must be a finite number strictly "
                "between 0 and 1") from None
        if not (math.isfinite(fraction) and 0 < fraction < 1):
            raise ConfigError(
                "config key path.mesh_rc_fraction must be a finite number strictly "
                f"between 0 and 1, got {fraction!r}")
        return {**self.reduce_page.values(), **self.execution_page.values(),
                **self.optimize_table_page.values(),
                **self.sweep_table_page.values(),
                "probe_window": probe_window,
                "stimulus_ramp_ns": stimulus_ramp,
                "max_tran_range_ns": (low, high),
                "mesh": mesh,
                "tran_step_divisor": LayerSetting(
                    divisor, dict(self._cfg.tran_step_divisor.layers)),
                "mesh_rc_fraction": LayerSetting(
                    fraction, dict(self._cfg.mesh_rc_fraction.layers))}

    def _apply_settings(self, values: dict) -> None:
        if self._on_apply is not None:
            self._on_apply(values)
        self.reduce_applied.emit({key: value for key, value in values.items()
                                  if key not in ("probe_window", "local_max_jobs", "execution_lsf")})

    def _apply_only(self) -> bool:
        try:
            self._apply_settings(self._settings())
        except (ConfigError, OSError, ValueError) as exc:
            self.status_label.setText(f"Error: {exc}")
            return False
        self.status_label.setText("Applied settings to this session.")
        return True

    def _save_and_apply(self) -> None:
        try:
            values = self._settings()
            if self._on_validate is not None:
                self._on_validate(values)
            update_reduce_settings(
                self._cfg.path,
                algorithm=values["algorithm"],
                tau=values["tau"],
                max_fill=values["max_fill"],
                r_threshold=values["r_threshold"],
                short_body_to_rail=values["short_body_to_rail"],
                merge_options=values["merge_options"],
                probe_window=values["probe_window"],
                stimulus_ramp_ns=values["stimulus_ramp_ns"],
                max_tran_range_ns=values["max_tran_range_ns"],
                mesh=values["mesh"],
                tran_step_divisor=values["tran_step_divisor"],
                mesh_rc_fraction=values["mesh_rc_fraction"],
                local_max_jobs=values["local_max_jobs"],
                deck_timeout_min=values["deck_timeout_min"],
                execution_lsf=values["execution_lsf"],
                optimize_column_order=values["optimize_column_order"],
                optimize_hidden_columns=values["optimize_hidden_columns"],
                sweep_column_order=values["sweep_column_order"],
                sweep_hidden_columns=values["sweep_hidden_columns"],
            )
            self._apply_settings(values)
        except (ConfigError, OSError, ValueError) as exc:
            self.status_label.setText(f"Error: {exc}")
            return
        self._refresh_save_enabled()
        self.status_label.setText(f"Saved settings to {self._cfg.path.name} and applied.")

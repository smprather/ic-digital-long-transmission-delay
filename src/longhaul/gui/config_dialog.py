"""GUI editor for `config.toml`, organized by configuration section."""

import math
import os
from pathlib import Path

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from longhaul.config import (
    REDUCE_ALGORITHMS, Config, parse_reduce_merge_options, resolve_reducer_binary,
)
from longhaul.config_update import read_raw_reduce_binary, update_reduce_settings
from longhaul.errors import ConfigError

_ALGO_LABELS = {
    "none": "none (full unreduced RC netlist)",
    "ticer": "ticer (RC time-constant elimination)",
    "merge": "merge (collapse small resistors)",
    "lump": "lump (compact RC networks)",
    "ideal-cell": "ideal-cell (short wiring and merge MOSFETs)",
}


def _display_binary_path(chosen: str, config_dir: Path) -> str:
    """Prefer a config-relative path when the picked file sits inside `config_dir`."""
    p = Path(chosen).expanduser()
    try:
        rel = p.resolve().relative_to(config_dir.resolve())
        return str(rel)
    except ValueError:
        return chosen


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
        form.addRow("R threshold (ohm)", self.r_threshold_edit)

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

        binary_row = QHBoxLayout()
        self.binary_edit = QLineEdit(self)
        self.binary_edit.setPlaceholderText("bin/spice-subckt-rc-reduce or $LONGHAUL_REDUCER")
        self.binary_edit.setToolTip(
            "Path to spice-subckt-rc-reduce (relative paths resolve from config directory)"
        )
        self.browse_button = QPushButton("Browse…", self)
        self.browse_button.clicked.connect(self._browse_binary)
        binary_row.addWidget(self.binary_edit, 1)
        binary_row.addWidget(self.browse_button)
        form.addRow("Reducer binary", binary_row)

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
        self.binary_edit.textChanged.connect(lambda *_: self.edited.emit())
        self.merge_devices_combo.currentIndexChanged.connect(lambda *_: self.edited.emit())
        for edit in (self.merge_keys_edit, self.merge_bucket_edit, self.merge_sort_edit):
            edit.textChanged.connect(lambda *_: self.edited.emit())


    def _browse_binary(self) -> None:
        start_dir = str(self._cfg.config_dir)
        current = self.binary_edit.text().strip()
        if current:
            resolved = resolve_reducer_binary(current, self._cfg.config_dir)
            if resolved is not None and resolved.parent.is_dir():
                start_dir = str(resolved.parent)
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "Select spice-subckt-rc-reduce binary", start_dir)
        if chosen:
            self.binary_edit.setText(_display_binary_path(chosen, self._cfg.config_dir))

    def _on_algo_changed(self) -> None:
        algo = self.algorithm_combo.currentData()
        reducing = algo != "none"
        self.tau_edit.setEnabled(algo == "ticer")
        self.max_fill_spin.setEnabled(algo == "ticer")
        self.r_threshold_edit.setEnabled(algo == "merge")
        self.short_body_check.setEnabled(reducing)
        self.binary_edit.setEnabled(reducing)
        self.browse_button.setEnabled(reducing)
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

    def load_from(self, cfg: Config, *, binary_text: str | None = None) -> None:
        """Populate controls from `cfg` and raw `config.toml` binary path."""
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
        if binary_text is not None:
            raw_binary = binary_text
        else:
            raw_binary = read_raw_reduce_binary(cfg.path) if cfg.path.is_file() else ""
        self.binary_edit.setText(raw_binary)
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
        binary_text = self.binary_edit.text().strip()
        return {
            "algorithm": algorithm,
            "tau": tau,
            "max_fill": max_fill,
            "r_threshold": r_threshold,
            "short_body_to_rail": bool(self.short_body_check.isChecked()),
            "binary_text": binary_text,
            "merge_options": merge_options,
        }


class ConfigDialog(QDialog):
    """Modeless dialog for editing `config.toml` settings in sections."""

    reduce_applied = pyqtSignal(dict)

    def __init__(self, parent, *, cfg: Config,
                 on_apply=None, on_validate=None) -> None:
        super().__init__(parent)
        self.setObjectName("configDialog")
        self.setModal(False)
        self.setWindowTitle("Configure config.toml")
        self.setMinimumWidth(540)
        self._cfg = cfg
        self._on_apply = on_apply
        self._on_validate = on_validate
        self._active_binary_text: str | None = None

        layout = QVBoxLayout(self)
        self.path_label = QLabel(f"Config file: {cfg.path}")
        self.path_label.setWordWrap(True)
        layout.addWidget(self.path_label)

        self.tabs = QTabWidget(self)
        self.reduce_page = ReduceSettingsPage(cfg, self)
        self.tabs.addTab(self.reduce_page, "LPE Reducer")
        layout.addWidget(self.tabs, 1)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.apply_button = QPushButton("Apply", self)
        self.apply_button.setToolTip(
            "Apply reducer settings in memory for this session and re-solve"
        )
        self.apply_button.clicked.connect(self._apply_only)

        self.save_button = QPushButton("Save to config.toml", self)
        self.save_button.setProperty("primary", True)
        self.save_button.setToolTip(
            "Write changes to config.toml (keeping comments and a .bak backup) "
            "and apply to this session"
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
        self._refresh_save_enabled()

    def _refresh_save_enabled(self) -> None:
        p = self._cfg.path
        writable = p.is_file() and os.access(p, os.W_OK)
        self.save_button.setEnabled(writable)
        if not writable:
            self.save_button.setToolTip(f"{p} does not exist or is not writable")
        else:
            self.save_button.setToolTip(
                "Write changes to config.toml (keeping comments and a .bak backup) "
                "and apply to this session"
            )

    def _clear_status(self) -> None:
        self.status_label.setText("")

    def refresh_from(self, cfg: Config, *, binary_text: str | None = None) -> None:
        """Reload controls from `cfg`."""
        self._cfg = cfg
        if binary_text is not None:
            self._active_binary_text = binary_text
        self.path_label.setText(f"Config file: {cfg.path}")
        self.reduce_page.load_from(cfg, binary_text=self._active_binary_text)
        self._refresh_save_enabled()

    def _reset(self) -> None:
        self.reduce_page.load_from(self._cfg, binary_text=self._active_binary_text)
        self.status_label.setText("Reset to current active configuration.")

    def _apply_only(self) -> bool:
        try:
            values = self.reduce_page.values()
            if self._on_apply is not None:
                self._on_apply(values)
            else:
                self._active_binary_text = values["binary_text"]
            self.reduce_applied.emit(values)
        except (ConfigError, OSError, ValueError) as exc:
            self.status_label.setText(f"Error: {exc}")
            return False
        self.status_label.setText("Applied reducer settings to this session.")
        return True

    def _save_and_apply(self) -> None:
        try:
            values = self.reduce_page.values()
            if self._on_validate is not None:
                self._on_validate(values)
            update_reduce_settings(
                self._cfg.path,
                algorithm=values["algorithm"],
                tau=values["tau"],
                max_fill=values["max_fill"],
                r_threshold=values["r_threshold"],
                short_body_to_rail=values["short_body_to_rail"],
                binary=values["binary_text"],
                merge_options=values["merge_options"],
            )
            self._active_binary_text = None
            if self._on_apply is not None:
                self._on_apply(values)
            self.reduce_applied.emit(values)
        except (ConfigError, OSError, ValueError) as exc:
            self.status_label.setText(f"Error: {exc}")
            return
        self._refresh_save_enabled()
        self.status_label.setText(
            f"Saved [spice.lpe.reduce] to {self._cfg.path.name} and applied."
        )

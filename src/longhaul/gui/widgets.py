"""Slider widgets: a continuous one with an editable maximum, and a discrete one."""

import math
from collections.abc import Sequence

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QSlider, QWidget

from longhaul.config import Range

_STEPS = 1000


class FloatSlider(QWidget):
    """A continuous slider with a value read-out and a box that sets its maximum."""

    valueChanged = pyqtSignal(float)

    def __init__(self, label: str, unit: str, rng: Range, decimals: int,
                 log: bool = False) -> None:
        super().__init__()
        self._unit = unit
        self._decimals = decimals
        self._log = log
        self._min = rng.min
        self._max = rng.max
        self._value = min(max(rng.default, rng.min), rng.max)

        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(0, _STEPS)
        self._readout = QLabel()
        self._readout.setMinimumWidth(110)
        self._max_box = QLineEdit()
        self._max_box.setObjectName("max")
        self._max_box.setMaximumWidth(80)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        name = QLabel(label)
        name.setMinimumWidth(70)
        row.addWidget(name)
        row.addWidget(self._slider, 1)
        row.addWidget(self._readout)
        row.addWidget(QLabel("max"))
        row.addWidget(self._max_box)

        self._slider.valueChanged.connect(self._on_slider)
        self._max_box.editingFinished.connect(self._on_max_edited)
        self._refresh()

    def value(self) -> float:
        return self._value

    def maximum(self) -> float:
        return self._max

    def setValue(self, value: float) -> None:
        value = min(max(float(value), self._min), self._max)
        if value == self._value:
            return
        self._value = value
        self._refresh()
        self.valueChanged.emit(value)

    def setBounds(self, low: float, high: float) -> None:
        if not (math.isfinite(low) and math.isfinite(high) and high > low):
            return
        self._min, self._max = low, high
        old = self._value
        self._value = min(max(old, low), high)
        self._refresh()
        if self._value != old:
            self.valueChanged.emit(self._value)

    def _position(self) -> int:
        span = self._max - self._min
        if span <= 0:
            return 0
        if self._log and self._min > 0:
            frac = math.log(self._value / self._min) / math.log(self._max / self._min)
        else:
            frac = (self._value - self._min) / span
        return round(frac * _STEPS)

    def _from_position(self, pos: int) -> float:
        frac = pos / _STEPS
        if self._log and self._min > 0:
            return self._min * (self._max / self._min) ** frac
        return self._min + frac * (self._max - self._min)

    def _refresh(self) -> None:
        self._slider.blockSignals(True)
        self._slider.setValue(self._position())
        self._slider.blockSignals(False)
        self._readout.setText(f"{self._value:.{self._decimals}f} {self._unit}")
        self._max_box.setText(f"{self._max:g}")

    def _on_slider(self, pos: int) -> None:
        self.setValue(self._from_position(pos))

    def _on_max_edited(self) -> None:
        try:
            new_max = float(self._max_box.text())
        except ValueError:
            new_max = math.nan
        if not (math.isfinite(new_max) and new_max > self._min):
            self._max_box.setText(f"{self._max:g}")
            return
        self.setBounds(self._min, new_max)


class ChoiceSlider(QWidget):
    """A discrete slider over named choices, with a label showing the current one."""

    changed = pyqtSignal(str)

    def __init__(self, label: str, choices: Sequence[str]) -> None:
        super().__init__()
        self._choices: list[str] = list(choices)
        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self._slider.setPageStep(1)
        self._readout = QLabel()
        self._readout.setMinimumWidth(80)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        name = QLabel(label)
        name.setMinimumWidth(70)
        row.addWidget(name)
        row.addWidget(self._slider, 1)
        row.addWidget(self._readout)

        self._slider.valueChanged.connect(self._on_slider)
        self._apply(0)

    def value(self) -> str:
        return self._choices[self._slider.value()]

    def setValue(self, value: str) -> None:
        self._slider.setValue(self._choices.index(value))

    def setChoices(self, choices: Sequence[str], keep: str | None = None) -> None:
        """Replace the choices; keep `keep` if present, else the first. Never emits."""
        self._choices = list(choices)
        self._apply(self._choices.index(keep) if keep in self._choices else 0)

    def _apply(self, index: int) -> None:
        self._slider.blockSignals(True)
        self._slider.setRange(0, max(len(self._choices) - 1, 0))
        self._slider.setValue(index)
        self._slider.blockSignals(False)
        self._readout.setText(self._choices[index] if self._choices else "")

    def _on_slider(self, index: int) -> None:
        self._readout.setText(self._choices[index])
        self.changed.emit(self._choices[index])

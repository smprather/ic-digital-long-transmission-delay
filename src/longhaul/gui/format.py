"""The shared GUI display formatter.

The CLI, JSON and files keep the ASCII names and units from `outputs.py`; this
module turns them into the one GUI spelling: µm, µm², ×, global time/length
units (auto / ps / ns and auto / µm / mm) and column units.
"""

import math
import re
from dataclasses import dataclass
from typing import Any

from longhaul import outputs
from longhaul.config import (
    DEFAULT_GUI_LENGTH_UNIT,
    DEFAULT_GUI_TIME_UNIT,
    GUI_LENGTH_UNITS,
    GUI_TIME_UNITS,
)

EM_DASH = outputs.EM_DASH


@dataclass(frozen=True)
class DisplayUnits:
    """Active GUI display/input unit preferences."""

    time: str = DEFAULT_GUI_TIME_UNIT      # "auto" | "ps" | "ns"
    length: str = DEFAULT_GUI_LENGTH_UNIT  # "auto" | "um" | "mm"

    @property
    def input_time_unit(self) -> str:
        """Concrete unit used by time input editors (`Max transition`, `Period`)."""
        return "ps" if self.time == "ps" else "ns"

    @property
    def input_time_scale(self) -> float:
        """Factor converting canonical `ns` into the active input time unit."""
        return 1000.0 if self.time == "ps" else 1.0

    @property
    def input_length_unit(self) -> str:
        """Concrete unit used by route-length input editors (`Length`)."""
        return "mm" if self.length == "mm" else "µm"

    @property
    def input_length_scale(self) -> float:
        """Factor converting canonical `µm` into the active input length unit."""
        return 1e-3 if self.length == "mm" else 1.0


_UNITS = DisplayUnits()


def current_units() -> DisplayUnits:
    """Return the active GUI display/input unit preferences."""
    return _UNITS


def set_units(*, time: str | None = None, length: str | None = None) -> DisplayUnits:
    """Update the active GUI display/input unit preferences."""
    global _UNITS
    next_time = _UNITS.time if time is None else time
    next_length = _UNITS.length if length is None else length
    if next_time not in GUI_TIME_UNITS:
        raise ValueError(f"unknown time unit {next_time!r} (valid: {', '.join(GUI_TIME_UNITS)})")
    if next_length not in GUI_LENGTH_UNITS:
        raise ValueError(
            f"unknown length unit {next_length!r} (valid: {', '.join(GUI_LENGTH_UNITS)})")
    _UNITS = DisplayUnits(time=next_time, length=next_length)
    return _UNITS


def unit_text(text: str) -> str:
    """Replace ASCII unit tokens with their GUI symbols."""
    text = re.sub(r"\bum2\b", "µm²", text)
    text = re.sub(r"\bum\b", "µm", text)
    text = re.sub(r"\b([qryzafpnumkMGTPEZYRQ]?)ohm\b", r"\1Ω", text)
    text = text.replace("x min", "× min")
    text = re.sub(r"(?<=\d)x ideal\b", " × ideal", text)
    text = re.sub(r"\bx (?=[0-9])", "×", text)
    return text


def format_um(value: float) -> str:
    return f"{round(value, 4):g} µm"


def _zero_unit(unit: str) -> str:
    leading, sep, suffix = unit.partition("/")
    suffix = f"/{suffix}" if sep else ""
    if leading == "s":
        return f"ps{unit_text(suffix)}"
    if leading == "um":
        return f"µm{unit_text(suffix)}"
    if leading == "um2":
        return f"µm²{unit_text(suffix)}"
    return unit_text(unit)


def format_si(value: float | None, unit: str, *, zero_unit: str | None = None) -> str:
    """A GUI SI value with auto-scaled prefix, GUI symbols and a row/column unit for zero."""
    if value is None:
        return EM_DASH
    if value == 0:
        return f"0 {zero_unit or _zero_unit(unit)}"
    if not math.isfinite(value):
        return f"{value} {unit_text(unit)}"
    if unit == "um":
        return f"{outputs._render(value)} µm"
    return unit_text(outputs.format_si(value, unit))


def format_time(
    seconds: float | None,
    *,
    zero_unit: str = "ps",
    time_unit: str | None = None,
) -> str:
    """Format a duration in seconds using the active (or overridden) time unit."""
    mode = _UNITS.time if time_unit is None else time_unit
    if seconds is None:
        return EM_DASH
    if not math.isfinite(seconds):
        return f"{seconds} {mode if mode != 'auto' else 's'}"
    if mode == "ps":
        return "0 ps" if seconds == 0 else f"{outputs._render(seconds * 1e12)} ps"
    if mode == "ns":
        return "0 ns" if seconds == 0 else f"{outputs._render(seconds * 1e9)} ns"
    return format_si(seconds, "s", zero_unit=zero_unit)


def format_route_length(
    length_um: float | None,
    *,
    length_unit: str | None = None,
    signed: bool = False,
    sig: int | None = None,
    exact: bool = False,
) -> str:
    """Format a route, stage, or stagger length in `µm` or `mm`."""
    mode = _UNITS.length if length_unit is None else length_unit
    if length_um is None:
        return EM_DASH
    if not math.isfinite(length_um):
        return f"{length_um} {'mm' if mode == 'mm' else 'µm'}"
    if length_um == 0:
        unit = "mm" if mode == "mm" else "µm"
        return f"{'+0' if signed else '0'} {unit}"
    use_mm = mode == "mm" or (mode == "auto" and abs(length_um) >= 1000.0)
    scaled = length_um / 1000.0 if use_mm else length_um
    unit = "mm" if use_mm else "µm"
    if exact:
        rendered = f"{abs(scaled):g}"
    elif sig is not None:
        rendered = f"{abs(scaled):.{sig}g}"
    else:
        rendered = outputs._render(abs(scaled))
    sign = "-" if scaled < 0 else ("+" if signed else "")
    return f"{sign}{rendered} {unit}"


def format_delay_per_mm(
    delay_per_um_s: float | None,
    *,
    time_unit: str | None = None,
) -> str:
    """Format a delay-per-length metric (`s/µm`) in `ps/mm` or `ns/mm`."""
    mode = _UNITS.time if time_unit is None else time_unit
    if delay_per_um_s is None:
        return EM_DASH
    unit = "ns/mm" if mode == "ns" else "ps/mm"
    if not math.isfinite(delay_per_um_s):
        return f"{delay_per_um_s} {unit}"
    if delay_per_um_s == 0:
        return f"0 {unit}"
    scale = 1e12 if mode == "ns" else 1e15
    return f"{outputs._render(delay_per_um_s * scale)} {unit}"


_GUI_OUTPUT_LABELS = {
    "ir_drop_v": "Worst IR drop",
    "ir_drop_pct": "Worst IR drop / VDD",
}


def format_output(output: outputs.Output, value, result=None) -> str:
    """A registry value in GUI spelling, respecting global time/length units."""
    if value is None:
        return EM_DASH
    if output.name == "ir_drop_pct":
        return f"{value:.2f} %"
    if output.name == "delay_per_um_s":
        return format_delay_per_mm(value)
    if output.name == "stage_length_um":
        return format_route_length(value)
    if (output.unit == "s" and output.kind == "number" and output.template is None
            and output.display is None):
        return format_time(value)
    if output.unit == "um" and output.display is None and output.template is None \
            and output.kind == "number":
        return format_si(value, "um")
    return unit_text(outputs.format_output(output, value))


def output_label(output: outputs.Output, result: Any = None) -> str:
    return unit_text(_GUI_OUTPUT_LABELS.get(output.name, outputs.label(output, result)))


def count_noun(count: int, singular: str, plural: str | None = None) -> str:
    """A count and its correctly pluralised noun, with thousands separators."""
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count:,} {word}"


def format_limit_ns(seconds: float, *, time_unit: str | None = None) -> str:
    """A transition limit shown in the active input time unit (`ns` or `ps`)."""
    mode = _UNITS.time if time_unit is None else time_unit
    if mode == "ps":
        return f"{seconds * 1e12:g} ps"
    return f"{seconds * 1e9:g} ns"


def format_period_ns(period_ns: float, *, time_unit: str | None = None) -> str:
    """A cycle period shown in the active input time unit (`ns` or `ps`)."""
    mode = _UNITS.time if time_unit is None else time_unit
    if mode == "ps":
        return f"{period_ns * 1e3:g} ps"
    return f"{period_ns:g} ns"


def time_column_unit(
    max_seconds: float | None, *, time_unit: str | None = None
) -> tuple[str, float]:
    """The one unit for a time column/axis, honouring the global time unit."""
    mode = _UNITS.time if time_unit is None else time_unit
    if mode == "ps":
        return "ps", 1e12
    if mode == "ns":
        return "ns", 1e9
    max_ps = 0.0 if max_seconds is None else abs(max_seconds) * 1e12
    if max_ps >= 1000.0:
        return "ns", 1e9
    return "ps", 1e12


def delay_per_mm_column_unit(*, time_unit: str | None = None) -> tuple[str, float]:
    """Unit and scale (from `s/µm`) for a delay-per-length column/axis."""
    mode = _UNITS.time if time_unit is None else time_unit
    if mode == "ns":
        return "ns/mm", 1e12
    return "ps/mm", 1e15


def length_column_unit(
    max_um: float | None, *, length_unit: str | None = None
) -> tuple[str, float]:
    """Unit and scale (from `µm`) for a route/stage length column/axis."""
    mode = _UNITS.length if length_unit is None else length_unit
    if mode == "mm":
        return "mm", 1e-3
    if mode == "um":
        return "µm", 1.0
    if max_um is not None and abs(max_um) >= 1000.0:
        return "mm", 1e-3
    return "µm", 1.0


def column_value(value: float | None, scale: float, decimals: int = 1) -> str:
    return "" if value is None else f"{value * scale:.{decimals}f}"


def format_multiplier(value: float, decimals: int = 1) -> str:
    return f"{value:.{decimals}f} × min"


def format_clock(seconds: float) -> str:
    """Format elapsed wall time as ``M:SS`` (or ``H:MM:SS`` past one hour)."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def is_unfinished_status(text: str) -> bool:
    """True when a saved status string represents a run still in progress."""
    lowered = text.strip().lower()
    if not lowered:
        return False
    terminal_prefixes = (
        "done",
        "stopped",
        "aborted",
        "error:",
        "converged",
        "interrupted run recovered:",
        "cancelled",
    )
    return not lowered.startswith(terminal_prefixes)

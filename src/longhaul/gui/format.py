"""The shared GUI display formatter.

The CLI, JSON and files keep the ASCII names and units from `outputs.py`; this
module turns them into the one GUI spelling: µm, µm², ×, auto-scaled times and
column units chosen from the column's largest value.
"""

import math
import re
from typing import Any

from longhaul import outputs

EM_DASH = outputs.EM_DASH


def unit_text(text: str) -> str:
    """Replace ASCII unit tokens with their GUI symbols."""
    text = re.sub(r"\bum2\b", "µm²", text)
    text = re.sub(r"\bum\b", "µm", text)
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


_GUI_OUTPUT_LABELS = {
    "ir_drop_v": "Worst IR drop",
    "ir_drop_pct": "Worst IR drop / VDD",
}


def format_output(output: outputs.Output, value, result=None) -> str:
    """A registry value in GUI spelling. Zero times keep their kind's unit."""
    if value is None:
        return EM_DASH
    if output.name == "ir_drop_pct":
        return f"{value:.2f} %"
    if (output.unit == "s" and output.kind == "number" and output.template is None
            and output.display is None):
        return format_si(value, "s")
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


def format_time(seconds: float | None, *, zero_unit: str = "ps") -> str:
    return format_si(seconds, "s", zero_unit=zero_unit)


def format_limit_ns(seconds: float) -> str:
    """A transition limit shown in ns, keeping its parameter unit."""
    ns = seconds * 1e9
    return f"{ns:g} ns"


def time_column_unit(max_seconds: float | None) -> tuple[str, float]:
    """The one unit for a time column/axis: ns at 1000 ps or more, else ps."""
    max_ps = 0.0 if max_seconds is None else abs(max_seconds) * 1e12
    if max_ps >= 1000.0:
        return "ns", 1e9
    return "ps", 1e12


def column_value(value: float | None, scale: float, decimals: int = 1) -> str:
    return "" if value is None else f"{value * scale:.{decimals}f}"


def format_multiplier(value: float, decimals: int = 1) -> str:
    return f"{value:.{decimals}f} × min"

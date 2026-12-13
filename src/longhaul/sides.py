"""Neighbor (side-route) settings: what sits beside the victim wire."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from longhaul.errors import PlanError, RouteError

MODES = ("same", "opposite", "static0", "shield")

MODE_LABELS = {"same": "Same polarity", "opposite": "Opposite polarity",
               "static0": "Static 0", "shield": "Grounded shield"}

TIMINGS = ("launched", "aligned")

TIMING_LABELS = {"launched": "Launched together",
                 "aligned": "Re-aligned at every stage"}


@dataclass(frozen=True)
class Aggressor:
    mode: str = "opposite"
    phase_deg: float = 0.0
    stagger: float = 0.0


def _effective_aggressor(aggressor: Aggressor) -> Aggressor:
    if aggressor.mode == "shield":
        return replace(aggressor, phase_deg=0.0, stagger=0.0)
    if aggressor.mode == "static0":
        return replace(aggressor, phase_deg=0.0)
    return aggressor


@dataclass(frozen=True)
class SideRoutes:
    active: bool = False
    period_ns: float = 20.0
    left: Aggressor = field(default_factory=Aggressor)
    right: Aggressor = field(default_factory=Aggressor)
    timing: str = "launched"

    def effective(self) -> SideRoutes:
        """The settings that can matter: inactive routes collapse to the default,
        and fields a mode ignores read 0.0, so they cannot split a probe key.
        Aligned timing likewise reads launched when no side switches."""
        if not self.active:
            return SideRoutes()
        timing = self.timing
        if timing == "aligned" and self.left.mode not in ("same", "opposite") \
                and self.right.mode not in ("same", "opposite"):
            timing = "launched"
        return replace(self, timing=timing,
                       left=_effective_aggressor(self.left),
                       right=_effective_aggressor(self.right))

    def to_json(self) -> dict:
        return {"active": self.active, "period_ns": self.period_ns,
                "timing": self.timing,
                "left": {"mode": self.left.mode, "phase_deg": self.left.phase_deg,
                         "stagger": self.left.stagger},
                "right": {"mode": self.right.mode, "phase_deg": self.right.phase_deg,
                          "stagger": self.right.stagger}}

    @classmethod
    def from_json(cls, doc: Mapping | None) -> SideRoutes:
        """Read a stored side-routes record; `None` (an old record) is inactive.

        Unknown keys, an unknown mode, or a non-number where a number belongs
        raise `ValueError`. Missing keys take the defaults.
        """
        if doc is None:
            return cls()
        if not isinstance(doc, Mapping):
            raise ValueError(f"sides record must be a mapping, got {doc!r}")  # noqa: TRY004
        unknown = set(doc) - {"active", "period_ns", "timing", "left", "right"}
        if unknown:
            raise ValueError(f"unknown sides keys: {', '.join(sorted(unknown))}")
        active = doc.get("active", False)
        if not isinstance(active, bool):
            raise ValueError(f"sides.active must be a boolean, got {active!r}")  # noqa: TRY004
        timing = doc.get("timing", "launched")
        if timing not in TIMINGS:
            raise ValueError(f"sides.timing: unknown timing {timing!r}")
        return cls(active=active,
                   period_ns=_number(doc.get("period_ns", 20.0), "period_ns"),
                   timing=timing,
                   left=_aggressor_from_json(doc.get("left"), "left"),
                   right=_aggressor_from_json(doc.get("right"), "right"))


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"sides.{where} must be a number, got {value!r}")  # noqa: TRY004
    return float(value)


def _aggressor_from_json(doc: Any, side: str) -> Aggressor:
    if doc is None:
        return Aggressor()
    if not isinstance(doc, Mapping):
        raise ValueError(f"sides.{side} must be a mapping, got {doc!r}")  # noqa: TRY004
    unknown = set(doc) - {"mode", "phase_deg", "stagger"}
    if unknown:
        raise ValueError(
            f"unknown sides.{side} keys: {', '.join(sorted(unknown))}")
    mode = doc.get("mode", "opposite")
    if mode not in MODES:
        raise ValueError(f"sides.{side}.mode: unknown mode {mode!r}")
    return Aggressor(
        mode=mode,
        phase_deg=_number(doc.get("phase_deg", 0.0), f"{side}.phase_deg"),
        stagger=_number(doc.get("stagger", 0.0), f"{side}.stagger"))


def _finite_in_range(value: float, low: float, high: float) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and low <= value <= high)


def _table_number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{where}: must be a number, not {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise PlanError(f"{where}: must be finite, not {value!r}")
    return number


def _parse_aggressor_table(raw: Any, where: str) -> Aggressor:
    if raw is None:
        return Aggressor()
    if not isinstance(raw, Mapping):
        raise PlanError(f"{where}: must be a table")
    for key in raw:
        if key not in ("mode", "phase_deg", "stagger"):
            raise PlanError(f"{where}.{key}: unknown key")
    mode = raw.get("mode", "opposite")
    if not isinstance(mode, str) or mode not in MODES:
        raise PlanError(f"{where}.mode: {mode!r} is not one of {', '.join(MODES)}")
    return Aggressor(
        mode=mode,
        phase_deg=_table_number(raw.get("phase_deg", 0.0), f"{where}.phase_deg"),
        stagger=_table_number(raw.get("stagger", 0.0), f"{where}.stagger"))


def parse_sides_table(raw: object, where: str = "sides") -> SideRoutes:
    """A `[sides]` file table as entered (a route applies the effective value).

    `None` (a file without the table) and every missing key take the
    `SideRoutes()` defaults. Type and mode errors are `PlanError`s naming
    the key, e.g. `sides.period_ns`.
    """
    if raw is None:
        return SideRoutes()
    if not isinstance(raw, Mapping):
        raise PlanError(f"{where}: must be a table")
    for key in raw:
        if key not in ("active", "period_ns", "timing", "left", "right"):
            raise PlanError(f"{where}.{key}: unknown key")
    active = raw.get("active", False)
    if not isinstance(active, bool):
        raise PlanError(f"{where}.active: must be true or false, not {active!r}")
    timing = raw.get("timing", "launched")
    if not isinstance(timing, str) or timing not in TIMINGS:
        raise PlanError(
            f"{where}.timing: {timing!r} is not one of {', '.join(TIMINGS)}")
    return SideRoutes(
        active=active,
        period_ns=_table_number(raw.get("period_ns", 20.0), f"{where}.period_ns"),
        timing=timing,
        left=_parse_aggressor_table(raw.get("left"), f"{where}.left"),
        right=_parse_aggressor_table(raw.get("right"), f"{where}.right"))


def _toml_text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _aggressor_table(aggressor: Aggressor) -> str:
    return ("{ mode = " + _toml_text(aggressor.mode)
            + f", phase_deg = {float(aggressor.phase_deg)!r}"
            + f", stagger = {float(aggressor.stagger)!r} }}")


def dump_sides_table(sides: SideRoutes) -> str:
    """The `[sides]` table as written in a Sweep or Optimize file, as entered."""
    return "\n".join([
        "[sides]",
        f"active = {'true' if sides.active else 'false'}",
        f"period_ns = {float(sides.period_ns)!r}",
        f"timing = {_toml_text(sides.timing)}",
        f"left = {_aggressor_table(sides.left)}",
        f"right = {_aggressor_table(sides.right)}",
    ]) + "\n"


def validate_sides(sides: SideRoutes) -> None:
    """Range-check the settings; inactive routes set nothing and pass unchecked."""
    if not sides.active:
        return
    if not _finite_in_range(sides.period_ns, 0.0, math.inf) or sides.period_ns <= 0:
        raise RouteError(
            f"sides.period_ns: must be positive and finite, got {sides.period_ns!r}")
    if sides.timing not in TIMINGS:
        raise RouteError(
            f"sides.timing: unknown timing {sides.timing!r}; "
            f"expected one of {', '.join(TIMINGS)}")
    for side, aggressor in (("left", sides.left), ("right", sides.right)):
        if aggressor.mode not in MODES:
            raise RouteError(
                f"sides.{side}.mode: unknown mode {aggressor.mode!r}; "
                f"expected one of {', '.join(MODES)}")
        if not _finite_in_range(aggressor.phase_deg, 0.0, 180.0):
            raise RouteError(
                f"sides.{side}.phase_deg: must be between 0 and 180 degrees, "
                f"got {aggressor.phase_deg!r}")
        if not _finite_in_range(aggressor.stagger, 0.0, 0.5):
            raise RouteError(
                f"sides.{side}.stagger: must be between 0 and 0.5, "
                f"got {aggressor.stagger!r}")
        if sides.timing == "aligned" and aggressor.mode in ("same", "opposite"):
            if aggressor.phase_deg != 0.0:
                raise RouteError(
                    f"sides.{side}.phase_deg: must be 0 when sides.timing is "
                    f"aligned, got {aggressor.phase_deg!r}")
            if aggressor.stagger != 0.0:
                raise RouteError(
                    f"sides.{side}.stagger: must be 0 when sides.timing is "
                    f"aligned, got {aggressor.stagger!r}")

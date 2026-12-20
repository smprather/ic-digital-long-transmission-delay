"""Symmetric neighbor (side-route) settings: what sits beside the victim wire."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from longhaul.errors import PlanError, RouteError

# Shielded buses are represented by RouteInputs.shielded, not by a neighbor
# mode: a shield sits on both sides with one switching setting for the
# unshielded case.
MODES = ("same", "opposite", "static0")
LEGACY_MODES = (*MODES, "shield")

MODE_LABELS = {"same": "Same polarity", "opposite": "Opposite polarity",
               "static0": "Static 0"}

TIMINGS = ("launched", "aligned")

TIMING_LABELS = {"launched": "Launched together",
                 "aligned": "Re-aligned at every stage"}


@dataclass(frozen=True)
class Aggressor:
    """One unshielded neighbor's switching waveform."""

    mode: str = "opposite"
    phase_deg: float = 0.0
    stagger: float = 0.0


def _effective_aggressor(aggressor: Aggressor) -> Aggressor:
    if aggressor.mode == "static0":
        return replace(aggressor, phase_deg=0.0)
    return aggressor


@dataclass(frozen=True)
class SideRoutes:
    """The one neighbor setting applied symmetrically to both sides.

    Entries may be stored as entered; a route applies `effective()`.
    """

    period_ns: float = 20.0
    timing: str = "launched"
    mode: str = "opposite"
    phase_deg: float = 0.0
    stagger: float = 0.0

    @property
    def aggressor(self) -> Aggressor:
        return Aggressor(self.mode, self.phase_deg, self.stagger)

    @property
    def left(self) -> Aggressor:
        """Compatibility view: both sides now carry the same aggressor."""
        return self.aggressor

    @property
    def right(self) -> Aggressor:
        return self.aggressor

    def effective(self) -> SideRoutes:
        """The settings that can matter: ignored fields read 0.0 so they
        cannot split a probe key. Aligned timing reads launched when the
        neighbor does not switch."""
        timing = self.timing
        if timing == "aligned" and self.mode not in ("same", "opposite"):
            timing = "launched"
        aggressor = _effective_aggressor(self.aggressor)
        return replace(self, timing=timing, mode=aggressor.mode,
                       phase_deg=aggressor.phase_deg, stagger=aggressor.stagger)

    def to_json(self) -> dict:
        return {"period_ns": self.period_ns,
                "timing": self.timing,
                "mode": self.mode,
                "phase_deg": self.phase_deg,
                "stagger": self.stagger}


@dataclass(frozen=True)
class ParsedSides:
    """A parsed `[sides]` table and what migration it needed."""

    sides: SideRoutes
    shielded: bool = False
    legacy: bool = False
    legacy_shield: bool = False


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


def _parse_aggressor_fields(raw: Mapping, where: str, *, allowed_modes: tuple[str, ...]):
    for key in raw:
        if key not in ("mode", "phase_deg", "stagger"):
            raise PlanError(f"{where}.{key}: unknown key")
    mode = raw.get("mode", "opposite")
    if not isinstance(mode, str) or mode not in allowed_modes:
        raise PlanError(f"{where}.mode: {mode!r} is not one of {', '.join(allowed_modes)}")
    return Aggressor(
        mode=mode,
        phase_deg=_table_number(raw.get("phase_deg", 0.0), f"{where}.phase_deg"),
        stagger=_table_number(raw.get("stagger", 0.0), f"{where}.stagger"))


def _legacy_aggressor(raw: Any, where: str) -> Aggressor:
    if raw is None:
        return Aggressor()
    if not isinstance(raw, Mapping):
        raise PlanError(f"{where}: must be a table")
    return _parse_aggressor_fields(raw, where, allowed_modes=LEGACY_MODES)


def _parse_legacy_sides(raw: Mapping, where: str) -> ParsedSides:
    left = _legacy_aggressor(raw.get("left"), f"{where}.left")
    right = _legacy_aggressor(raw.get("right"), f"{where}.right")
    timing = raw.get("timing", "launched")
    if not isinstance(timing, str) or timing not in TIMINGS:
        raise PlanError(
            f"{where}.timing: {timing!r} is not one of {', '.join(TIMINGS)}")
    period_ns = _table_number(raw.get("period_ns", 20.0), f"{where}.period_ns")
    if left.mode == "shield" or right.mode == "shield":
        if left.mode == "shield" and right.mode == "shield":
            return ParsedSides(
                SideRoutes(period_ns=period_ns, timing=timing),
                shielded=True, legacy=True, legacy_shield=True)
        raise PlanError(
            f"{where}: old one-sided shield is no longer supported "
            f"(left mode={left.mode!r}, right mode={right.mode!r}); neighbor "
            "settings are symmetric now: set shielded = true on the route for "
            "grounded shields on both sides, or give one mode, phase_deg and "
            "stagger directly under [sides] for an unshielded bus")
    left_eff, right_eff = _effective_aggressor(left), _effective_aggressor(right)
    if left_eff != right_eff:
        raise PlanError(
            f"{where}: old left and right neighbors differ "
            f"(left mode={left.mode!r} phase_deg={left.phase_deg:g} "
            f"stagger={left.stagger:g}; right mode={right.mode!r} "
            f"phase_deg={right.phase_deg:g} stagger={right.stagger:g}); "
            "neighbor settings are symmetric now: put one mode, phase_deg and "
            "stagger directly under [sides]")
    return ParsedSides(
        SideRoutes(period_ns=period_ns, timing=timing, mode=left_eff.mode,
                   phase_deg=left_eff.phase_deg, stagger=left_eff.stagger),
        legacy=True)


def legacy_sides_warning(parsed: ParsedSides, where: str = "sides", *,
                         remedy: str | None = None) -> str | None:
    """The one warning emitted when a user study file uses the old form."""
    if not parsed.legacy:
        return None
    if parsed.legacy_shield:
        text = (f"{where}: old left/right mode = \"shield\" on both sides "
                "loaded as shielded = true (neighbor settings are symmetric now)")
    else:
        text = (f"{where}: old left/right neighbor tables loaded as one symmetric "
                "setting; left and right are no longer configured separately")
    return f"{text}; {remedy}" if remedy else text


def parse_sides(raw: object, where: str = "sides") -> ParsedSides:
    """Parse a `[sides]` table, migrates the old left/right form.

    `None` (a file without the table) and every missing key take the
    `SideRoutes()` defaults. Type and mode errors are `PlanError`s naming
    the key, e.g. `sides.period_ns`.
    """
    if raw is None:
        return ParsedSides(SideRoutes())
    if not isinstance(raw, Mapping):
        raise PlanError(f"{where}: must be a table")
    if "active" in raw:
        raise PlanError(
            f"{where}.active was removed in 0.10.0: side routes are always "
            f"simulated; delete the key")
    legacy_keys = {"left", "right"}
    if legacy_keys & set(raw):
        if {"mode", "phase_deg", "stagger"} & set(raw):
            raise PlanError(
                f"{where}: old left/right tables cannot be mixed with mode, "
                "phase_deg or stagger; use one symmetric neighbor setting")
        unknown = set(raw) - legacy_keys - {"period_ns", "timing"}
        if unknown:
            key = min(unknown)
            raise PlanError(f"{where}.{key}: unknown key")
        return _parse_legacy_sides(raw, where)
    for key in raw:
        if key not in ("period_ns", "timing", "mode", "phase_deg", "stagger"):
            raise PlanError(f"{where}.{key}: unknown key")
    timing = raw.get("timing", "launched")
    if not isinstance(timing, str) or timing not in TIMINGS:
        raise PlanError(
            f"{where}.timing: {timing!r} is not one of {', '.join(TIMINGS)}")
    period_ns = _table_number(raw.get("period_ns", 20.0), f"{where}.period_ns")
    mode = raw.get("mode", "opposite")
    if not isinstance(mode, str) or mode not in MODES:
        if mode == "shield":
            raise PlanError(
                f"{where}.mode: 'shield' is no longer a neighbor mode; set "
                "shielded = true on the route and use one of "
                f"{', '.join(MODES)} under [sides]")
        raise PlanError(f"{where}.mode: {mode!r} is not one of {', '.join(MODES)}")
    phase_deg = _table_number(raw.get("phase_deg", 0.0), f"{where}.phase_deg")
    stagger = _table_number(raw.get("stagger", 0.0), f"{where}.stagger")
    return ParsedSides(
        SideRoutes(period_ns=period_ns, timing=timing, mode=mode,
                   phase_deg=phase_deg, stagger=stagger))


def parse_sides_table(raw: object, where: str = "sides") -> SideRoutes:
    """A `[sides]` file table's symmetric SideRoutes value."""
    return parse_sides(raw, where).sides


def _toml_text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def dump_sides_table(sides: SideRoutes) -> str:
    """The `[sides]` table as written in a Sweep or Optimize file, as entered."""
    return "\n".join([
        "[sides]",
        f"period_ns = {float(sides.period_ns)!r}",
        f"timing = {_toml_text(sides.timing)}",
        f"mode = {_toml_text(sides.mode)}",
        f"phase_deg = {float(sides.phase_deg)!r}",
        f"stagger = {float(sides.stagger)!r}",
    ]) + "\n"


def validate_sides(sides: SideRoutes) -> None:
    """Range-check the settings."""
    if not _finite_in_range(sides.period_ns, 0.0, math.inf) or sides.period_ns <= 0:
        raise RouteError(
            f"sides.period_ns: must be positive and finite, got {sides.period_ns!r}")
    if sides.timing not in TIMINGS:
        raise RouteError(
            f"sides.timing: unknown timing {sides.timing!r}; "
            f"expected one of {', '.join(TIMINGS)}")
    if sides.mode not in MODES:
        raise RouteError(
            f"sides.mode: unknown mode {sides.mode!r}; "
            f"expected one of {', '.join(MODES)}")
    if not _finite_in_range(sides.phase_deg, 0.0, 180.0):
        raise RouteError(
            f"sides.phase_deg: must be between 0 and 180 degrees, "
            f"got {sides.phase_deg!r}")
    if not _finite_in_range(sides.stagger, 0.0, 0.5):
        raise RouteError(
            f"sides.stagger: must be between 0 and 0.5, "
            f"got {sides.stagger!r}")
    if sides.timing == "aligned" and sides.mode in ("same", "opposite"):
        if sides.phase_deg != 0.0:
            raise RouteError(
                f"sides.phase_deg: must be 0 when sides.timing is "
                f"aligned, got {sides.phase_deg!r}")
        if sides.stagger != 0.0:
            raise RouteError(
                f"sides.stagger: must be 0 when sides.timing is "
                f"aligned, got {sides.stagger!r}")

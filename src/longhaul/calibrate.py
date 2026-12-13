"""Measure how many pi segments per span a route accuracy target needs.

One stage over the route's full length is simulated at pi counts
1, 2, 4, ... against a fine golden (a pi segment length of `golden_um`),
bisected down to the fewest count whose delay and transition errors both
meet the target. The route's own drive and its family's strongest drive
are both measured; the answer is the larger count.
"""

import copy
import math
from collections.abc import Callable
from dataclasses import dataclass, replace

from longhaul.catalog import Catalog
from longhaul.errors import RouteError
from longhaul.model import RouteInputs
from longhaul.ngspice import raise_if_cancelled
from longhaul.probe import simulate
from longhaul.sides import SideRoutes
from longhaul.tech import Tech


@dataclass(frozen=True)
class PiStep:
    """One measured pi count for one drive."""

    m: int
    delay_err_pct: float
    tran_err_pct: float
    passed: bool

    def to_json(self) -> dict:
        # An infeasible step records infinite errors; strict JSON has no
        # Infinity token, so those read as null.
        return {"m": self.m,
                "delay_err_pct": self.delay_err_pct
                if math.isfinite(self.delay_err_pct) else None,
                "tran_err_pct": self.tran_err_pct
                if math.isfinite(self.tran_err_pct) else None,
                "passed": self.passed}


@dataclass(frozen=True)
class DriveCalibration:
    """The golden values and every search step for one drive."""

    drive: int
    golden_delay_rise_s: float
    golden_delay_fall_s: float
    golden_tran_rise_s: tuple[float, ...]
    golden_tran_fall_s: tuple[float, ...]
    steps: tuple[PiStep, ...]
    answer: int

    def to_json(self) -> dict:
        return {"drive": self.drive,
                "golden_delay_rise_s": self.golden_delay_rise_s,
                "golden_delay_fall_s": self.golden_delay_fall_s,
                "golden_tran_rise_s": list(self.golden_tran_rise_s),
                "golden_tran_fall_s": list(self.golden_tran_fall_s),
                "steps": [s.to_json() for s in self.steps],
                "answer": self.answer}


@dataclass(frozen=True)
class PiCalibration:
    """The fewest pi segments per span meeting the target, per drive."""

    target_pct: float
    golden_um: float
    golden_count: int
    drives: tuple[DriveCalibration, ...]
    answer: int

    def config_line(self) -> str:
        return f"pi_per_span = {self.answer}"

    def to_json(self) -> dict:
        return {"target_pct": self.target_pct, "golden_um": self.golden_um,
                "golden_count": self.golden_count,
                "drives": [d.to_json() for d in self.drives],
                "answer": self.answer, "config_line": self.config_line()}


def smallest_cell_width_um(catalog: Catalog) -> float:
    """The narrowest cell in the catalog: the golden-pi-length default."""
    if not catalog.cells:
        raise ValueError("calibrate: the catalog has no cells")
    return min(cell.width_um for cell in catalog.cells.values())


def _with_pi(tech: Tech, m: int) -> Tech:
    variant = copy.copy(tech)
    object.__setattr__(variant, "cfg", replace(tech.cfg, pi_per_span=m))
    return variant


def _errors(probe, golden) -> tuple[float, float]:
    delay_err = max(
        abs(probe.delay_rise_s / golden.delay_rise_s - 1.0),
        abs(probe.delay_fall_s / golden.delay_fall_s - 1.0)) * 100.0
    tran_ratios = [abs(t / g - 1.0)
                   for t, g in zip(probe.tran_rise_s, golden.tran_rise_s)]
    tran_ratios += [abs(t / g - 1.0)
                    for t, g in zip(probe.tran_fall_s, golden.tran_fall_s)]
    tran_err = max(tran_ratios, default=math.inf) * 100.0
    return delay_err, tran_err


def calibrate_pi(tech: Tech, route: RouteInputs, max_tran_ns: float, *,
                 target_pct: float, golden_um: float, cancel=None,
                 progress: Callable[[PiStep, int], None] | None = None,
                 simulate_fn=simulate) -> PiCalibration:
    """The fewest pi segments per span keeping delay and transition errors
    within `target_pct` percent of the golden, at the route's drive and at
    its family's strongest.

    Every simulation is one stage over the route's full length through
    `simulate_fn`, with `pi_per_span` set on a copy of the tech. For an
    active route the cycle period is first raised to at least ten times
    the lumped golden's slower delay, for these runs only, so the one
    long stage settles inside its windows. `progress`, when given, is
    called with each step and its drive as steps are measured.
    """
    if not (math.isfinite(target_pct) and target_pct > 0):
        raise ValueError(
            f"calibrate: target_pct must be finite and above 0, got {target_pct!r}")
    if not (math.isfinite(golden_um) and golden_um > 0):
        raise ValueError(
            f"calibrate: golden_um must be finite and above 0, got {golden_um!r}")
    golden_count = max(1, math.ceil(route.length_um / golden_um - 1e-9))

    def probe(one_route: RouteInputs, m: int):
        raise_if_cancelled(cancel)
        return simulate_fn(_with_pi(tech, m), one_route, 1,
                           cancel=cancel, max_tran_ns=max_tran_ns)

    if route.sides.active:
        lumped = replace(route, sides=SideRoutes())
        lumped_golden = probe(lumped, golden_count)
        if lumped_golden.infeasible is not None:
            raise RouteError(
                f"calibrate: the golden run is infeasible ({lumped_golden.infeasible})")
        slower_ns = max(lumped_golden.delay_rise_s, lumped_golden.delay_fall_s) * 1e9
        if 10 * slower_ns > route.sides.period_ns:
            route = replace(route, sides=replace(route.sides,
                                                 period_ns=10 * slower_ns))

    strongest = max(tech.catalog.drives(route.vth, route.family))
    drives = (route.drive,) if route.drive == strongest else (route.drive, strongest)
    calibrated = tuple(
        _calibrate_drive(drive, route, golden_count, target_pct, probe, progress, cancel)
        for drive in drives)
    return PiCalibration(
        target_pct=target_pct, golden_um=golden_um, golden_count=golden_count,
        drives=calibrated, answer=max(d.answer for d in calibrated))


def _calibrate_drive(drive: int, route: RouteInputs, golden_count: int,
                     target_pct: float, probe,
                     progress: Callable[[PiStep, int], None] | None,
                     cancel) -> DriveCalibration:
    driven = replace(route, drive=drive)
    golden = probe(driven, golden_count)
    if golden.infeasible is not None:
        raise RouteError(
            f"calibrate: the golden run at drive {drive} is infeasible "
            f"({golden.infeasible})")
    steps: list[PiStep] = []
    by_m: dict[int, PiStep] = {}

    def step(m: int) -> PiStep:
        if m in by_m:
            return by_m[m]
        raise_if_cancelled(cancel)
        if m >= golden_count:
            measured = PiStep(m, 0.0, 0.0, True)
        else:
            result = probe(driven, m)
            if result.infeasible is not None:
                measured = PiStep(m, math.inf, math.inf, False)
            else:
                delay_err, tran_err = _errors(result, golden)
                measured = PiStep(m, delay_err, tran_err,
                                  delay_err <= target_pct and tran_err <= target_pct)
        by_m[m] = measured
        steps.append(measured)
        if progress is not None:
            progress(measured, drive)
        return measured

    lo: int | None = None
    hi = golden_count
    m = 1
    while True:
        if step(m).passed:
            hi = m
            break
        lo = m
        m = min(m * 2, golden_count)
    while lo is not None and hi - lo > 1:
        mid = (lo + hi) // 2
        if step(mid).passed:
            hi = mid
        else:
            lo = mid
    return DriveCalibration(
        drive=drive, golden_delay_rise_s=golden.delay_rise_s,
        golden_delay_fall_s=golden.delay_fall_s,
        golden_tran_rise_s=tuple(golden.tran_rise_s),
        golden_tran_fall_s=tuple(golden.tran_fall_s),
        steps=tuple(steps), answer=hi)

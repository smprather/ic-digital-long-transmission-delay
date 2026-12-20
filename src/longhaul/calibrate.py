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
from longhaul.model import RouteInputs, validate_route
from longhaul.ngspice import raise_if_cancelled
from longhaul.probe import simulate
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
    length_um: float

    @property
    def mesh_um(self) -> float:
        """The explicit path.mesh max piece length reproducing `answer` at length_um."""
        return self.length_um / self.answer

    def config_line(self) -> str:
        return f"mesh = {self.mesh_um:.12g}"

    def to_json(self) -> dict:
        return {"target_pct": self.target_pct, "golden_um": self.golden_um,
                "golden_count": self.golden_count,
                "drives": [d.to_json() for d in self.drives],
                "answer": self.answer, "length_um": self.length_um,
                "config_line": self.config_line()}


def smallest_cell_width_um(catalog: Catalog) -> float:
    """The narrowest cell in the catalog: the golden-pi-length default."""
    if not catalog.cells:
        raise ValueError("calibrate: the catalog has no cells")
    return min(cell.width_um for cell in catalog.cells.values())


def _with_pieces(tech: Tech, m: int) -> Tech:
    variant = copy.copy(tech)
    object.__setattr__(variant, "cfg", replace(tech.cfg, mesh_pieces=m,
                                               accurate_mesh=False))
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
                 on_status: Callable[[str], None] | None = None,
                 simulate_fn=simulate) -> PiCalibration:
    """The fewest pi segments per span keeping delay and transition errors
    within `target_pct` percent of the golden, at the route's drive and at
    its family's strongest.

    Every simulation is one stage over the route's full length through
    `simulate_fn`, with an exact `mesh_pieces` override on a copy of the tech. The golden
    first runs at the route's period; while it is infeasible the period
    doubles (at most six doublings), and once it is feasible a period under
    ten times the golden's slower delay is raised to ten times that delay,
    for these runs only, so the one long stage settles inside its windows.
    `progress`, when given, is called with each step and its drive as steps
    are measured.
    """
    # Validate before any deck is built: an out-of-range route (a
    # vdd_boost_pct of -100% or worse, say) must refuse here rather than
    # generate 0 V / negative-supply decks for the simulator to chew on.
    validate_route(tech.cfg, tech.catalog, tech.stack, route,
                   wire_rc_backend=getattr(tech, "wire_rc_backend", None))
    if not (math.isfinite(max_tran_ns) and max_tran_ns > 0):
        raise ValueError(
            f"calibrate: max_tran_ns must be finite and above 0, got {max_tran_ns!r}")
    from longhaul.active_deck import check_period

    # As solve() does: a period whose half-cycle cannot hold the input ramp is
    # refused before any of the per-candidate simulations is built.
    check_period(tech, route, max_tran_ns)
    if not (math.isfinite(target_pct) and target_pct > 0):
        raise ValueError(
            f"calibrate: target_pct must be finite and above 0, got {target_pct!r}")
    if not (math.isfinite(golden_um) and golden_um > 0):
        raise ValueError(
            f"calibrate: golden_um must be finite and above 0, got {golden_um!r}")
    golden_count = max(1, math.ceil(route.length_um / golden_um - 1e-9))

    def emit_status(msg: str) -> None:
        if on_status is not None:
            on_status(msg)

    def probe(one_route: RouteInputs, m: int):
        raise_if_cancelled(cancel)
        return simulate_fn(_with_pieces(tech, m), one_route, 1,
                           cancel=cancel, max_tran_ns=max_tran_ns)

    period_ns = route.sides.period_ns
    golden = None
    for _attempt in range(7):
        raise_if_cancelled(cancel)
        emit_status(
            f"Running fine golden reference (drive {route.drive}, "
            f"{golden_count:,} π segments/route, T={period_ns:g} ns)…")
        golden_route = replace(route, sides=replace(route.sides,
                                                    period_ns=period_ns))
        golden = probe(golden_route, golden_count)
        if golden.infeasible is None:
            break
        period_ns *= 2
    else:
        raise RouteError(
            f"calibrate: the golden run is infeasible ({golden.infeasible})")
    golden_period_ns = period_ns
    slower_ns = max(golden.delay_rise_s, golden.delay_fall_s) * 1e9
    period_ns = max(period_ns, 10 * slower_ns)
    if period_ns != route.sides.period_ns:
        route = replace(route, sides=replace(route.sides, period_ns=period_ns))
    # The sizing golden is the route drive's golden when the period never
    # moved; a moved period reruns it at the new period in _calibrate_drive.
    sized_golden = golden if period_ns == golden_period_ns else None

    strongest = max(tech.catalog.drives(route.vth, route.family))
    drives = (route.drive,) if route.drive == strongest else (route.drive, strongest)
    calibrated = tuple(
        _calibrate_drive(drive, route, golden_count, target_pct, probe, progress,
                         emit_status, cancel,
                         golden=sized_golden if drive == route.drive else None)
        for drive in drives)
    return PiCalibration(
        target_pct=target_pct, golden_um=golden_um, golden_count=golden_count,
        drives=calibrated, answer=max(d.answer for d in calibrated),
        length_um=route.length_um)


def _calibrate_drive(drive: int, route: RouteInputs, golden_count: int,
                     target_pct: float, probe,
                     progress: Callable[[PiStep, int], None] | None,
                     emit_status: Callable[[str], None],
                     cancel, *, golden=None) -> DriveCalibration:
    driven = replace(route, drive=drive)
    if golden is None:
        raise_if_cancelled(cancel)
        emit_status(
            f"Running fine golden reference (drive {drive}, "
            f"{golden_count:,} π segments/route, T={route.sides.period_ns:g} ns)…")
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
            emit_status(f"Testing drive {drive}, π = {m} segments/span…")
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

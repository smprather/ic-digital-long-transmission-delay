"""One probe: both input edges simulated in parallel, cached by key."""

import dataclasses
import fcntl
import json
import math
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from longhaul.cache import (
    _digest,
    append_jsonl,
    changed_inputs,
    probe_key_parts,
    publish_atomic,
    run_settings,
)
from longhaul.deck import QUIET_S, Deck, ir_cells, measured_arrivals
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import EdgeFailure, LocalExecutor, ProbeExecutor, ProbeJob
from longhaul.logging_setup import logger
from longhaul.model import EndSpec, RouteInputs, end_spec
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.tech import Tech

# The GUI and any later consumer read at most this many waveform samples.
MAX_WAVE_POINTS = 2000
# How often a waiter on a shared probe looks at its own cancel token.
WAIT_POLL_S = 0.02


class BudgetExhausted(SimulationFailed):
    """The run has no launch left for a new probe; it says nothing about the route."""


class _Flight:
    """One admitted probe. Whoever admitted it runs the decks and settles the outcome;
    every other in-process request for the same key waits for it."""

    __slots__ = ("done", "error", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: "ProbeResult | None" = None
        self.error: BaseException | None = None


class ProbeLedger:
    """The probes one logical run may start, charged when they are admitted.

    A probe is admitted before its edge decks start: an uncached, unique key reserves
    one launch against the cap, atomically, so concurrent candidates cannot overshoot
    it. A launch that fails is still a launch. Concurrent in-process requests for the
    same key share one launch and one outcome; publication between processes stays
    atomic through the cache.

    A scope shares the run's cap and its in-flight keys but counts on its own, so one
    solve can report what it spent without the run losing the total.
    """

    def __init__(self, cap: int | None = None, *, charge: bool = True,
                 _parent: "ProbeLedger | None" = None) -> None:
        self._parent = _parent
        self._root = _parent._root if _parent is not None else self
        self._lock = self._root._lock if _parent is not None else threading.Lock()
        self.cap = cap
        self.charge = charge
        self.launched = self.hits = self.shared = self.failed = self.runs = 0
        self._charged = 0
        self._flights: dict[str, _Flight] = {}

    def scope(self, charge: bool | None = None) -> "ProbeLedger":
        """A child that shares this run's cap and in-flight probes."""
        return ProbeLedger(charge=self.charge if charge is None else charge, _parent=self)

    @property
    def exhausted(self) -> bool:
        """Whether the cap has no launch left for a new, charged probe."""
        root = self._root
        return root.cap is not None and root._charged >= root.cap

    def _bump(self, name: str, amount: int = 1) -> None:
        node: "ProbeLedger | None" = self
        while node is not None:
            setattr(node, name, getattr(node, name) + amount)
            node = node._parent

    def hit(self) -> None:
        """Record a probe the cache answered; it costs no launch."""
        with self._lock:
            self._bump("hits")

    def admit(self, key: str) -> tuple[_Flight, bool]:
        """Reserve `key`. Returns the flight and whether this caller owns the launch.

        Raises BudgetExhausted when the cap has no launch left for a key nobody has
        admitted yet; a key already admitted is always joinable.
        """
        root = self._root
        with root._lock:
            flight = root._flights.get(key)
            if flight is not None:
                self._bump("shared")
                return flight, False
            if self.charge and root.cap is not None and root._charged >= root.cap:
                raise BudgetExhausted(
                    f"the probe budget of {root.cap} new probe(s) is spent")
            flight = _Flight()
            root._flights[key] = flight
            if self.charge:
                root._charged += 1
            self._bump("launched")
            return flight, True

    def settle(self, flight: _Flight, result: "ProbeResult | None" = None,
               error: BaseException | None = None) -> None:
        """Publish the outcome of an admitted probe to everyone waiting for it."""
        with self._lock:
            flight.result, flight.error = result, error
            if error is not None:
                self._bump("failed")
            elif result is not None:
                self._bump("runs", result.ngspice_runs)
        flight.done.set()

    def join(self, flight: _Flight, cancel: CancelToken | None = None) -> "ProbeResult":
        """Wait for another request's probe and take its outcome, or give up on a cancel.

        The wait slices on the cancel token when there is one, so a cancel
        wakes the waiter at once instead of at the next poll; completion
        still surfaces within one slice.
        """
        if cancel is not None and cancel.cancelled:
            raise Cancelled("cancelled")
        while not flight.done.is_set():
            if cancel is not None:
                if cancel.wait(WAIT_POLL_S):
                    raise Cancelled("cancelled")
            else:
                flight.done.wait(WAIT_POLL_S)
        if flight.error is not None:
            raise flight.error
        return flight.result


@dataclass(frozen=True)
class ProbeResult:
    """Raw measurements of one probe. Transition times are in Liberty table units."""

    key: str
    n_stages: int
    stage_length_um: float
    delay_rise_s: float  # rising-input deck
    delay_fall_s: float  # falling-input deck
    tran_rise_s: tuple[float, ...]  # stage-end transitions (+ the restorer's), rising-input deck
    tran_fall_s: tuple[float, ...]
    run_dir: Path
    seconds: float
    ngspice_runs: int
    cached: bool
    end_kind: str = "end_load"  # "open", "end_load" or "restorer"
    end_cell: str | None = None
    end_fanout: int = 1
    energy_rise_j: float | None = None
    energy_fall_j: float | None = None
    i_init_rise_a: float | None = None  # mean route-rail current before the edge
    i_init_fall_a: float | None = None
    t_settle_rise_s: float | None = None  # end-of-line node at 99% of its swing
    t_settle_fall_s: float | None = None
    tran_step_ps: float | None = None  # the step the decks actually ran with
    # Per-stage delays d_1..d_M, in seconds and not derated; they sum to the delay.
    stage_delay_rise_s: tuple[float, ...] = ()
    stage_delay_fall_s: tuple[float, ...] = ()
    # Per-stage 1σ LVF spread, one per stage of that input-edge deck.
    stage_sigma_rise_early_s: tuple[float, ...] = ()
    stage_sigma_rise_late_s: tuple[float, ...] = ()
    stage_sigma_fall_early_s: tuple[float, ...] = ()
    stage_sigma_fall_late_s: tuple[float, ...] = ()
    mode: str = "lumped"  # "lumped" (two edge decks) or "active" (one cycle deck)
    # Per-stage self-drop in volts, one entry per route cell (the restorer is
    # last when present), split by the output edge of the measured window.
    # None is a missing window; a value may be slightly negative (noise).
    stage_ir_out_rise_v: tuple[float | None, ...] = ()
    stage_ir_out_fall_v: tuple[float | None, ...] = ()
    # Why this probe is infeasible at its period, or None when it measured.
    # An infeasible result stores delays 0.0, empty tuples and no energies.
    infeasible: str | None = None

    def worst_tran_s(self) -> float:
        if self.infeasible is not None:
            return math.inf
        return max(*self.tran_rise_s, *self.tran_fall_s)

    def to_json(self) -> dict:
        d = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)
             if f.name not in ("run_dir", "cached")}
        d["tran_rise_s"] = list(self.tran_rise_s)
        d["tran_fall_s"] = list(self.tran_fall_s)
        d["stage_delay_rise_s"] = list(self.stage_delay_rise_s)
        d["stage_delay_fall_s"] = list(self.stage_delay_fall_s)
        d["stage_sigma_rise_early_s"] = list(self.stage_sigma_rise_early_s)
        d["stage_sigma_rise_late_s"] = list(self.stage_sigma_rise_late_s)
        d["stage_sigma_fall_early_s"] = list(self.stage_sigma_fall_early_s)
        d["stage_sigma_fall_late_s"] = list(self.stage_sigma_fall_late_s)
        d["stage_ir_out_rise_v"] = list(self.stage_ir_out_rise_v)
        d["stage_ir_out_fall_v"] = list(self.stage_ir_out_fall_v)
        return d

    @classmethod
    def from_json(cls, d: dict, run_dir: Path, cached: bool = True, *,
                  expected_key: str | None = None,
                  expected_stages: int | None = None,
                  expected_end=None) -> "ProbeResult":
        """Every field is required: a record from an older version raises KeyError,
        which the cache treats as a miss.

        `expected_key`, `expected_stages` and `expected_end` are the request the
        record is supposed to describe; a mismatch is a ValueError, so a corrupt
        or swapped record is a cache miss and is never served."""
        result = cls(
            key=d["key"], n_stages=d["n_stages"], stage_length_um=d["stage_length_um"],
            delay_rise_s=d["delay_rise_s"], delay_fall_s=d["delay_fall_s"],
            tran_rise_s=tuple(d["tran_rise_s"]), tran_fall_s=tuple(d["tran_fall_s"]),
            run_dir=run_dir, seconds=d["seconds"], ngspice_runs=d["ngspice_runs"],
            cached=cached,
            end_kind=d["end_kind"], end_cell=d["end_cell"], end_fanout=d["end_fanout"],
            energy_rise_j=d["energy_rise_j"], energy_fall_j=d["energy_fall_j"],
            i_init_rise_a=d["i_init_rise_a"], i_init_fall_a=d["i_init_fall_a"],
            t_settle_rise_s=d["t_settle_rise_s"], t_settle_fall_s=d["t_settle_fall_s"],
            tran_step_ps=d["tran_step_ps"],
            stage_delay_rise_s=tuple(d["stage_delay_rise_s"]),
            stage_delay_fall_s=tuple(d["stage_delay_fall_s"]),
            stage_sigma_rise_early_s=tuple(d["stage_sigma_rise_early_s"]),
            stage_sigma_rise_late_s=tuple(d["stage_sigma_rise_late_s"]),
            stage_sigma_fall_early_s=tuple(d["stage_sigma_fall_early_s"]),
            stage_sigma_fall_late_s=tuple(d["stage_sigma_fall_late_s"]),
            stage_ir_out_rise_v=tuple(d["stage_ir_out_rise_v"]),
            stage_ir_out_fall_v=tuple(d["stage_ir_out_fall_v"]),
            mode=d["mode"], infeasible=d["infeasible"])
        result._validate(expected_key, expected_stages, expected_end)
        return result

    def _validate(self, expected_key: str | None, expected_stages: int | None,
                  expected_end) -> None:
        """The live writer's schema, plus the request this record must answer."""

        def real(value, name: str, *, positive: bool = False):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} is not a number")
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError(f"{name} is not finite")
            if positive and value <= 0:
                raise ValueError(f"{name} must be positive")

        def optional(value, name: str):
            if value is not None:
                real(value, name)

        if not isinstance(self.key, str) or not self.key:
            raise ValueError("probe key must be text")
        if (isinstance(self.n_stages, bool) or not isinstance(self.n_stages, int)
                or self.n_stages < 1):
            raise ValueError("n_stages must be an integer of at least 1")
        real(self.stage_length_um, "stage_length_um", positive=True)
        real(self.delay_rise_s, "delay_rise_s")
        real(self.delay_fall_s, "delay_fall_s")
        real(self.seconds, "seconds")
        if (isinstance(self.ngspice_runs, bool)
                or not isinstance(self.ngspice_runs, int) or self.ngspice_runs < 0):
            raise ValueError("ngspice_runs must be a non-negative integer")
        if self.end_kind not in ("open", "end_load", "restorer"):
            raise ValueError(f"unknown end_kind {self.end_kind!r}")
        if self.end_cell is not None and not isinstance(self.end_cell, str):
            raise ValueError("end_cell must be text or null")
        if (isinstance(self.end_fanout, bool) or not isinstance(self.end_fanout, int)
                or self.end_fanout < 1):
            raise ValueError("end_fanout must be an integer of at least 1")
        for name in ("energy_rise_j", "energy_fall_j", "i_init_rise_a", "i_init_fall_a",
                     "t_settle_rise_s", "t_settle_fall_s", "tran_step_ps"):
            optional(getattr(self, name), name)
        if self.mode not in ("lumped", "active"):
            raise ValueError(f"unknown mode {self.mode!r}")
        if self.infeasible is not None:
            # The exact infeasible shape: nothing measured, leakage kept.
            if not isinstance(self.infeasible, str) or not self.infeasible:
                raise ValueError("infeasible must name the reason as text")
            if self.delay_rise_s != 0.0 or self.delay_fall_s != 0.0:
                raise ValueError("an infeasible result stores delays of 0.0")
            for name in ("tran_rise_s", "tran_fall_s", "stage_delay_rise_s",
                         "stage_delay_fall_s", "stage_sigma_rise_early_s",
                         "stage_sigma_rise_late_s", "stage_sigma_fall_early_s",
                         "stage_sigma_fall_late_s", "stage_ir_out_rise_v",
                         "stage_ir_out_fall_v"):
                if getattr(self, name):
                    raise ValueError(f"an infeasible result stores no {name}")
            if (self.energy_rise_j is not None or self.energy_fall_j is not None
                    or self.t_settle_rise_s is not None
                    or self.t_settle_fall_s is not None):
                raise ValueError("an infeasible result stores no energies or settle times")
            if self.i_init_rise_a is None or self.i_init_fall_a is None:
                raise ValueError("an infeasible result keeps its measured leakage current")
        if self.infeasible is None and (not self.tran_rise_s or not self.tran_fall_s):
            raise ValueError("transitions must not be empty")
        for name in ("tran_rise_s", "tran_fall_s"):
            for value in getattr(self, name):
                real(value, name, positive=True)
        for name in ("stage_delay_rise_s", "stage_delay_fall_s"):
            for value in getattr(self, name):
                real(value, name)
        if expected_key is not None and self.key != expected_key:
            raise ValueError(f"record key {self.key!r} does not answer {expected_key!r}")
        if expected_stages is not None:
            if self.n_stages != expected_stages:
                raise ValueError(
                    f"record has {self.n_stages} stages, expected {expected_stages}")
            if self.infeasible is None:
                extra = 1 if self.end_kind == "restorer" else 0
                for name in ("tran_rise_s", "tran_fall_s",
                             "stage_delay_rise_s", "stage_delay_fall_s",
                             "stage_sigma_rise_early_s", "stage_sigma_rise_late_s",
                             "stage_sigma_fall_early_s", "stage_sigma_fall_late_s",
                             "stage_ir_out_rise_v", "stage_ir_out_fall_v"):
                    if len(getattr(self, name)) != expected_stages + extra:
                        raise ValueError(f"{name} does not match {expected_stages} stages")
        for name in ("stage_sigma_rise_early_s", "stage_sigma_rise_late_s",
                     "stage_sigma_fall_early_s", "stage_sigma_fall_late_s"):
            for value in getattr(self, name):
                real(value, name)
                if value < 0:
                    raise ValueError(f"{name} must not be negative")
        for name in ("stage_ir_out_rise_v", "stage_ir_out_fall_v"):
            for value in getattr(self, name):
                if value is not None:
                    real(value, name)
        if expected_end is not None:
            cell = None if expected_end.cell is None else expected_end.cell.name
            if (self.end_kind, self.end_cell, self.end_fanout) != (
                    expected_end.kind, cell, expected_end.fanout):
                raise ValueError("record end topology does not match the request")


def _refuse_stale_inputs(tech: Tech) -> None:
    """Refuse to serve or publish under an identity the inputs no longer have.

    A Tech that declares a technology revision is checked against the files as
    they are now, transitive includes included; a stand-in without one has
    nothing to check.
    """
    if getattr(tech, "revision", None) is None:
        return
    stale = changed_inputs(tech)
    if stale:
        raise ConfigError(
            "the technology inputs changed since this run's revision was taken: "
            + ", ".join(stale) + "; start a new run with Tech.begin_run()")


def stage_delays(deck, out) -> tuple[float, ...]:
    """The deck's per-stage delays d_1..d_M in order. Not derated: only
    transitions are divided by the Liberty slew derate."""
    return tuple(out.values[name] for name in deck.names if name.startswith("d_"))


def ir_drops(deck, values: Mapping[str, float], vdd: float,
             arrivals: Mapping[int, str] | list[str] | tuple[str, ...],
             suffix: str = "") -> dict[int, tuple[str, float | None]]:
    """Each stage's output direction and self-drop in volts.

    `arrivals` is the output arrival edge per stage, in route order. A deck
    with no IR measurements (zero `supply.pin_ohms`) stores exactly 0.0: there
    is no supply resistor, so no self-drop. A stage whose window is missing, or
    whose stop is not after its start, has None.
    """
    directions = (list(arrivals.values()) if isinstance(arrivals, Mapping)
                  else list(arrivals))
    # The farm worker rebuilds a Deck with its names but not its measure specs.
    has_ir = (any(name.startswith("irs_") for name in deck.names)
              or any(m.name.startswith("irs_") for m in deck.measures))
    drops: dict[int, tuple[str, float | None]] = {}
    for k, direction in enumerate(directions, start=1):
        if not has_ir:
            drops[k] = (direction, 0.0)
            continue
        try:
            start = values[f"irs_{k}{suffix}"]
            stop = values[f"ire_{k}{suffix}"]
            vp = values[f"irp_{k}{suffix}"]
            vg = values[f"irg_{k}{suffix}"]
        except KeyError:
            drops[k] = (direction, None)
            continue
        drops[k] = (direction, vdd - (vp - vg) if stop > start else None)
    return drops


def unscaled_cap_per_um(wire, route: RouteInputs) -> float:
    """The wire capacitance before `cap_multiplier`.

    The multiplier approximately models signal-net aggression from surrounding
    interconnects; it scales what the route simulates, but it is not part of the
    load a cell's Liberty tables are looked up with.
    """
    multiplier = route.cap_multiplier
    return wire.c_f_per_um / multiplier if multiplier else wire.c_f_per_um


def stage_sources(tech, route: RouteInputs, n_stages: int, wire,
                  end: EndSpec) -> tuple[tuple, ...]:
    """(cell, load in farads) of every stage: the N route stages, then the restorer."""
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    seg_f = unscaled_cap_per_um(wire, route) * route.length_um / n_stages
    sources = []
    for k in range(1, n_stages + 1):
        if k < n_stages:
            extra = cell.input_cap_f  # the next repeater's input
        elif end.kind == "open":
            extra = 0.0
        else:
            extra = end.cell.input_cap_f  # the end-load or restorer input
        sources.append((cell, seg_f + extra))
    if end.kind == "restorer":
        # The restorer's own stage drives its fanout load copies.
        sources.append((end.cell, end.cell.input_cap_f * end.fanout))
    return tuple(sources)


def stage_sigmas(tech, route: RouteInputs, n_stages: int, wire, end: EndSpec,
                 deck, out, input_slew_s: float) -> tuple[tuple[float, ...],
                                                          tuple[float, ...]]:
    """(early, late) 1σ of every stage, looked up at that stage's own operating point.

    Stage k's input slew is stage k-1's measured transition (the limit for the
    first stage), its load is the stage's wire segment plus what it drives, and
    its output edge is the edge it actually produces, so an inverter alternates.
    """
    arrivals = measured_arrivals(tech.catalog.get(route.vth, route.family, route.drive),
                                 n_stages, deck.edge, end.cell if end.kind == "restorer"
                                 else None)
    early: list[float] = []
    late: list[float] = []
    slew = input_slew_s
    for k, (cell, load_f) in enumerate(stage_sources(tech, route, n_stages, wire, end),
                                      start=1):
        variation = getattr(cell, "variation", None)
        if variation is None:
            early.append(0.0)
            late.append(0.0)
        else:
            e, l = variation.sigma(arrivals[k - 1], slew, load_f)
            early.append(e)
            late.append(l)
        # The measured transition is in simulator units; the table axes are the
        # library's, so the derate comes back off.
        slew = out.values[f"tr_{k}"] / deck.derate
    return tuple(early), tuple(late)


def input_slew_s(cell, th, edge: str, max_tran_ns: float | None) -> float:
    """The first stage's input transition in the library's table units.

    `max_tran_ns` already is that unit (solve compares it with the measured
    transition divided by the derate); without a limit, the cell's minimum
    table slew converted to seconds is the same unit.
    """
    if max_tran_ns is not None:
        return max_tran_ns * 1e-9
    slew = cell.min_slew_rise_in if edge == "rise" else cell.min_slew_fall_in
    return slew * th.time_unit_s


def _read_cached(final: Path, *, key: str | None = None,
                 n_stages: int | None = None, end=None) -> ProbeResult | None:
    """The published probe in `final`, or None when it is missing, unreadable,
    or does not describe the request the key names."""
    try:
        record = json.loads((final / "result.json").read_text())
        return ProbeResult.from_json(record, final, cached=True, expected_key=key,
                                     expected_stages=n_stages, expected_end=end)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_synced(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _move_to_failed(src: Path, probes: Path, name: str) -> Path:
    dest = probes / "failed" / f"{name}-{uuid.uuid4().hex}"
    dest.parent.mkdir(exist_ok=True)
    os.rename(src, dest)
    return dest


def _failed(edge: str, message: str, staging: Path, probes: Path,
            key: str) -> SimulationFailed:
    """Move a bad staging directory aside and build the error that names the edge."""
    failed = _move_to_failed(staging, probes, key)
    return SimulationFailed(f"{edge}-input deck: {message}", sorted(failed.glob("*.log")))


def _wave_head_and_rows(
        path: Path) -> tuple[list[str], list[tuple[float, *tuple[str, ...]]]] | None:
    """One pass over a `wrdata` file: its header lines and its numeric samples.

    Each row is the time as a float followed by the remaining column texts,
    however many waveform signals the deck wrote. A line is a sample when
    its first token is a number (and it has a second token); it is header
    when it is not all-numeric, `wr_vecnames` headers included. Returns
    None when the file is missing or unreadable.
    """
    try:
        text = path.read_text()
    except OSError:
        return None
    head: list[str] = []
    rows: list[tuple[float, *tuple[str, ...]]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) < 2:
            try:
                float(parts[0])
            except ValueError:
                head.append(line)
            continue
        try:
            first = float(parts[0])
        except ValueError:
            head.append(line)
            continue
        rows.append((first, *parts[1:]))
        try:
            [float(x) for x in parts[1:]]
        except ValueError:
            head.append(line)
    return head, rows


def _wave_rows(path: Path) -> list[tuple[float, *tuple[str, ...]]] | None:
    """The numeric samples of a `wrdata` file, or None when it is missing/unusable."""
    parsed = _wave_head_and_rows(path)
    if parsed is None:
        return None
    _head, rows = parsed
    return rows or None


def _decimate_waveforms(staging: Path) -> None:
    """Replace each full waveform with at most MAX_WAVE_POINTS samples.

    The deck writes undecimated data so the measurements are untouched; the
    published directory carries only the decimated copy, keeping the first and
    last sample. A missing or unusable file leaves the decimated one absent.
    """
    for full in sorted(staging.glob("*_wave_full.dat")):
        edge = full.name.removesuffix("_wave_full.dat")
        parsed = _wave_head_and_rows(full)
        if parsed is None:
            full.unlink(missing_ok=True)
            continue
        head, rows = parsed
        if not rows:
            full.unlink(missing_ok=True)
            continue
        if len(rows) > MAX_WAVE_POINTS:
            step = (len(rows) - 1) / (MAX_WAVE_POINTS - 1)
            rows = [rows[round(i * step)] for i in range(MAX_WAVE_POINTS)]
        body = [f"{row[0]:.6e} " + " ".join(row[1:]) for row in rows]
        (staging / f"{edge}_wave.dat").write_text("\n".join(head + body) + "\n")
        full.unlink()


def _probe_setup(tech: Tech, route: RouteInputs, n_stages: int, *,
                 max_tran_ns: float | None, cancel: CancelToken | None,
                 end: EndSpec | None, netlists: Mapping[str, Path] | None):
    """Resolve the end, netlists, wire and probe key one probe needs.

    Shared by `simulate` and `probe_job`, so both derive the identical key.
    """
    _refuse_stale_inputs(tech)
    resolved_end = end if end is not None else end_spec(tech.cfg, tech.catalog, route)
    cancellable = {"cancel": cancel} if cancel is not None else {}
    if netlists is None:
        # The deck includes each cell's extracted, reduced netlist.
        netlists = tech.cell_netlists(tech.cells_for(route, resolved_end), **cancellable)
    raise_if_cancelled(cancel)
    wire = tech.wire(route, end_cell=resolved_end.cell, **cancellable)
    raise_if_cancelled(cancel)
    parts = probe_key_parts(tech, route, n_stages, wire, end=resolved_end,
                            netlists=netlists, max_tran_ns=max_tran_ns)
    key = _digest(parts)
    return resolved_end, wire, netlists, key, parts


@dataclass(frozen=True)
class ProbeDecks:
    """The rebuilt top-level decks of one probe, at the first attempt's stop time."""

    key: str                    # the probe key these decks hash to
    simulator: str              # tech.transient_backend.identity: opaque, may span lines
    simulator_name: str         # the configured simulator (spice.simulator), for display
    decks: dict[str, Deck]      # "rise"/"fall", or "cycle" for an active route, in that order


def probe_decks(tech: Tech, route: RouteInputs, n_stages: int, *,
                end_kind: str, max_tran_ns: float | None) -> ProbeDecks:
    """Rebuild the decks a probe would simulate, as its first attempt builds them.

    The setup is the probe's own (end, netlists, wire, key); each deck is built
    with the backend at `tstop_s=None` (the first-attempt estimate), so a view
    shows the same top-level deck text and include paths a real run uses.
    """
    end = end_spec(tech.cfg, tech.catalog, route, end_kind)
    resolved_end, wire, netlists, key, _parts = _probe_setup(
        tech, route, n_stages, max_tran_ns=max_tran_ns, cancel=None,
        end=end, netlists=None)
    edges = ("cycle",) if route.sides.active else ("rise", "fall")
    decks: dict[str, Deck] = {}
    for edge in edges:
        decks[edge] = tech.transient_backend.build_deck(
            tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
            None, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns)
    return ProbeDecks(key=key, simulator=tech.transient_backend.identity,
                      simulator_name=tech.cfg.simulator, decks=decks)


def probe_job(tech: Tech, route: RouteInputs, n_stages: int, *,
              max_tran_ns: float | None = None,
              cancel: CancelToken | None = None) -> ProbeJob:
    """The lumped probe job `simulate` would run, with no cache access.

    The key, end, netlists and wire are exactly `simulate`'s; handing the
    job to an executor runs the decks without reading or writing the probe
    cache. Active-sides routes have no lumped job and are refused.
    """
    if route.sides.active:
        raise ValueError(
            "probe_job runs lumped routes only; an active side route has no "
            "cache-free probe job")
    raise_if_cancelled(cancel)
    resolved_end, wire, netlists, key, _parts = _probe_setup(
        tech, route, n_stages, max_tran_ns=max_tran_ns, cancel=cancel,
        end=None, netlists=None)

    def make_deck(edge: str, tstop_s: float | None):
        return tech.transient_backend.build_deck(
            tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
            tstop_s, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns)

    return ProbeJob(
        key=key, make_deck=make_deck,
        backend_identity=tech.transient_backend.identity,
        simulator_identity=tech.transient_backend.simulator_identity)


def simulate(tech: Tech, route: RouteInputs, n_stages: int,
             cancel: CancelToken | None = None,
             end: EndSpec | None = None,
             netlists: Mapping[str, Path] | None = None,
             ledger: ProbeLedger | None = None,
             executor: ProbeExecutor | None = None,
             progress: Callable[[str], None] | None = None,
             max_tran_ns: float | None = None) -> ProbeResult:
    """Simulate the route as `n_stages` stages, or return the cached probe.

    With a `ledger`, an uncached key is admitted before either edge deck starts:
    admission reserves the launch against the run's cap, and a second in-process
    request for the same key waits for the first one's outcome instead of launching
    a duplicate probe. `executor` runs the admitted probe's decks (local by
    default); it never sees cache hits.
    """
    raise_if_cancelled(cancel)
    resolved_end, wire, netlists, key, parts = _probe_setup(
        tech, route, n_stages, max_tran_ns=max_tran_ns, cancel=cancel,
        end=end, netlists=netlists)
    probes = tech.cache_dir / "probes"
    final = probes / key
    cached = _read_cached(final, key=key, n_stages=n_stages, end=resolved_end)
    log = logger("probe")
    if cached is not None:
        if ledger is not None:
            ledger.hit()
        log.debug("N=%d %s/%s %s L=%g: cache hit", n_stages, route.vth, route.family,
                  route.layer, route.length_um)
        return cached
    flight = None
    if ledger is not None:
        flight, owner = ledger.admit(key)
        if not owner:
            return ledger.join(flight, cancel)
    if executor is None:
        client_of = getattr(tech, "client", None)
        executor = (LocalExecutor(tech.transient_backend, client=client_of())
                    if client_of is not None else LocalExecutor(tech.transient_backend))
    try:
        result = _probe(tech, route, n_stages, resolved_end, wire, netlists, key, final,
                        probes, cancel, log, executor=executor, progress=progress,
                        max_tran_ns=max_tran_ns, parts=parts)
    except BaseException as e:
        if flight is not None:
            ledger.settle(flight, error=e)
        raise
    if flight is not None:
        ledger.settle(flight, result=result)
    return result


def _publish(tech: Tech, route: RouteInputs, staging: Path, final: Path, probes: Path,
             key: str, n_stages: int, resolved_end: EndSpec, result: ProbeResult,
             outcome, parts: dict) -> ProbeResult:
    """Journal and atomically publish one measured probe, lumped or active."""
    try:
        _refuse_stale_inputs(tech)  # nothing is published under a superseded identity
    except ConfigError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _decimate_waveforms(staging)
    _write_synced(staging / "key.json", json.dumps(parts, indent=2, sort_keys=True))
    record = {**result.to_json(), "route": dataclasses.asdict(route),
              "settings": run_settings(tech), "timestamp": datetime.now(UTC).isoformat()}
    _write_synced(staging / "result.json", json.dumps(record, indent=2, sort_keys=True))
    # Serialize the final recheck, quarantine and publish across processes.
    # The probes directory is stable and locking it needs no per-key lock files.
    fd = os.open(probes, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if final.exists():
            winner = _read_cached(final, key=key, n_stages=n_stages, end=resolved_end)
            if winner is not None:
                shutil.rmtree(staging)
                # Keep the published measurements and account for the decks we ran.
                return dataclasses.replace(winner, cached=False, seconds=result.seconds,
                                           ngspice_runs=result.ngspice_runs)
            _move_to_failed(final, probes, f"{key}-unreadable")
        published = publish_atomic(staging, final)
    finally:
        os.close(fd)
    if published:
        # Scheduler provenance goes to the journal beside the probe, never into
        # the published numerical record or the key.
        entry = record if outcome.farm is None else {
            **record, "execution": dataclasses.asdict(outcome.farm)}
        append_jsonl(tech.cache_dir / "probes.jsonl", entry)
    return result


def _probe(tech: Tech, route: RouteInputs, n_stages: int, resolved_end: EndSpec,
           wire, netlists: Mapping[str, Path], key: str, final: Path, probes: Path,
           cancel: CancelToken | None, log, *,
           executor: ProbeExecutor, progress: Callable[[str], None] | None = None,
           max_tran_ns: float | None = None, parts: dict) -> ProbeResult:
    """Run both edge decks of an admitted probe and publish the measurements."""
    log.debug("N=%d %s/%s %s L=%g: simulating (key %s)", n_stages, route.vth,
              route.family, route.layer, route.length_um, key[:12])
    log.verbose("deck written to %s", final.name)

    probes.mkdir(parents=True, exist_ok=True)
    staging = probes / f".staging-{key}-{uuid.uuid4().hex}"
    staging.mkdir()
    start = time.monotonic()
    if route.sides.active:
        return _probe_active(tech, route, n_stages, resolved_end, wire, netlists, key,
                             final, probes, cancel, log, executor=executor,
                             progress=progress, max_tran_ns=max_tran_ns,
                             staging=staging, start=start, parts=parts)

    def make_deck(edge: str, tstop_s: float | None):
        return tech.transient_backend.build_deck(
            tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
            tstop_s, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns)

    job = ProbeJob(key=key, make_deck=make_deck,
                   backend_identity=tech.transient_backend.identity,
                   simulator_identity=tech.transient_backend.simulator_identity)
    try:
        outcome = executor.run_probe(job, staging, progress=progress, cancel=cancel)
    except EdgeFailure as failure:
        if cancel is not None and cancel.cancelled:
            shutil.rmtree(staging, ignore_errors=True)
            raise Cancelled("cancelled") from None
        failed = _move_to_failed(staging, probes, key)
        failed_edge = failure.edge
        logs = sorted(failed.glob("*.log"),
                      key=lambda p: (p.name != f"{failed_edge}.log", p.name))
        raise SimulationFailed(f"{failure.edge}-input deck: {failure.error}", logs) from None
    except Cancelled:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except SimulationFailed as error:
        # A farm failure is not an electrical one, and its scheduler log is the
        # evidence: keep what the executor reported and quarantine the staging.
        failed = _move_to_failed(staging, probes, f"{key}-executor")
        logs = [*error.log_paths, *sorted(failed.glob("*.log"))]
        raise SimulationFailed(str(error), logs) from None
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    rise_deck, rise = outcome.edges["rise"].deck, outcome.edges["rise"].output
    fall_deck, fall = outcome.edges["fall"].deck, outcome.edges["fall"].output
    if outcome.farm is not None:
        log.info("N=%d: %s", n_stages, outcome.farm.text())

    cell = tech.catalog.get(route.vth, route.family, route.drive)
    rise_sigmas = stage_sigmas(
        tech, route, n_stages, wire, resolved_end, rise_deck, rise,
        input_slew_s(cell, tech.th, "rise", max_tran_ns))
    fall_sigmas = stage_sigmas(
        tech, route, n_stages, wire, resolved_end, fall_deck, fall,
        input_slew_s(cell, tech.th, "fall", max_tran_ns))

    def trans(deck, out):
        # Every transition the deck measured: the N stage ends, plus tr_{N+1} at
        # the restorer's output when there is one, so worst_tran_s() sees it.
        return tuple(out.values[name] / deck.derate
                     for name in deck.names if name.startswith("tr_"))

    vdd = tech.pvt.voltage
    edge_energy = {}
    for edge, (deck, out) in (("rise", (rise_deck, rise)), ("fall", (fall_deck, fall))):
        settle = out.values["t_settle"]
        charge = out.values["q_route"]
        i_init = out.values["i_init"]
        if not settle > QUIET_S:
            raise _failed(edge, f"t_settle {settle:.3g} s is not after the input edge", staging,
                          probes, key)
        # Charge can be near zero, or slightly negative, when a local body-diode
        # current cancels the supply current: an inverter driven at N=1 does
        # that. Only reject a value too negative to be physical.
        if charge < -1e-13:
            raise _failed(edge, f"q_route {charge:.3g} C is implausibly negative", staging,
                          probes, key)
        if not math.isfinite(i_init):
            raise _failed(edge, f"i_init {i_init!r} is not finite", staging, probes, key)
        edge_energy[edge] = (settle, charge, i_init)

    def energy(edge: str) -> float:
        # Leakage subtraction the way cell characterization does it: subtract the
        # mean of this deck's initial current and the other deck's, over the
        # integration window. The other deck starts in this deck's final state.
        settle, charge, i_init = edge_energy[edge]
        other = edge_energy["fall" if edge == "rise" else "rise"][2]
        return vdd * charge - vdd * (i_init + other) / 2.0 * (settle - QUIET_S)

    restorer_cell = resolved_end.cell if resolved_end.kind == "restorer" else None
    stage_rise: list[float | None] = [None] * ir_cells(n_stages, restorer_cell is not None)
    stage_fall: list[float | None] = [None] * len(stage_rise)
    for edge, deck, out in (("rise", rise_deck, rise), ("fall", fall_deck, fall)):
        drops = ir_drops(deck, out.values, vdd,
                         measured_arrivals(cell, n_stages, edge, restorer_cell))
        for k, (direction, drop) in drops.items():
            (stage_rise if direction == "rise" else stage_fall)[k - 1] = drop
    elapsed = time.monotonic() - start
    log.debug("N=%d: %.2f s, %d ngspice run(s), rise %.4g ns fall %.4g ns", n_stages,
              elapsed, rise.runs + fall.runs, rise.values["delay"] * 1e9,
              fall.values["delay"] * 1e9)
    result = ProbeResult(
        key=key, n_stages=n_stages, stage_length_um=route.length_um / n_stages,
        delay_rise_s=rise.values["delay"], delay_fall_s=fall.values["delay"],
        tran_rise_s=trans(rise_deck, rise), tran_fall_s=trans(fall_deck, fall),
        run_dir=final, seconds=time.monotonic() - start,
        ngspice_runs=rise.runs + fall.runs, cached=False,
        end_kind=resolved_end.kind,
        end_cell=resolved_end.cell.name if resolved_end.cell is not None else None,
        end_fanout=resolved_end.fanout,
        energy_rise_j=energy("rise"), energy_fall_j=energy("fall"),
        i_init_rise_a=edge_energy["rise"][2], i_init_fall_a=edge_energy["fall"][2],
        t_settle_rise_s=edge_energy["rise"][0], t_settle_fall_s=edge_energy["fall"][0],
        tran_step_ps=rise_deck.tran_step_ps,
        stage_delay_rise_s=stage_delays(rise_deck, rise),
        stage_delay_fall_s=stage_delays(fall_deck, fall),
        stage_sigma_rise_early_s=rise_sigmas[0],
        stage_sigma_rise_late_s=rise_sigmas[1],
        stage_sigma_fall_early_s=fall_sigmas[0],
        stage_sigma_fall_late_s=fall_sigmas[1],
        stage_ir_out_rise_v=tuple(stage_rise),
        stage_ir_out_fall_v=tuple(stage_fall))
    return _publish(tech, route, staging, final, probes, key, n_stages, resolved_end,
                    result, outcome, parts)


def _probe_active(tech: Tech, route: RouteInputs, n_stages: int, resolved_end: EndSpec,
                  wire, netlists: Mapping[str, Path], key: str, final: Path, probes: Path,
                  cancel: CancelToken | None, log, *,
                  executor: ProbeExecutor, progress: Callable[[str], None] | None = None,
                  max_tran_ns: float | None = None, staging: Path, start: float,
                  parts: dict) -> ProbeResult:
    """Run the one cycle deck of an active probe and publish its measurements.

    Admission, staging and publication are shared with the lumped probe; only the
    job (one deck, no retries) and the derivation differ. Energies are the victim
    rail's window charge times VDD, leakage included. A cycle that cannot settle
    inside its windows publishes as infeasible and is cached like any result.
    """
    from longhaul.active_deck import CYCLE, CycleTiming, derive_cycle, edge_view

    def make_deck(edge: str, tstop_s: float | None):
        return tech.transient_backend.build_deck(
            tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
            tstop_s, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns)

    job = ProbeJob(key=key, make_deck=make_deck, retries=0, decks=(CYCLE,),
                   backend_identity=tech.transient_backend.identity,
                   simulator_identity=tech.transient_backend.simulator_identity)
    try:
        outcome = executor.run_probe(job, staging, progress=progress, cancel=cancel)
    except EdgeFailure as failure:
        if cancel is not None and cancel.cancelled:
            shutil.rmtree(staging, ignore_errors=True)
            raise Cancelled("cancelled") from None
        failed = _move_to_failed(staging, probes, key)
        failed_edge = failure.edge
        logs = sorted(failed.glob("*.log"),
                      key=lambda p: (p.name != f"{failed_edge}.log", p.name))
        raise SimulationFailed(f"{failure.edge}-input deck: {failure.error}", logs) from None
    except Cancelled:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except SimulationFailed as error:
        failed = _move_to_failed(staging, probes, f"{key}-executor")
        logs = [*error.log_paths, *sorted(failed.glob("*.log"))]
        raise SimulationFailed(str(error), logs) from None
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    deck, out = outcome.edges[CYCLE].deck, outcome.edges[CYCLE].output
    if outcome.farm is not None:
        log.info("N=%d: %s", n_stages, outcome.farm.text())
    timing = CycleTiming(QUIET_S, route.sides.period_ns * 1e-9)
    restorer = resolved_end.kind == "restorer"
    measured = n_stages + (1 if restorer else 0)
    derived = derive_cycle(out.values, timing, measured, restorer=restorer)
    vdd = tech.pvt.voltage
    if not math.isfinite(derived.i_init_a):
        raise _failed(CYCLE, f"i_init {derived.i_init_a!r} is not finite", staging, probes, key)
    # A window's charge may be negative: an aggressor that switches before the
    # victim node beside it pushes that node past the rail, and the victim's
    # driver returns the coupled charge to the route supply.
    for edge in ("rise", "fall"):
        charge = derived.charge_c[edge]
        if not math.isfinite(charge):
            raise _failed(CYCLE, f"q_{edge} {charge!r} is not finite", staging, probes, key)
    end_cell = resolved_end.cell.name if resolved_end.cell is not None else None
    seconds = time.monotonic() - start
    if derived.infeasible is not None:
        log.debug("N=%d: infeasible at %g ns (%s)", n_stages, route.sides.period_ns,
                  derived.infeasible)
        result = ProbeResult(
            key=key, n_stages=n_stages, stage_length_um=route.length_um / n_stages,
            delay_rise_s=0.0, delay_fall_s=0.0, tran_rise_s=(), tran_fall_s=(),
            run_dir=final, seconds=seconds, ngspice_runs=out.runs, cached=False,
            end_kind=resolved_end.kind, end_cell=end_cell, end_fanout=resolved_end.fanout,
            i_init_rise_a=derived.i_init_a, i_init_fall_a=derived.i_init_a,
            tran_step_ps=deck.tran_step_ps, mode="active",
            infeasible=derived.infeasible)
        return _publish(tech, route, staging, final, probes, key, n_stages, resolved_end,
                        result, outcome, parts)
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    sigmas: dict[str, tuple] = {}
    trans: dict[str, tuple[float, ...]] = {}
    stage_delay: dict[str, tuple[float, ...]] = {}
    ir: dict[str, tuple[float | None, ...]] = {}
    restorer_cell = resolved_end.cell if resolved_end.kind == "restorer" else None
    for edge in ("rise", "fall"):
        view = edge_view(deck, edge, measured)
        edge_out = dataclasses.replace(out, values=derived.edges[edge])
        sigmas[edge] = stage_sigmas(
            tech, route, n_stages, wire, resolved_end, view, edge_out,
            input_slew_s(cell, tech.th, edge, max_tran_ns))
        trans[edge] = tuple(derived.edges[edge][f"tr_{k}"] / deck.derate
                            for k in range(1, measured + 1))
        stage_delay[edge] = stage_delays(view, edge_out)
        drops = ir_drops(deck, out.values, vdd,
                         measured_arrivals(cell, n_stages, edge, restorer_cell),
                         suffix=f"_{edge}")
        ir[edge] = tuple(drops[k][1] for k in range(1, measured + 1))
    log.debug("N=%d: %.2f s, %d ngspice run(s), rise %.4g ns fall %.4g ns", n_stages,
              seconds, out.runs, derived.edges["rise"]["delay"] * 1e9,
              derived.edges["fall"]["delay"] * 1e9)
    result = ProbeResult(
        key=key, n_stages=n_stages, stage_length_um=route.length_um / n_stages,
        delay_rise_s=derived.edges["rise"]["delay"],
        delay_fall_s=derived.edges["fall"]["delay"],
        tran_rise_s=trans["rise"], tran_fall_s=trans["fall"],
        run_dir=final, seconds=seconds, ngspice_runs=out.runs, cached=False,
        end_kind=resolved_end.kind, end_cell=end_cell, end_fanout=resolved_end.fanout,
        energy_rise_j=vdd * derived.charge_c["rise"],
        energy_fall_j=vdd * derived.charge_c["fall"],
        i_init_rise_a=derived.i_init_a, i_init_fall_a=derived.i_init_a,
        tran_step_ps=deck.tran_step_ps,
        stage_delay_rise_s=stage_delay["rise"], stage_delay_fall_s=stage_delay["fall"],
        stage_sigma_rise_early_s=sigmas["rise"][0], stage_sigma_rise_late_s=sigmas["rise"][1],
        stage_sigma_fall_early_s=sigmas["fall"][0], stage_sigma_fall_late_s=sigmas["fall"][1],
        stage_ir_out_rise_v=ir["rise"], stage_ir_out_fall_v=ir["fall"],
        mode="active")
    return _publish(tech, route, staging, final, probes, key, n_stages, resolved_end,
                    result, outcome, parts)

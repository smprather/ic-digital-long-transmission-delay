"""One probe: the cycle deck simulated, cached by key."""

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
from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN
from longhaul.deck import QUIET_S, Deck, measured_arrivals
from longhaul.drive import measure_drive_ohms
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import EdgeFailure, LocalExecutor, ProbeExecutor, ProbeJob
from longhaul.logging_setup import logger
from longhaul.model import EndSpec, RouteInputs, applied_vdd, end_spec
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.run_dir import pinned_run_paths
from longhaul.tech import Tech

# The GUI and any later consumer read at most this many waveform samples.
MAX_WAVE_POINTS = 2000
# How often a waiter on a shared probe looks at its own cancel token.
WAIT_POLL_S = 0.02


class _Flight:
    """One admitted probe. Whoever admitted it runs the decks and settles the outcome;
    every other in-process request for the same key waits for it."""

    __slots__ = ("done", "error", "result", "key")

    def __init__(self, key: str) -> None:
        self.key = key
        self.done = threading.Event()
        self.result: "ProbeResult | None" = None
        self.error: BaseException | None = None


class ProbeLedger:
    """The probes one logical run started, counted when they are admitted.

    Concurrent in-process requests for the same key share one launch and one
    outcome; publication between processes stays atomic through the cache.

    A scope shares its parent's in-flight keys but counts on its own, so one
    solve can report what it started without losing the run's total.
    """

    def __init__(self, *, _parent: ProbeLedger | None = None) -> None:
        self._parent = _parent
        self._root = _parent._root if _parent is not None else self
        self._lock = self._root._lock if _parent is not None else threading.Lock()
        self.launched = self.hits = self.shared = self.failed = self.runs = 0
        self._flights: dict[str, _Flight] = {}

    def scope(self) -> ProbeLedger:
        """A child that shares this ledger's in-flight probes."""
        return ProbeLedger(_parent=self)

    def _bump(self, name: str, amount: int = 1) -> None:
        node: "ProbeLedger | None" = self
        while node is not None:
            setattr(node, name, getattr(node, name) + amount)
            node = node._parent

    def hit(self) -> None:
        """Record a probe the cache answered; it costs no launch."""
        with self._lock:
            self._bump("hits")

    def admit_search_probe(self) -> None:
        """Record a temporary coarse probe launch."""
        with self._lock:
            self._bump("launched")

    def finish_search_probe(self, runs: int | None) -> None:
        """Record the simulator runs or failure of an admitted coarse probe."""
        with self._lock:
            if runs is None:
                self._bump("failed")
            else:
                self._bump("runs", runs)

    def admit(self, key: str, *, read_cache: Callable[[], "ProbeResult | None"] | None = None
              ) -> tuple[_Flight, bool]:
        """Reserve `key`. Returns the flight and whether this caller owns the launch.

        A key another caller already admitted is joinable; an equivalent record
        already published turns the admission into a hit.
        """
        root = self._root
        with root._lock:
            flight = root._flights.get(key)
            if flight is not None:
                self._bump("shared")
                return flight, False
            flight = _Flight(key)
            if read_cache is not None:
                # A previous owner may have published after the caller's
                # cache check and left the table before this admission.
                cached = read_cache()
                if cached is not None:
                    self._bump("hits")
                    flight.result = cached
                    flight.done.set()
                    return flight, False
            self._bump("launched")
            root._flights[key] = flight
            return flight, True

    def settle(self, flight: _Flight, result: "ProbeResult | None" = None,
               error: BaseException | None = None) -> None:
        """Publish the outcome of an admitted probe to everyone waiting for it."""
        with self._lock:
            flight.result, flight.error = result, error
            if isinstance(error, Cancelled):
                self._bump("launched", -1)
            elif error is not None:
                self._bump("failed")
            elif result is not None:
                self._bump("runs", result.ngspice_runs)
            del self._root._flights[flight.key]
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
    tran_step_ps: float | None = None  # the step the deck actually ran with
    # Per-stage delays d_1..d_M, in seconds and not derated; they sum to the delay.
    stage_delay_rise_s: tuple[float, ...] = ()
    stage_delay_fall_s: tuple[float, ...] = ()
    # Per-stage 1σ LVF spread, one per stage of that input-edge deck.
    stage_sigma_rise_early_s: tuple[float, ...] = ()
    stage_sigma_rise_late_s: tuple[float, ...] = ()
    stage_sigma_fall_early_s: tuple[float, ...] = ()
    stage_sigma_fall_late_s: tuple[float, ...] = ()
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
            tran_step_ps=d["tran_step_ps"],
            stage_delay_rise_s=tuple(d["stage_delay_rise_s"]),
            stage_delay_fall_s=tuple(d["stage_delay_fall_s"]),
            stage_sigma_rise_early_s=tuple(d["stage_sigma_rise_early_s"]),
            stage_sigma_rise_late_s=tuple(d["stage_sigma_rise_late_s"]),
            stage_sigma_fall_early_s=tuple(d["stage_sigma_fall_early_s"]),
            stage_sigma_fall_late_s=tuple(d["stage_sigma_fall_late_s"]),
            stage_ir_out_rise_v=tuple(d["stage_ir_out_rise_v"]),
            stage_ir_out_fall_v=tuple(d["stage_ir_out_fall_v"]),
            infeasible=d["infeasible"])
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
                     "tran_step_ps"):
            optional(getattr(self, name), name)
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
            if (self.energy_rise_j is not None or self.energy_fall_j is not None):
                raise ValueError("an infeasible result stores no energies")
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


def extracted_cap_per_um(wire) -> float:
    """The extracted wire capacitance: raw ground plus lateral coupling."""
    return wire.c_couple_f_per_um + wire.c_ground_raw_f_per_um


def stage_sources(tech, route: RouteInputs, n_stages: int, wire,
                  end: EndSpec) -> tuple[tuple, ...]:
    """(cell, load in farads) of every stage: the N route stages, then the restorer."""
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    seg_f = extracted_cap_per_um(wire) * route.length_um / n_stages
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
                 deck, out, input_slew_s: float | None) -> tuple[tuple[float, ...],
                                                                  tuple[float, ...]]:
    """(early, late) 1σ of every stage, looked up at that stage's own operating point.

    Stage k's input slew is stage k-1's measured transition (the transition
    limit, or the measured pre-driver output, for the first stage), its load
    is the stage's wire segment plus what it drives, and its output edge is
    the edge it actually produces, so an inverter alternates.
    """
    arrivals = measured_arrivals(tech.catalog.get(route.vth, route.family, route.drive),
                                 n_stages, deck.edge, end.cell if end.kind == "restorer"
                                 else None)
    early: list[float] = []
    late: list[float] = []
    slew = (tech.cfg.stimulus_ramp_ns * 1e-9 if input_slew_s is None
            else input_slew_s)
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

    With a transition limit the first stage is driven by the limit ramp, so
    its table-unit slew is the limit itself. Without a limit the measured
    pre-driver output transition is used instead (see `_first_stage_slew`).
    """
    if max_tran_ns is not None:
        return max_tran_ns * 1e-9
    raise ValueError("without max_tran_ns, use the measured pre-driver transition")


def _first_stage_slew(tech, cell, deck, out, edge: str,
                      max_tran_ns: float | None) -> float | None:
    if max_tran_ns is not None:
        return input_slew_s(cell, tech.th, edge, max_tran_ns)
    try:
        return abs(out.values[f"inhi_{edge}"] - out.values[f"inlo_{edge}"]) / deck.derate
    except KeyError:
        return None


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
    every token is a number (and it has a second token); it is header when
    its first token is not a number, `wr_vecnames` headers included. A line
    with a numeric first token and non-numeric columns is dropped. Returns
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
        try:
            [float(x) for x in parts[1:]]
        except ValueError:
            # A numeric time with non-numeric columns (a truncated write) is
            # neither a sample nor a header: drop it.
            continue
        rows.append((first, *parts[1:]))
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
                 end: EndSpec | None, netlists: Mapping[str, Path] | None,
                 coarse_tran_s: Mapping[int, float] | None = None,
                 executor: ProbeExecutor | None = None,
                 progress: Callable[[str], None] | None = None):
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
    drive_ohms = measure_drive_ohms(
        tech, tech.catalog.get(route.vth, route.family, route.drive),
        cancel=cancel, executor=executor, progress=progress)
    raise_if_cancelled(cancel)
    parts = probe_key_parts(tech, route, n_stages, wire, end=resolved_end,
                            netlists=netlists, max_tran_ns=max_tran_ns,
                            drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)
    key = _digest(parts)
    return resolved_end, wire, netlists, key, parts, drive_ohms


@dataclass(frozen=True)
class ProbeDecks:
    """The rebuilt top-level decks of one probe, at the first attempt's stop time."""

    key: str                    # the probe key these decks hash to
    simulator: str              # tech.transient_backend.identity: opaque, may span lines
    simulator_name: str         # the configured simulator (spice.simulator), for display
    decks: dict[str, Deck]      # "cycle", the one deck of a probe


def probe_decks(tech: Tech, route: RouteInputs, n_stages: int, *,
                end_kind: str, max_tran_ns: float | None,
                coarse_tran_s: Mapping[int, float] | None = None) -> ProbeDecks:
    """Rebuild the decks a probe would simulate, as its first attempt builds them.

    The setup is the probe's own (end, netlists, wire, key); each deck is built
    with the backend at `tstop_s=None` (the first-attempt estimate), so a view
    shows the same top-level deck text and include paths a real run uses.
    """
    end = end_spec(tech.cfg, tech.catalog, route, end_kind)
    resolved_end, wire, netlists, key, _parts, drive_ohms = _probe_setup(
        tech, route, n_stages, max_tran_ns=max_tran_ns, cancel=None,
        end=end, netlists=None, coarse_tran_s=coarse_tran_s)
    edges = ("cycle",)
    decks: dict[str, Deck] = {}
    for edge in edges:
        with pinned_run_paths(getattr(tech, "run", None)):
            decks[edge] = tech.transient_backend.build_deck(
                tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
                None, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns,
                drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)
    return ProbeDecks(key=key, simulator=tech.transient_backend.identity,
                      simulator_name=tech.cfg.simulator, decks=decks)


def probe_job(tech: Tech, route: RouteInputs, n_stages: int, *,
              max_tran_ns: float | None = None,
              cancel: CancelToken | None = None,
              coarse_tran_s: Mapping[int, float] | None = None,
              executor: ProbeExecutor | None = None,
              progress: Callable[[str], None] | None = None) -> ProbeJob:
    """The probe job `simulate` would run, with no cache access.

    The key, end, netlists and wire are exactly `simulate`'s; handing the
    job to an executor runs the cycle deck without reading or writing the
    probe cache.
    """
    raise_if_cancelled(cancel)
    resolved_end, wire, netlists, key, _parts, drive_ohms = _probe_setup(
        tech, route, n_stages, max_tran_ns=max_tran_ns, cancel=cancel,
        end=None, netlists=None, coarse_tran_s=coarse_tran_s,
        executor=executor, progress=progress)

    def make_deck(edge: str, tstop_s: float | None):
        with pinned_run_paths(getattr(tech, "run", None)):
            return tech.transient_backend.build_deck(
                tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
                tstop_s, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns,
                drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)

    sim_args = tuple(getattr(tech.transient_backend, "simulator_args", ())) or tuple(
        getattr(tech.cfg, "simulator_args", ()))
    return ProbeJob(
        key=key, make_deck=make_deck, retries=0, decks=("cycle",),
        backend_identity=tech.transient_backend.identity_for_args(sim_args),
        simulator_identity=tech.transient_backend.simulator_identity,
        simulator_args=sim_args,
        deck_timeout_min=float(getattr(
            tech.cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)))


def simulate(tech: Tech, route: RouteInputs, n_stages: int,
             cancel: CancelToken | None = None,
             end: EndSpec | None = None,
             netlists: Mapping[str, Path] | None = None,
             ledger: ProbeLedger | None = None,
             executor: ProbeExecutor | None = None,
             progress: Callable[[str], None] | None = None,
             max_tran_ns: float | None = None,
             coarse_tran_s: Mapping[int, float] | None = None) -> ProbeResult:
    """Simulate the route as `n_stages` stages, or return the cached probe.

    With a `ledger`, an uncached key is admitted before the cycle deck starts
    and a second in-process request for the same key waits for the first one's
    outcome instead of launching a duplicate probe. `executor` runs the
    admitted probe's decks (local by default); it never sees cache hits.
    """
    raise_if_cancelled(cancel)
    resolved_end, wire, netlists, key, parts, drive_ohms = _probe_setup(
        tech, route, n_stages, max_tran_ns=max_tran_ns, cancel=cancel,
        end=end, netlists=netlists, coarse_tran_s=coarse_tran_s,
        executor=executor, progress=progress)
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
    for other_cache in getattr(tech, "cache_from", ()):
        other = Path(other_cache)
        cached = _read_cached(other / "probes" / key, key=key,
                              n_stages=n_stages, end=resolved_end)
        if cached is None:
            continue
        if ledger is not None:
            ledger.hit()
        log.debug("N=%d %s/%s %s L=%g: cache hit in %s", n_stages, route.vth,
                  route.family, route.layer, route.length_um, other.parent)
        return cached
    flight = None
    if ledger is not None:
        def read_cache():
            return _read_cached(final, key=key, n_stages=n_stages, end=resolved_end)

        while True:
            raise_if_cancelled(cancel)
            flight, owner = ledger.admit(key, read_cache=read_cache)
            if owner:
                break
            try:
                return ledger.join(flight, cancel)
            except Cancelled:
                # Another solve's speculative probe was cancelled. An active
                # caller can take over the key with its own token.
                raise_if_cancelled(cancel)
    if executor is None:
        client_of = getattr(tech, "client", None)
        executor = (LocalExecutor(tech.transient_backend, client=client_of())
                    if client_of is not None else LocalExecutor(tech.transient_backend))
    try:
        result = _probe(tech, route, n_stages, resolved_end, wire, netlists, key, final,
                        probes, cancel, log, executor=executor, progress=progress,
                        max_tran_ns=max_tran_ns, parts=parts, drive_ohms=drive_ohms,
                        coarse_tran_s=coarse_tran_s)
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
    """Journal and atomically publish one measured probe."""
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
           max_tran_ns: float | None = None, parts: dict,
           drive_ohms: float,
           coarse_tran_s: Mapping[int, float] | None = None) -> ProbeResult:
    """Run the cycle deck of one probe and publish its measurements.

    Energies are the victim rail's window charge times VDD, leakage included.
    A cycle that cannot settle inside its windows publishes as infeasible and
    is cached like any result.
    """
    from longhaul.active_deck import (
        CYCLE,
        CycleTiming,
        cycle_arrivals,
        derive_cycle,
        edge_view,
    )

    log.debug("N=%d %s/%s %s L=%g: simulating (key %s)", n_stages, route.vth,
              route.family, route.layer, route.length_um, key[:12])
    log.verbose("deck written to %s", final.name)
    probes.mkdir(parents=True, exist_ok=True)
    staging = probes / f".staging-{key}-{uuid.uuid4().hex}"
    staging.mkdir()
    start = time.monotonic()

    def make_deck(edge: str, tstop_s: float | None):
        with pinned_run_paths(getattr(tech, "run", None)):
            return tech.transient_backend.build_deck(
                tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, n_stages, edge,
                tstop_s, end=resolved_end, netlists=netlists, max_tran_ns=max_tran_ns,
                drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)

    sim_args = tuple(getattr(tech.transient_backend, "simulator_args", ())) or tuple(
        getattr(tech.cfg, "simulator_args", ()))
    job = ProbeJob(key=key, make_deck=make_deck, retries=0, decks=(CYCLE,),
                   backend_identity=tech.transient_backend.identity_for_args(sim_args),
                   simulator_identity=tech.transient_backend.simulator_identity,
                   simulator_args=sim_args,
                   deck_timeout_min=float(getattr(
                       tech.cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)))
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
        # Point every log the executor named at its quarantined copy (the
        # staging paths it handed back no longer exist), dedupe in order,
        # and keep scheduler.log first when the job left one.
        remapped: list[Path] = []
        for path in error.log_paths:
            try:
                path = failed / path.relative_to(staging)
            except ValueError:
                pass
            remapped.append(path)
        logs: list[Path] = []
        for path in [*remapped, *sorted(failed.glob("*.log"))]:
            if path not in logs:
                logs.append(path)
        logs.sort(key=lambda p: p.name != "scheduler.log")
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
    derived = derive_cycle(out.values, timing, measured, restorer=restorer,
                           arrivals=cycle_arrivals(deck.measures))
    # Energies and IR drops are reckoned at the applied supply (the rail the
    # deck actually drove), which is the Liberty voltage raised by the boost.
    vdd = applied_vdd(tech.pvt.voltage, route.vdd_boost_pct)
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
            tran_step_ps=deck.tran_step_ps,
            infeasible=derived.infeasible)
        return _publish(tech, route, staging, final, probes, key, n_stages, resolved_end,
                        result, outcome, parts)
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    sigmas: dict[str, tuple] = {}
    trans: dict[str, tuple[float, ...]] = {}
    stage_delay: dict[str, tuple[float, ...]] = {}
    ir: dict[str, dict[int, float | None]] = {"rise": {}, "fall": {}}
    restorer_cell = resolved_end.cell if resolved_end.kind == "restorer" else None
    for edge in ("rise", "fall"):
        view = edge_view(deck, edge, measured)
        edge_out = dataclasses.replace(out, values=derived.edges[edge])
        sigmas[edge] = stage_sigmas(
            tech, route, n_stages, wire, resolved_end, view, edge_out,
            _first_stage_slew(tech, cell, deck, out, edge, max_tran_ns))
        trans[edge] = tuple(derived.edges[edge][f"tr_{k}"] / deck.derate
                            for k in range(1, measured + 1))
        stage_delay[edge] = stage_delays(view, edge_out)
        drops = ir_drops(deck, out.values, vdd,
                         measured_arrivals(cell, n_stages, edge, restorer_cell),
                         suffix=f"_{edge}")
        for stage, (direction, drop) in drops.items():
            ir[direction][stage] = drop
    log.debug("N=%d: %.2f s, %d simulator run(s), rise %.4g ns fall %.4g ns", n_stages,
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
        stage_ir_out_rise_v=tuple(ir["rise"][k] for k in range(1, measured + 1)),
        stage_ir_out_fall_v=tuple(ir["fall"][k] for k in range(1, measured + 1)))
    return _publish(tech, route, staging, final, probes, key, n_stages, resolved_end,
                    result, outcome, parts)

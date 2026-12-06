"""One probe: both input edges simulated in parallel, cached by key."""

import dataclasses
import json
import math
import os
import shutil
import threading
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from longhaul.cache import (append_jsonl, changed_inputs, probe_key, publish_atomic,
                            run_settings)
from longhaul.deck import QUIET_S, build_deck
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.model import EndSpec, RouteInputs, end_spec
from longhaul.ngspice import CancelToken, raise_if_cancelled, run_with_retry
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
        """Wait for another request's probe and take its outcome, or give up on a cancel."""
        if cancel is not None and cancel.cancelled:
            raise Cancelled("cancelled")
        while not flight.done.wait(WAIT_POLL_S):
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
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

    def worst_tran_s(self) -> float:
        return max(*self.tran_rise_s, *self.tran_fall_s)

    def to_json(self) -> dict:
        d = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)
             if f.name not in ("run_dir", "cached")}
        d["tran_rise_s"] = list(self.tran_rise_s)
        d["tran_fall_s"] = list(self.tran_fall_s)
        d["stage_delay_rise_s"] = list(self.stage_delay_rise_s)
        d["stage_delay_fall_s"] = list(self.stage_delay_fall_s)
        return d

    @classmethod
    def from_json(cls, d: dict, run_dir: Path, cached: bool = True) -> "ProbeResult":
        """Every field is required: a record from an older version raises KeyError,
        which the cache treats as a miss."""
        return cls(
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
            stage_delay_fall_s=tuple(d["stage_delay_fall_s"]))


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


def _read_cached(final: Path) -> ProbeResult | None:
    """The published probe in `final`, or None when it is missing or unreadable."""
    try:
        record = json.loads((final / "result.json").read_text())
        return ProbeResult.from_json(record, final, cached=True)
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


def _wave_rows(path: Path) -> list[tuple[float, str, str]] | None:
    """The numeric samples of a `wrdata` file, or None when it is missing/unusable.

    `wr_vecnames` writes a header line per vector, so rows that do not parse as
    three numbers are skipped.
    """
    try:
        text = path.read_text()
    except OSError:
        return None
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            rows.append((float(parts[0]), parts[1], parts[2]))
        except ValueError:
            continue
    return rows or None


def _numeric(line: str) -> bool:
    try:
        [float(x) for x in line.split()]
    except ValueError:
        return False
    return True


def _decimate_waveforms(staging: Path) -> None:
    """Replace each full waveform with at most MAX_WAVE_POINTS samples.

    The deck writes undecimated data so the measurements are untouched; the
    published directory carries only the decimated copy, keeping the first and
    last sample. A missing or unusable file leaves the decimated one absent.
    """
    for edge in ("rise", "fall"):
        full = staging / f"{edge}_wave_full.dat"
        rows = _wave_rows(full)
        if rows is None:
            full.unlink(missing_ok=True)
            continue
        if len(rows) > MAX_WAVE_POINTS:
            step = (len(rows) - 1) / (MAX_WAVE_POINTS - 1)
            rows = [rows[round(i * step)] for i in range(MAX_WAVE_POINTS)]
        # Every line that is not a sample, wr_vecnames' header included (which,
        # like a sample, has three tokens).
        head = [line for line in full.read_text().splitlines()
                if line.strip() and not _numeric(line)]
        body = [f"{t:.6e} {a} {b}" for t, a, b in rows]
        (staging / f"{edge}_wave.dat").write_text("\n".join(head + body) + "\n")
        full.unlink()


def simulate(tech: Tech, route: RouteInputs, n_stages: int,
             cancel: CancelToken | None = None,
             end: EndSpec | None = None,
             netlists: Mapping[str, Path] | None = None,
             ledger: ProbeLedger | None = None) -> ProbeResult:
    """Simulate the route as `n_stages` stages, or return the cached probe.

    With a `ledger`, an uncached key is admitted before either edge deck starts:
    admission reserves the launch against the run's cap, and a second in-process
    request for the same key waits for the first one's outcome instead of launching
    a duplicate probe.
    """
    raise_if_cancelled(cancel)
    _refuse_stale_inputs(tech)
    resolved_end = end if end is not None else end_spec(tech.cfg, tech.catalog, route)
    cancellable = {"cancel": cancel} if cancel is not None else {}
    if netlists is None:
        # The deck includes each cell's extracted, reduced netlist.
        netlists = tech.cell_netlists(tech.cells_for(route, resolved_end), **cancellable)
    raise_if_cancelled(cancel)
    wire = tech.wire(route, end_cell=resolved_end.cell, **cancellable)
    raise_if_cancelled(cancel)
    key = probe_key(tech, route, n_stages, wire, end=resolved_end, netlists=netlists)
    probes = tech.cache_dir / "probes"
    final = probes / key
    cached = _read_cached(final)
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
    try:
        result = _probe(tech, route, n_stages, resolved_end, wire, netlists, key, final,
                        probes, cancel, log)
    except BaseException as e:
        if flight is not None:
            ledger.settle(flight, error=e)
        raise
    if flight is not None:
        ledger.settle(flight, result=result)
    return result


def _probe(tech: Tech, route: RouteInputs, n_stages: int, resolved_end: EndSpec,
           wire, netlists: Mapping[str, Path], key: str, final: Path, probes: Path,
           cancel: CancelToken | None, log) -> ProbeResult:
    """Run both edge decks of an admitted probe and publish the measurements."""
    log.debug("N=%d %s/%s %s L=%g: simulating (key %s)", n_stages, route.vth,
              route.family, route.layer, route.length_um, key[:12])
    log.verbose("deck written to %s", final.name)

    probes.mkdir(parents=True, exist_ok=True)
    staging = probes / f".staging-{key}-{uuid.uuid4().hex}"
    staging.mkdir()
    start = time.monotonic()

    def run(edge: str):
        def make_deck(tstop_s):
            return build_deck(tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire,
                              n_stages, edge, tstop_s, end=resolved_end,
                              netlists=netlists)
        return run_with_retry(make_deck, staging, cancel)

    outcomes, errors = {}, {}
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {edge: pool.submit(run, edge) for edge in ("rise", "fall")}
        # The pool context waited for both futures.
        for edge, future in futures.items():
            try:
                outcomes[edge] = future.result()
            except SimulationFailed as e:
                errors[edge] = e
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if errors:
        if (cancel is not None and cancel.cancelled) or any(
                isinstance(e, Cancelled) for e in errors.values()):
            shutil.rmtree(staging, ignore_errors=True)
            raise Cancelled("cancelled")
        edge, error = next(iter(errors.items()))  # the rise deck's, when both failed
        failed = _move_to_failed(staging, probes, key)
        logs = sorted(failed.glob("*.log"), key=lambda p: (p.name != f"{edge}.log", p.name))
        raise SimulationFailed(f"{edge}-input deck: {error}", logs)
    (rise_deck, rise), (fall_deck, fall) = outcomes["rise"], outcomes["fall"]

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

    try:
        _refuse_stale_inputs(tech)  # nothing is published under a superseded identity
    except ConfigError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _decimate_waveforms(staging)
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
        stage_delay_fall_s=stage_delays(fall_deck, fall))
    record = {**result.to_json(), "route": dataclasses.asdict(route),
              "settings": run_settings(tech), "timestamp": datetime.now(UTC).isoformat()}
    _write_synced(staging / "result.json", json.dumps(record, indent=2, sort_keys=True))
    if final.exists() and _read_cached(final) is None:
        # A published probe that cannot be read: set it aside so this one takes its place.
        try:
            _move_to_failed(final, probes, f"{key}-unreadable")
        except FileNotFoundError:
            pass  # another process moved it first
    if publish_atomic(staging, final):
        append_jsonl(tech.cache_dir / "probes.jsonl", record)
    return result

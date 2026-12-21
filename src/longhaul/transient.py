"""Transient simulation backend interface for pluggable simulators.

A backend handles deck generation, execution, and output parsing. The default
backend uses ngspice; alternate backends can use other simulators.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN
from longhaul.deck import AccuracyMode, Circuit, Deck
from longhaul.errors import ConfigError
from longhaul.meas_dialect import NGSPICE, MeasDialect

if TYPE_CHECKING:
    from longhaul.catalog import Catalog
    from longhaul.config import Config
    from longhaul.liberty import Pvt, Thresholds
    from longhaul.model import EndSpec, RouteInputs, WireModel
    from longhaul.ngspice import CancelToken


def _accepts_keyword(fn, keyword: str) -> bool:
    """Whether `fn` can be called with `keyword=...` (a parameter or **kwargs)."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    named = parameters.get(keyword)
    if named is not None and named.kind is not inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values())


@dataclass(frozen=True)
class SimulationOutput:
    """Parsed output from a transient simulation, for one input edge."""

    values: dict[str, float]  # measurement name -> value
    log: str = ""  # simulator log text
    seconds: float = 0.0
    runs: int = 1  # decks actually run, including stop-time retries


class TransientSimBackend(ABC):
    """Abstract base for transient simulation backends.

    A backend generates decks, runs simulations, and parses outputs. The route
    topology and measurement definitions are shared; the backend handles
    simulator-specific syntax, execution, and parsing.

    `run_deck` must write the deck to `<edge>.sp`, keep a simulator log in
    `<edge>.log`, and write the end-of-line waveform to `<edge>_wave_full.dat`
    (the `wrdata` column layout used by the ngspice deck) when its simulator
    supports waveforms. The probe decimates that file and publishes the copy.
    """

    requires_tools = False
    tool: str | None = None  # the external simulator executable, when there is one
    # The native measurement dialect, or None to evaluate Measure specs in Python.
    meas_dialect: MeasDialect | None = None
    # Extra command-line options forwarded verbatim to the simulator.
    simulator_args: tuple[str, ...] = ()
    search_accuracy_modes: frozenset[AccuracyMode] = frozenset()

    def require_search_accuracy(self, accuracy: AccuracyMode) -> None:
        if accuracy not in self.search_accuracy_modes:
            raise ConfigError(f"{self.name} does not support search accuracy {accuracy.value!r}")

    def build_search_deck(self, cfg: Config, circuit: Circuit, *,
                          max_tran_ns: float, accuracy: AccuracyMode) -> Deck:
        """Apply a backend-specific preset or reject the requested accuracy.

        The circuit has the coarse mesh and crossing measurements already.
        The backend sets numerical accuracy and tags the rendered deck with
        the applied mode. See the transient backend guide for calibration.
        """
        raise ConfigError(f"{self.name} does not implement search accuracy {accuracy.value!r}")

    @property
    def simulator_identity(self) -> str:
        """The simulator tool's own identity (`""` when it has none).

        An opaque string, the plugin author's choice: a version banner, a hash
        of the tool binary, or both. It must change whenever the tool could
        produce different results, stay the same between calls on one install,
        and be cheap: it is read once per run and once per farm job, where the
        worker's own answer must equal the submit host's.
        """
        return ""

    def refresh_identity(self, cancel: CancelToken | None = None) -> None:
        """Re-read the tool identity into this backend; the default keeps it."""

    @property
    @abstractmethod
    def name(self) -> str:
        """A short identifier for this backend (e.g., "ngspice", "spectre")."""

    @property
    @abstractmethod
    def identity(self) -> str:
        """An opaque string that identifies this backend and its tool.

        The plugin author's choice of content (for example `"<name>:<hash of
        the binary>"`); longhaul only compares it. Used in the technology
        revision and probe key so that changing the backend invalidates cached
        results.
        """

    def identity_for_args(self, simulator_args: Sequence[str]) -> str:
        """The backend identity for a job run with `simulator_args`.

        Equal to `identity` for the configured options. A backend whose
        `identity` folds its simulator options in overrides this so a job
        that replaces them (a coarser search preset) reports the options it
        actually runs with.
        """
        return self.identity

    @abstractmethod
    def build_deck(
        self,
        cfg: Config,
        pvt: Pvt,
        th: Thresholds,
        catalog: Catalog,
        route: RouteInputs,
        wire: WireModel,
        n_stages: int,
        edge: str,  # "cycle"
        tstop_s: float | None,
        end: EndSpec | None,
        netlists: Mapping[str, Path] | None,
        max_tran_ns: float | None = None,
        *,
        drive_ohms: float,
        coarse_tran_s: Mapping[int, float] | None = None,
    ) -> Deck:
        """Generate a simulation deck for the given route and edge."""

    def args_for_deck(self, deck: Deck) -> tuple[str, ...]:
        """The simulator options `run_deck` would apply to `deck`.

        A farm worker receives the deck text and these options, not the
        deck's accuracy tag, so a backend that sets search accuracy on the
        command line (rather than in the deck) must report it here.
        """
        return self.simulator_args

    @abstractmethod
    def run_deck(
        self,
        deck: Deck,
        work_dir: Path,
        cancel: CancelToken | None,
    ) -> SimulationOutput:
        """Run a single deck and parse its output."""

    @abstractmethod
    def parse_output(self, work_dir: Path, deck: Deck) -> SimulationOutput:
        """Parse simulator output files in the work directory.

        Separate from run_deck to allow re-parsing cached results.
        """

    def run_with_retry(
        self,
        make_deck: Callable[[float | None], Deck],
        work_dir: Path,
        cancel: CancelToken | None,
        retries: int = 6,
        deck_timeout_min: float | None = None,
    ) -> tuple[Deck, SimulationOutput]:
        """Run the deck, rebuilding with twice the stop time while a measurement is
        missing (up to `retries` times). Any other failure is raised at once.

        `deck_timeout_min` overrides the backend's configured per-deck timeout
        (0 = no timeout) when the backend accepts it.
        """
        from longhaul.errors import MeasurementMissing
        from longhaul.logging_setup import logger
        from longhaul.ngspice import raise_if_cancelled, snapshot_attempt

        deck = make_deck(None)
        for attempt in range(retries + 1):
            raise_if_cancelled(cancel)
            run_kwargs = {}
            if (deck_timeout_min is not None
                    and _accepts_keyword(self.run_deck, "deck_timeout_min")):
                run_kwargs["deck_timeout_min"] = deck_timeout_min
            try:
                out = self.run_deck(deck, work_dir, cancel, **run_kwargs)
            except MeasurementMissing as e:
                logger("transient").info(
                    "%s: a measurement is missing; retry %d with tstop %.4g ns",
                    deck.edge, attempt + 1, deck.tstop_s * 2e9)
                if attempt == retries:
                    raise MeasurementMissing(
                        f"{e} after {attempt + 1} runs, last stop time {deck.tstop_s:.3g} s",
                        e.log_paths) from None
                snapshot_attempt(work_dir, deck.edge, attempt)
                deck = make_deck(deck.tstop_s * 2)
            else:
                # Each earlier attempt ran at least one deck; a backend that
                # retried internally reports its own count.
                return deck, dataclasses.replace(out, runs=out.runs + attempt)
        raise AssertionError("unreachable")


class NgspiceTransientBackend(TransientSimBackend):
    """The default transient backend: build and run ngspice decks."""

    requires_tools = True
    tool = "ngspice"
    meas_dialect = NGSPICE
    search_accuracy_modes = frozenset({AccuracyMode.VERY_LOW})

    def __init__(self, ngspice_id: str, simulator_args: Sequence[str] = (),
                 deck_timeout_min: float = DEFAULT_DECK_TIMEOUT_MIN) -> None:
        self.ngspice_id = ngspice_id
        self.simulator_args = tuple(simulator_args)
        self.deck_timeout_min = float(deck_timeout_min)

    @property
    def name(self) -> str:
        return "ngspice"

    @property
    def identity(self) -> str:
        base = f"ngspice:{self.ngspice_id}"
        if self.simulator_args:
            return f"{base}:args={json.dumps(list(self.simulator_args))}"
        return base

    def identity_for_args(self, simulator_args: Sequence[str]) -> str:
        args = tuple(simulator_args)
        if args == self.simulator_args:
            return self.identity
        base = f"ngspice:{self.ngspice_id}"
        if args:
            return f"{base}:args={json.dumps(list(args))}"
        return base

    @property
    def simulator_identity(self) -> str:
        return self.ngspice_id

    def refresh_identity(self, cancel: CancelToken | None = None) -> None:
        # Resolved through tech, which owns the identity lookup load_tech uses.
        from longhaul.tech import ngspice_identity

        self.ngspice_id = ngspice_identity(cancel)

    def build_deck(
        self,
        cfg: Config,
        pvt: Pvt,
        th: Thresholds,
        catalog: Catalog,
        route: RouteInputs,
        wire: WireModel,
        n_stages: int,
        edge: str,
        tstop_s: float | None,
        end: EndSpec | None,
        netlists: Mapping[str, Path] | None,
        max_tran_ns: float | None = None,
        *,
        drive_ohms: float,
        coarse_tran_s: Mapping[int, float] | None = None,
    ) -> Deck:
        from longhaul.deck import build_deck

        return build_deck(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s,
                          end=end, netlists=netlists or {}, max_tran_ns=max_tran_ns,
                          drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)

    def run_deck(
        self,
        deck: Deck,
        work_dir: Path,
        cancel: CancelToken | None,
        *,
        deck_timeout_min: float | None = None,
    ) -> SimulationOutput:
        from longhaul.ngspice import run_deck

        timeout = self.deck_timeout_min if deck_timeout_min is None else deck_timeout_min
        kwargs: dict = {}
        if self.simulator_args:
            kwargs["simulator_args"] = self.simulator_args
        if _accepts_keyword(run_deck, "deck_timeout_min"):
            kwargs["deck_timeout_min"] = timeout
        out = run_deck(deck, work_dir, cancel, **kwargs)
        return SimulationOutput(out.values, out.stdout, out.seconds, out.runs)

    def build_search_deck(self, cfg: Config, circuit: Circuit, *,
                          max_tran_ns: float, accuracy: AccuracyMode) -> Deck:
        from longhaul.config import spice_token
        from longhaul.deck import (
            deck_from_circuit,
            ngspice_meas_line,
            render_shared,
            spice_signal,
        )
        from longhaul.measure import saved_signals

        self.require_search_accuracy(accuracy)
        circuit = dataclasses.replace(circuit, step_ps=min(40.0, max_tran_ns * 1000 / 12))
        signals = " ".join(spice_signal(signal) for signal in saved_signals(circuit.measures, ()))
        options = "reltol=0.01 vntol=1e-5 abstol=1e-11 trtol=14"
        lines = [circuit.title, ".control", "set num_threads=1",
                 *(f"pre_osdi {spice_token(path)}" for path in cfg.osdi), ".endc",
                 *render_shared(circuit, header=False), *circuit.deck_lines,
                 f".options {options}", ".control", f"option {options}",
                 f"save {signals}", "run", *(ngspice_meas_line(m) for m in circuit.measures),
                 ".endc", ".end"]
        return deck_from_circuit(circuit, "\n".join(lines) + "\n", accuracy=accuracy)

    def parse_output(self, work_dir: Path, deck: Deck) -> SimulationOutput:
        from longhaul.errors import SimulationFailed
        from longhaul.ngspice import parse_measurements

        log = work_dir / f"{deck.edge}.log"
        try:
            text = log.read_text()
        except OSError as e:
            raise SimulationFailed(f"cannot read {log}: {e}", [log]) from None
        return SimulationOutput(parse_measurements(text, deck.names, deck.optional), text)

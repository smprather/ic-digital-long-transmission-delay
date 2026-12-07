"""Transient simulation backend interface for pluggable simulators.

A backend handles deck generation, execution, and output parsing.
The default backend uses ngspice; alternate backends can use other simulators.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from longhaul.config import Config
    from longhaul.catalog import Catalog
    from longhaul.liberty import Thresholds
    from longhaul.model import EndSpec, RouteInputs, WireModel
    from longhaul.ngspice import CancelToken


@dataclass(frozen=True)
class Deck:
    """A generated simulation deck."""
    text: str
    names: tuple[str, ...]  # Measurement names the deck produces
    tran_step_ps: float | None  # The transient step written, in picoseconds
    includes: tuple[Path, ...]  # Files included by the deck
    end: EndSpec | None  # The end structure used


@dataclass(frozen=True)
class SimulationOutput:
    """Parsed output from a transient simulation."""
    values: dict[str, float]  # Measurement name -> value
    log: str  # Simulator log text
    waveforms: dict[str, list[tuple[float, float]]]  # edge -> list of (time, voltage)


class TransientSimBackend(ABC):
    """Abstract base for transient simulation backends.

    A backend generates decks, runs simulations, and parses outputs.
    The route topology and measurement definitions are shared; the backend
    handles simulator-specific syntax, execution, and parsing.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """A short identifier for this backend (e.g., "ngspice", "spectre")."""

    @property
    @abstractmethod
    def identity(self) -> str:
        """A string that uniquely identifies this backend version/configuration.
        
        Used in the technology revision and probe key so that changing the
        backend invalidates cached results.
        """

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
        edge: str,  # "rise" or "fall"
        tstop_s: float | None,
        end: EndSpec | None,
        netlists: Mapping[str, Path] | None,
    ) -> Deck:
        """Generate a simulation deck for the given route and edge."""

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


# The default ngspice backend (current implementation)
# This will be implemented by refactoring the existing probe.py functions
# For now, we define the interface; the actual implementation stays in probe.py
# and uses the ngspice module directly.

def _ngspice_build_deck(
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
) -> Deck:
    """Build an ngspice deck (forward to deck.py)."""
    from longhaul.deck import build_deck as _build_deck
    return _build_deck(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s, end=end, netlists=netlists)


def _ngspice_run_deck(
    deck: Deck,
    work_dir: Path,
    cancel: CancelToken | None,
) -> SimulationOutput:
    """Run an ngspice deck (forward to probe.py internals)."""
    from longhaul.probe import run_with_retry
    
    def make_deck(_tstop):
        return deck
    
    result = run_with_retry(make_deck, work_dir, cancel)
    deck_obj, output = result
    
    # Parse waveforms
    waveforms = {}
    for edge_name in ("rise", "fall"):
        wave_file = work_dir / f"{edge_name}_wave.dat"
        if wave_file.exists():
            rows = []
            for line in wave_file.read_text().splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    rows.append((float(parts[0]), float(parts[2])))  # time, v(out)
            waveforms[edge_name] = rows
    
    return SimulationOutput(
        values=output.values,
        log=output.log,
        waveforms=waveforms,
    )


def _ngspice_parse_output(
    work_dir: Path,
    deck: Deck,
) -> SimulationOutput:
    """Parse ngspice output from a completed run."""
    from longhaul.probe import _parse_output
    return _parse_output(work_dir, deck)
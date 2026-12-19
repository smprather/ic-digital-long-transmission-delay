"""Use cheaper transient probes while retaining the actual aggressor geometry."""

import math
from dataclasses import dataclass, replace

from longhaul.active_deck import (
    CycleTiming,
    _first_problem,
    build_active_circuit,
    cycle_arrivals,
    transition,
)
from longhaul.compute import LOCAL, PREPARATION
from longhaul.deck import (
    QUIET_S,
    AccuracyMode,
)
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.model import end_spec
from longhaul.solve import _aimed_search
from longhaul.stage_seed import StageSeed, stage_seed


def enable_fast_seed(tech) -> None:
    if tech.cfg.scan_start != "liberty":
        raise ConfigError('--fast-seed requires solve.scan_start = "liberty"')
    tech.transient_backend.require_search_accuracy(AccuracyMode.VERY_LOW)
    tech.fast_seed = True


@dataclass(frozen=True)
class SlewProbe:
    n_stages: int
    slew_s: float
    infeasible: str | None

    def worst_tran_s(self):
        return self.slew_s


def slew_deck(tech, route, wire, end, netlists, n, limit_ns, *, pi_per_span):
    # Resolve all crossing times from the full two-cycle stimulus. Mesh landmarks
    # still include staggered repeater positions and the configured shield taps.
    cfg = replace(tech.cfg, pi_per_span=pi_per_span)
    circuit = build_active_circuit(cfg, tech.pvt, tech.th, tech.catalog, route, wire,
                                   n, end, netlists=netlists, max_tran_ns=limit_ns)
    measures = tuple(m for m in circuit.measures if m.kind == "when")
    names = tuple(m.name for m in measures)
    circuit = replace(circuit, edge=f"n{n}", measures=measures, names=names, optional=names,
                      waveform=(), header=(), include_notes=(), model_note="",
                      nodeset_note=(), tran_note=(), measure_notes=())
    backend = tech.transient_backend
    deck = backend.build_search_deck(cfg, circuit, max_tran_ns=limit_ns,
                                     accuracy=AccuracyMode.VERY_LOW)
    if deck.accuracy != AccuracyMode.VERY_LOW:
        raise ConfigError(f"{backend.name} did not apply very_low search accuracy")
    return deck


class FastStageSeed:
    def __init__(self, tech, directory, *, preserve_mesh=False, cancel=None, ledger=None, batch=2):
        self.tech = tech
        self.directory = directory
        self.pi_per_span = tech.cfg.pi_per_span if preserve_mesh else min(2, tech.cfg.pi_per_span)
        self.cancel = cancel
        self.ledger = ledger
        self.width = min(batch, 2, tech.cfg.probe_window)
        self.probes = []
        self.fallback = None

    def __call__(self, cell, wire, route, limit_ns, max_stages):
        tech = self.tech
        backend = tech.transient_backend
        backend.require_search_accuracy(AccuracyMode.VERY_LOW)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            reduced = replace(route, decap_count=0, decap_neighbors=False)
            end = end_spec(tech.cfg, tech.catalog, reduced)
            with tech.client().slot(PREPARATION, self.cancel):
                try:
                    netlists = tech.cell_netlists(tech.cells_for(reduced, end),
                                                  cancel=self.cancel, ideal_cell=True)
                except ConfigError as error:
                    self.fallback = str(error)
                    logger("solve").info("using the Liberty seed after coarse cell preparation: %s",
                                         self.fallback)
                    return None
            timing = CycleTiming(QUIET_S, route.sides.period_ns * 1e-9)

            def seed_probe(tech, _route, n, cancel, *, ledger=None, **_kwargs):
                deck = slew_deck(tech, reduced, wire, end, netlists, n, limit_ns,
                                 pi_per_span=self.pi_per_span)
                with tech.client().slot(LOCAL, cancel):
                    if ledger is not None:
                        ledger.admit_search_probe()
                    self.probes.append(n)
                    runs = None
                    try:
                        output = backend.run_deck(deck, self.directory, cancel)
                        runs = output.runs
                    finally:
                        if ledger is not None:
                            ledger.finish_search_probe(runs)
                values = output.values
                arrivals = cycle_arrivals(deck.measures)
                problem = _first_problem(values, timing, n, restorer=False,
                                         arrivals=arrivals)
                if problem is not None:
                    return SlewProbe(n, math.inf, problem)
                worst = max(transition(values, edge, k, arrivals)
                            for edge in ("rise", "fall") for k in range(1, n + 1))
                return SlewProbe(n, worst / deck.derate, None)

            initial = stage_seed(cell, wire, route, limit_ns, max_stages)
            status, chosen, error, _logs = _aimed_search(
                tech, route, initial.n, limit_ns * 1e-9, limit_ns, max_stages,
                self.width, self.cancel, seed_probe, self.ledger, {}, {},
                lambda *_: None, None, None,
            )
            if status == "met":
                n = chosen.n_stages
                return StageSeed(n, None, None, f"starting at N={n}: coarse transient seed")
            if status == "cancelled":
                return None
            self.fallback = error or status
        except Cancelled:
            return None
        except (OSError, SimulationFailed) as error:
            self.fallback = str(error)
        logger("solve").info("using the Liberty seed after coarse search: %s", self.fallback)
        return None

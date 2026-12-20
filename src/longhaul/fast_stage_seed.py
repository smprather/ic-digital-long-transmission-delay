"""Use cheaper transient probes while retaining the actual aggressor geometry."""

import hashlib
import json
import math
import os
import re
import shutil
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from longhaul.active_deck import (
    CycleTiming,
    _first_problem,
    build_active_circuit,
    cycle_arrivals,
    transition,
)
from longhaul.compute import PREPARATION
from longhaul.deck import (
    QUIET_S,
    AccuracyMode,
)
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import LocalExecutor, ProbeExecutor, ProbeJob
from longhaul.logging_setup import logger
from longhaul.model import end_spec
from longhaul.solve import _aimed_search
from longhaul.stage_seed import StageSeed, stage_seed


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
    # Only the crossings `_first_problem` and `transition` read: the IR-window
    # crossings would put every IR node into each coarse probe's output.
    measures = tuple(m for m in circuit.measures
                     if m.kind == "when" and _SEED_CROSSING.fullmatch(m.name))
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


_SEED_CROSSING = re.compile(r"a_(rise|fall)|(lo|hi|at)\d+_(rise|fall)|pre\d+")
# Bump when the stored seed values change meaning.
SEED_CACHE_VERSION = 1


def seed_key(tech, deck, args) -> str:
    """The coarse probe's identity: the compiled deck, the technology
    revision and the simulator (with the options it will be run with)."""
    backend = tech.transient_backend
    parts = {"version": SEED_CACHE_VERSION, "deck": deck.text,
             "revision": getattr(tech, "revision", None),
             "backend": backend.identity,
             "simulator": getattr(backend, "simulator_identity", ""),
             "args": list(args)}
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _read_seed(path: Path) -> dict[str, float] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    values = data.get("values") if isinstance(data, dict) else None
    if not isinstance(values, dict) or not all(
            isinstance(v, int | float) and not isinstance(v, bool) for v in values.values()):
        return None
    return {str(k): float(v) for k, v in values.items()}


def _write_seed(path: Path, values) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    staging.write_text(json.dumps({"values": dict(values)}, sort_keys=True))
    os.replace(staging, path)


class FastStageSeed:
    """The coarse transient seed for one solve.

    Its probes run through the study's executor (the farm when configured),
    their scalar crossings are cached under `cache/seed-probes/` so an
    identical seed costs no launch, and the scratch directory is removed
    unless a probe failed (then its logs stay for the report).
    """

    def __init__(self, tech, directory, *, preserve_mesh=False, cancel=None, ledger=None, batch=2,
                 executor: ProbeExecutor | None = None, progress=None):
        self.tech = tech
        self.directory = directory
        if executor is None:
            client_of = getattr(tech, "client", None)
            executor = LocalExecutor(tech.transient_backend,
                                     client=client_of() if client_of is not None else None)
        self.executor = executor
        self.progress = progress
        self.cached = 0
        self.keep_directory = False
        self.pi_per_span = tech.cfg.pi_per_span if preserve_mesh else min(2, tech.cfg.pi_per_span)
        self.cancel = cancel
        self.ledger = ledger
        self.width = min(batch, 2, tech.cfg.probe_window)
        self.probes = []
        self.fallback = None

    def __call__(self, cell, wire, route, limit_ns, max_stages):
        tech = self.tech
        backend = tech.transient_backend
        try:
            try:
                backend.require_search_accuracy(AccuracyMode.VERY_LOW)
                return self._search(cell, wire, route, limit_ns, max_stages)
            except ConfigError as error:
                self.fallback = str(error)
                logger("solve").info("using the Liberty seed after coarse search: %s",
                                     self.fallback)
                return None
        finally:
            if self.keep_directory:
                logger("solve").info("coarse seed logs kept in %s", self.directory)
            else:
                shutil.rmtree(self.directory, ignore_errors=True)

    def _search(self, cell, wire, route, limit_ns, max_stages):
        tech = self.tech
        backend = tech.transient_backend
        cache = tech.cache_dir / "seed-probes"
        attached = tuple(Path(directory) / "seed-probes"
                         for directory in getattr(tech, "cache_from", ()))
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
                args = backend.args_for_deck(deck)
                key = seed_key(tech, deck, args)
                path = cache / f"{key}.json"
                values = _read_seed(path)
                if values is None:
                    for other in attached:
                        values = _read_seed(other / f"{key}.json")
                        if values is not None:
                            break
                if values is not None:
                    if ledger is not None:
                        ledger.hit()
                    self.cached += 1
                else:
                    values = self._run(deck, key, args, n, ledger, cancel)
                    _write_seed(path, values)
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
            # A failed probe's logs explain the fallback: keep them.
            self.keep_directory = status == "failed"
            self.fallback = error or status
        except Cancelled:
            return None
        except (OSError, SimulationFailed) as error:
            self.keep_directory = True
            self.fallback = str(error)
        logger("solve").info("using the Liberty seed after coarse search: %s", self.fallback)
        return None

    def _run(self, deck, key, args, n, ledger, cancel) -> dict[str, float]:
        """Run one coarse deck through the executor, recording its launch and
        runs on the ledger."""
        backend = self.tech.transient_backend
        if ledger is not None:
            ledger.admit_search_probe()
        self.probes.append(n)
        work_dir = self.directory / f"n{n}-{key[:12]}"
        work_dir.mkdir(parents=True, exist_ok=True)
        job = ProbeJob(key=f"seed-{key}", make_deck=lambda _edge, _tstop: deck, retries=0,
                       decks=(deck.edge,), backend_identity=backend.identity,
                       simulator_identity=getattr(backend, "simulator_identity", ""),
                       simulator_args=tuple(args))
        runs = None
        try:
            outcome = self.executor.run_probe(job, work_dir, progress=self.progress,
                                              cancel=cancel)
            output = outcome.edges[deck.edge].output
            runs = output.runs
        finally:
            if ledger is not None:
                ledger.finish_search_probe(runs)
        return dict(output.values)

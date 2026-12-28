"""The coarse pass: a W-ary stage search at the backend's `very_low` accuracy."""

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
from longhaul.cache import _digest, deck_key_inputs
from longhaul.compute import PREPARATION
from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN
from longhaul.deck import (
    QUIET_S,
    AccuracyMode,
)
from longhaul.drive import measure_drive_ohms
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import LocalExecutor, ProbeExecutor, ProbeJob
from longhaul.logging_setup import logger
from longhaul.model import end_spec
from longhaul.solve import _wary_search


@dataclass(frozen=True)
class SlewProbe:
    n_stages: int
    slew_s: float
    infeasible: str | None
    # Worst stage transition among the stages whose crossings both exist, even
    # when the probe is infeasible; None when no stage settled partially.
    partial_slew_s: float | None = None

    def worst_tran_s(self):
        return self.slew_s


@dataclass(frozen=True)
class CoarsePlan:
    """What the coarse pass hands to the configured solve.

    `start_n` starts the aimed configured search. Otherwise `verify` names the
    configured counts to verify before deciding cannot_meet (path
    `coarse_cannot_meet`); `all_infeasible` says the coarse pass saw no
    feasible count, so any feasible verified count disagrees and falls back to
    the full configured search. `fastest_stage_s` says nothing needs searching:
    one stage with `stage_um` of wire already takes too long for the limit.
    """
    start_n: int | None = None
    verify: tuple[int, ...] = ()
    all_infeasible: bool = False
    fastest_stage_s: float | None = None
    stage_um: float | None = None


# A limit this many times the cell's own `ln 9 * R * Cin` is never impossible
# enough to be worth asking about.
_ASK_ONE_STAGE = 10.0
# How far over the limit one minimal stage must be before the search is skipped:
# wide, so that only a plainly impossible limit is answered this way.
_ONE_STAGE_MARGIN = 2.0
_STEP_CELLS = 4.0  # the check's step: a third of the cell's `ln 9 * R * Cin`


def slew_deck(tech, route, wire, end, netlists, n, limit_ns, *,
              mesh_pieces: int | None = 2, executor=None, progress=None, cancel=None,
              step_ns: float | None = None):
    # Resolve all crossing times from the full two-cycle stimulus. Mesh landmarks
    # still include staggered repeater positions and the configured shield taps.
    cfg = (tech.cfg if mesh_pieces is None else
           replace(tech.cfg, mesh_pieces=int(mesh_pieces), accurate_mesh=False))
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    drive_ohms = measure_drive_ohms(tech, cell, cancel=cancel,
                                    executor=executor, progress=progress)
    circuit = build_active_circuit(cfg, tech.pvt, tech.th, tech.catalog, route, wire,
                                   n, end, netlists=netlists, max_tran_ns=limit_ns,
                                   drive_ohms=drive_ohms)
    # Only the crossings `_first_problem` and `transition` read: the IR-window
    # crossings would put every IR node into each coarse probe's output.
    measures = tuple(m for m in circuit.measures
                     if m.kind == "when" and _SEED_CROSSING.fullmatch(m.name))
    names = tuple(m.name for m in measures)
    circuit = replace(circuit, edge=f"n{n}", measures=measures, names=names, optional=names,
                      waveform=(), header=(), include_notes=(), model_note="",
                      nodeset_note=(), tran_note=(), measure_notes=())
    backend = tech.transient_backend
    # The stimulus above follows the limit; `step_ns` only sizes the time step.
    deck = backend.build_search_deck(cfg, circuit, max_tran_ns=step_ns or limit_ns,
                                     accuracy=AccuracyMode.VERY_LOW)
    if deck.accuracy != AccuracyMode.VERY_LOW:
        raise ConfigError(f"{backend.name} did not apply very_low search accuracy")
    return deck


_SEED_CROSSING = re.compile(r"a_(rise|fall)|(lo|hi|at)\d+_(rise|fall)|pre\d+")
# Bump when the stored seed values change meaning.
SEED_CACHE_VERSION = 2  # canonical deck and content hashes of all referenced files


def seed_key(tech, deck, args) -> str:
    """The coarse probe's identity: the compiled deck, the technology
    revision and the simulator (with the options it will be run with)."""
    backend = tech.transient_backend
    inputs, files = deck_key_inputs(tech, deck)
    parts = {"version": SEED_CACHE_VERSION, "deck": inputs, "files": files,
             "revision": getattr(tech, "revision", None),
             "backend": backend.identity,
             "simulator": getattr(backend, "simulator_identity", ""),
             "args": list(args)}
    return _digest(parts)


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


def _partial_worst_s(values, deck, n: int) -> float | None:
    """Worst transition among stages with both slew-band crossings present."""
    arrivals = cycle_arrivals(deck.measures)
    worst = None
    for edge in ("rise", "fall"):
        for k in range(1, n + 1):
            lo = values.get(f"lo{k}_{edge}")
            hi = values.get(f"hi{k}_{edge}")
            if lo is None or hi is None:
                continue
            try:
                delta = transition(values, edge, k, arrivals)
            except (KeyError, IndexError):
                delta = abs(hi - lo)
            value = delta if delta > 0 else abs(hi - lo)
            if not math.isfinite(value) or value <= 0:
                continue
            worst = value if worst is None else max(worst, value)
    return None if worst is None else worst / deck.derate


def cannot_meet_verify(done: dict[int, SlewProbe],
                       max_stages: int) -> tuple[tuple[int, ...], bool]:
    """The configured counts to verify after a coarse cannot-meet.

    Returns (counts, all_infeasible). With feasible coarse counts but none
    passing, verify the feasible count with the smallest worst transition and
    max_stages. With no feasible coarse count, verify max_stages and the
    infeasible count with the smallest partial worst transition (max_stages
    alone when none settled partially).
    """
    feasible = [(n, probe) for n, probe in done.items()
                if probe.infeasible is None]
    if feasible:
        best = min(feasible, key=lambda item: (item[1].worst_tran_s(), item[0]))[0]
        return tuple(sorted({best, max_stages})), False
    best_partial = None
    best_partial_s = None
    for n, probe in done.items():
        if probe.infeasible is None:
            continue
        value = probe.partial_slew_s
        if value is None:
            worst = probe.worst_tran_s()
            if math.isfinite(worst):
                value = worst
        if value is None or not math.isfinite(value):
            continue
        if (best_partial_s is None or value < best_partial_s
                or (value == best_partial_s
                    and (best_partial is None or n < best_partial))):
            best_partial_s, best_partial = value, n
    counts = {max_stages}
    if best_partial is not None:
        counts.add(best_partial)
    return tuple(sorted(counts)), True


class FastStageSeed:
    """The coarse pass for one solve: a W-ary search at `very_low` accuracy.

    Its probes run through the study's executor (the farm when configured),
    their scalar crossings are cached under `cache/seed-probes/` so an
    identical coarse probe costs no launch, and the scratch directory is
    removed unless a probe failed (then its logs stay for the report).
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
        self.mesh_pieces = None if preserve_mesh else 2
        self.tran_worst_s: dict[int, float] = {}
        self.cancel = cancel
        self.ledger = ledger
        self.slots = max(1, int(batch))
        self.width = max(self.slots, int(getattr(tech.cfg, "probe_window", 2)))
        self.probes = []
        self.fallback = None
        self.warnings: list[str] = []

    def _unavailable(self, message: str) -> None:
        self.fallback = message
        logger("solve").info(
            "coarse search unavailable; searching at configured accuracy: %s", message)

    def __call__(self, cell, wire, route, limit_ns, max_stages):
        tech = self.tech
        backend = tech.transient_backend
        try:
            try:
                backend.require_search_accuracy(AccuracyMode.VERY_LOW)
            except ConfigError as error:
                self._unavailable(str(error))
                return None
            return self._search(cell, wire, route, limit_ns, max_stages)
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
                    self._unavailable(str(error))
                    return None
            timing = CycleTiming(QUIET_S, route.sides.period_ns * 1e-9)

            def seed_probe(tech, _route, n, cancel, *, ledger=None,
                           stage_route=None, step_ns=None, **_kwargs):
                deck = slew_deck(tech, stage_route or reduced, wire, end, netlists, n,
                                 limit_ns, mesh_pieces=self.mesh_pieces,
                                 executor=self.executor, progress=self.progress,
                                 cancel=cancel, step_ns=step_ns)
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
                    probe = SlewProbe(n, math.inf, problem,
                                      _partial_worst_s(values, deck, n))
                else:
                    worst = max(transition(values, edge, k, arrivals)
                                for edge in ("rise", "fall") for k in range(1, n + 1))
                    probe = SlewProbe(n, worst / deck.derate, None)
                measured = (probe.slew_s if math.isfinite(probe.slew_s)
                            else probe.partial_slew_s)
                if (stage_route is None and measured is not None
                        and math.isfinite(measured) and measured > 0):
                    self.tran_worst_s[n] = measured
                return probe

            impossible = self._one_stage_over(
                cell, reduced, limit_ns, max_stages, seed_probe)
            if impossible is not None:
                return impossible

            def heard(n, probe):
                self._say(f"N={n}: infeasible" if probe.infeasible is not None
                          else f"N={n}: worst {probe.slew_s * 1e9:.3f} ns")

            done, failures = {}, {}
            status, chosen, error, _logs = _wary_search(
                tech, route, limit_ns * 1e-9, limit_ns, max_stages, self.width,
                self.cancel, seed_probe, self.ledger, done, failures,
                lambda *_: None, heard, self._say,
                on_warning=self.warnings.append, slots=self.slots,
            )
            if status == "met":
                return CoarsePlan(start_n=chosen.n_stages)
            if status == "cancelled":
                return None
            if status == "cannot_meet":
                verify, all_infeasible = cannot_meet_verify(done, max_stages)
                self.fallback = "cannot_meet"
                return CoarsePlan(verify=verify, all_infeasible=all_infeasible)
            # A failed probe's logs explain the fallback: keep them.
            self.keep_directory = status == "failed"
            self._unavailable(error or status)
        except Cancelled:
            return None
        except (OSError, SimulationFailed) as error:
            self.keep_directory = True
            self._unavailable(str(error))
        return None

    def _say(self, message: str) -> None:
        if self.progress is not None:
            self.progress(f"coarse search: {message}")

    def _one_stage_over(self, cell, route, limit_ns, max_stages,
                        seed_probe) -> CoarsePlan | None:
        """A plan that skips the search when no stage count can meet the limit.

        One stage with the shortest wire `max_stages` allows is the fastest stage
        any count can have. Every count pays for its own long simulations, so a
        limit far below that stage is answered by this one.
        """
        ohms = measure_drive_ohms(self.tech, cell, cancel=self.cancel,
                                  executor=self.executor, progress=self.progress)
        cell_ns = math.log(9) * ohms * cell.input_cap_f * 1e9
        if limit_ns >= _ASK_ONE_STAGE * cell_ns:
            return None
        stage_um = route.length_um / max_stages
        try:
            # A step sized by the cell, not by the limit: a stage is never much
            # faster than its cell, and a tiny limit would mean a huge deck.
            probe = seed_probe(self.tech, route, 1, self.cancel, ledger=self.ledger,
                               stage_route=replace(route, length_um=stage_um),
                               step_ns=max(limit_ns, _STEP_CELLS * cell_ns))
        except SimulationFailed as error:
            logger("solve").info("one-stage check failed; searching: %s", error)
            return None
        if probe.infeasible is not None or probe.slew_s <= _ONE_STAGE_MARGIN * limit_ns * 1e-9:
            return None
        return CoarsePlan(fastest_stage_s=probe.slew_s, stage_um=stage_um)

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
                       decks=(deck.edge,),
                       backend_identity=backend.identity_for_args(args),
                       simulator_identity=getattr(backend, "simulator_identity", ""),
                       simulator_args=tuple(args),
                       deck_timeout_min=float(getattr(
                           self.tech.cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)))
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

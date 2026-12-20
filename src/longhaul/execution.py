"""Where an admitted probe's edge decks run: the executor seam.

The probe coordinator keeps cache lookup, in-flight key deduplication,
measurement validation and result publication. An executor only runs
the cycle deck of one admitted probe, so a site can plug in a farm without
committing its queue, resource or filesystem settings to the rest of Longhaul.
"""

from __future__ import annotations

import contextvars
import inspect
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from longhaul.compute import LOCAL
from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN
from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.transient import SimulationOutput, TransientSimBackend

if TYPE_CHECKING:
    from longhaul.compute import ComputeClient
    from longhaul.config import LsfSettings
    from longhaul.tech import Tech

# How many times a deck is rebuilt with a longer stop time before it gives up.
DEFAULT_RETRIES = 6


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
class ProbeJob:
    """One admitted probe's simulation work, handed to an executor."""

    key: str
    # edge, stop time (None = the deck's own estimate) -> deck
    make_deck: Callable[[str, float | None], Deck]
    retries: int | None = None  # None: the executor's own default
    decks: tuple[str, ...] = ("cycle",)
    backend_identity: str = ""
    simulator_identity: str = ""
    simulator_args: tuple[str, ...] = ()
    timeout_s: float | None = None  # None: the executor's configured deadline
    # Per-deck simulator timeout in minutes (spice.deck_timeout_min; 0 = none).
    # None leaves the backend/executor default.
    deck_timeout_min: float | None = None

    def retry_count(self, default: int = DEFAULT_RETRIES) -> int:
        return default if self.retries is None else self.retries


@dataclass(frozen=True)
class EdgeOutcome:
    """The deck that finally ran for one edge, and what it measured."""

    deck: Deck
    output: SimulationOutput


@dataclass(frozen=True)
class FarmStats:
    """Scheduler provenance for one probe, kept out of the numerical result."""

    job_id: str
    submit_name: str
    queue_wait_s: float
    runtime_s: float
    transfer_s: float
    host: str = ""

    def text(self) -> str:
        where = f" on {self.host}" if self.host else ""
        return (f"job {self.job_id}{where}: queue {self.queue_wait_s:.3g} s, "
                f"run {self.runtime_s:.3g} s, transfer {self.transfer_s:.3g} s")


@dataclass(frozen=True)
class ProbeOutcome:
    edges: Mapping[str, EdgeOutcome]
    farm: FarmStats | None = None


class EdgeFailure(SimulationFailed):
    """One edge's deck failed; the probe quarantines its staging directory."""

    def __init__(self, edge: str, error: SimulationFailed) -> None:
        super().__init__(str(error), error.log_paths)
        self.edge = edge
        self.error = error


class ProbeExecutor(Protocol):
    """Runs the edge decks of one admitted probe."""

    def run_probe(self, job: ProbeJob, work_dir: Path, *,
                  progress: Callable[[str], None] | None = None,
                  cancel: CancelToken | None = None) -> ProbeOutcome: ...

    def close(self) -> None: ...


class LocalExecutor:
    """Run the probe's decks in this process, exactly as Longhaul always has."""

    def __init__(self, backend: TransientSimBackend, retries: int = 6,
                 client: ComputeClient | None = None) -> None:
        self.backend = backend
        self.retries = retries
        self.client = client

    def run_probe(self, job: ProbeJob, work_dir: Path, *,
                  progress: Callable[[str], None] | None = None,
                  cancel: CancelToken | None = None) -> ProbeOutcome:
        raise_if_cancelled(cancel)

        def run(edge: str):
            # One local slot per edge deck, held across its stop-time
            # retries; with no client the deck simply runs.
            slot = self.client.slot(LOCAL, cancel) if self.client is not None else nullcontext()
            with slot:
                extra = {}
                if (job.deck_timeout_min is not None
                        and _accepts_keyword(self.backend.run_with_retry,
                                             "deck_timeout_min")):
                    extra["deck_timeout_min"] = job.deck_timeout_min
                return self.backend.run_with_retry(
                    lambda tstop_s: job.make_deck(edge, tstop_s), work_dir, cancel,
                    retries=job.retry_count(self.retries), **extra)

        outcomes: dict[str, EdgeOutcome] = {}
        errors: dict[str, SimulationFailed] = {}
        with ThreadPoolExecutor(max_workers=len(job.decks)) as pool:
            futures = {edge: pool.submit(contextvars.copy_context().run, run, edge)
                       for edge in job.decks}
        # The pool context waited for both futures.
        for edge, future in futures.items():
            try:
                deck, output = future.result()
            except SimulationFailed as error:
                errors[edge] = error
            else:
                outcomes[edge] = EdgeOutcome(deck, output)
        if errors:
            if (cancel is not None and cancel.cancelled) or any(
                    isinstance(error, Cancelled) for error in errors.values()):
                raise Cancelled("cancelled")
            edge, error = next(iter(errors.items()))  # the first deck's, when both failed
            raise EdgeFailure(edge, error)
        return ProbeOutcome(outcomes)

    def close(self) -> None:
        pass


def _lsf_executor(settings: LsfSettings, tech: Tech,
                  explain_pending: bool = False, scheduler=None) -> ProbeExecutor:
    from longhaul.lsf import LsfExecutor

    client_of = getattr(tech, "client", None)
    # Farm jobs always stage under this tech's run's own farm directory.
    work_dir = getattr(tech, "farm_dir", None)
    sim_args = tuple(getattr(tech.transient_backend, "simulator_args", ())) or tuple(
        getattr(tech.cfg, "simulator_args", ()))
    deck_timeout = getattr(tech.cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)
    extra = {"scheduler": scheduler} if scheduler is not None else {}
    return LsfExecutor(settings, simulator_id=tech.transient_backend.simulator_identity,
                       backend_identity=tech.transient_backend.identity,
                       simulator_args=sim_args,
                       deck_timeout_min=deck_timeout,
                       explain_pending=explain_pending, work_dir=work_dir,
                       client=client_of() if client_of is not None else None,
                       **extra)


def _pilot_executor(settings: LsfSettings, tech: Tech) -> ProbeExecutor:
    from longhaul.pilot import PilotExecutor, PilotPool
    from longhaul.run_dir import current_run_paths

    work_dir = getattr(tech, "farm_dir", None)
    if work_dir is None:
        work_dir = current_run_paths().farm_dir
    pool = getattr(tech, "pilot_pool", None)
    owned = pool is None or not isinstance(pool, PilotPool) or pool.closed
    if owned:
        pool = PilotPool(settings, work_dir)
        try:
            tech.pilot_pool = pool
        except Exception as error:  # noqa: BLE001 - stand-in tech may refuse it
            logger("lsf").debug("could not attach pilot pool to tech: %s", error)
    client_of = getattr(tech, "client", None)
    sim_args = tuple(getattr(tech.transient_backend, "simulator_args", ())) or tuple(
        getattr(tech.cfg, "simulator_args", ()))
    deck_timeout = getattr(tech.cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)
    return PilotExecutor(
        settings, pool,
        simulator_id=tech.transient_backend.simulator_identity,
        backend_identity=tech.transient_backend.identity,
        simulator_args=sim_args, deck_timeout_min=deck_timeout,
        client=client_of() if client_of is not None else None,
        owns_pool=owned, owner_tech=tech if owned else None)


def farm_max_jobs(tech: Tech) -> int | None:
    """The farm cap on pending plus running jobs, or None when local.

    In the GUI this is the window's total, split between the running studies;
    in the CLI it caps the one study."""
    settings = getattr(tech.cfg, "execution_lsf", None)
    if settings is None or not settings.enabled:
        return None
    return settings.max_jobs


def simulation_slots(tech: Tech, executor: ProbeExecutor | None = None) -> int:
    """The simulation slots a study may use: farm cap on LSF, else local slots."""
    if executor is not None:
        cap = getattr(executor, "max_jobs", None)
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
            return cap
    cap = farm_max_jobs(tech)
    if cap is not None:
        return max(1, int(cap))
    local = getattr(getattr(tech, "cfg", None), "local_max_jobs", 0) or 0
    if isinstance(local, int) and not isinstance(local, bool) and local > 0:
        return local
    return max(1, int(getattr(tech, "workers", 1) or 1))


def simulation_client(tech):
    """The run's ComputeClient (its active-simulation source), or None."""
    client_of = getattr(tech, "client", None)
    if not callable(client_of):
        return None
    try:
        return client_of()
    except (AttributeError, TypeError):
        return None


def run_executor(tech: Tech) -> ProbeExecutor | None:
    """The executor a Solve, Sweep, Optimize or calibrate run selects.

    None leaves the work local. When ``[execution.lsf]`` is enabled this is
    the shared pilot executor (``pilot_idle_min > 0``) or the one-job-per-
    simulation LSF executor (``pilot_idle_min = 0``).
    """
    settings = getattr(tech.cfg, "execution_lsf", None)
    if settings is None or not settings.enabled:
        return None
    if getattr(settings, "pilot_idle_min", 10.0) > 0:
        return _pilot_executor(settings, tech)
    return _lsf_executor(settings, tech)


# Backwards-compatible name for callers that predate Solve using the farm.
study_executor = run_executor

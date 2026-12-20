"""A window-wide compute budget: who may run how much, at what priority.

Three pools (local simulators, farm jobs, preparation) with capacities;
`None` is unlimited. Every run holds one `ComputeClient` and takes a slot
through it for each unit of work. An interactive client (the GUI's Solve)
can exceed the automatic capacity. With an explicit local limit it waits
for a slot and has priority over studies. A study client waits while its
pool is full; when a slot frees, the waiting study holding the fewest
slots in that pool gets it first (ties: the longest-waiting request), so
studies converge to an equal split while remaining work-conserving.
Entering a slot also sets the thread's child nice level to the client's.
"""

import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass

from longhaul.errors import Cancelled
from longhaul.logging_setup import logger
from longhaul.ngspice import CancelToken, child_nice

LOCAL, FARM, PREPARATION = "local", "farm", "preparation"
DEFAULT_NICE = 10
_POOLS = (LOCAL, FARM, PREPARATION)
_POLL_S = 0.05


@dataclass(eq=False)
class _Waiter:
    seq: int
    client: ComputeClient


class ComputeClient:
    """One run's draw on a `ComputeBudget`: its slots and its nice level."""

    def __init__(self, budget: ComputeBudget, name: str, interactive: bool,
                 nice: int) -> None:
        self._budget = budget
        self.name = name
        self.interactive = interactive
        self.nice = nice
        self._held: dict[str, int] = {}
        self._tokens: dict[str, set[object]] = {pool: set() for pool in _POOLS}
        self._closed = False
        self._listeners: list[Callable[[int], None]] = []

    @contextmanager
    def slot(self, pool: str,
             cancel: CancelToken | None = None) -> Generator[None]:
        """Take one slot in `pool` for the block and release it on exit.

        A client waiting for a slot raises `Cancelled` if its token fires.
        The block runs with this thread's child nice level set to the client's.
        """
        token = self._acquire(pool, cancel)
        with child_nice(self.nice):
            try:
                yield
            finally:
                self._release(pool, token)

    def held(self, pool: str) -> int:
        """How many slots in `pool` this client currently holds."""
        with self._budget._condition:
            return self._held.get(pool, 0)

    def active_simulations(self) -> int:
        """Simulator slots this client currently holds (local + farm)."""
        with self._budget._condition:
            return self._simulations_locked()

    def _simulations_locked(self) -> int:
        return self._held.get(LOCAL, 0) + self._held.get(FARM, 0)

    def add_listener(self, callback: Callable[[int], None]) -> None:
        """Call `callback(active)` whenever this client's active simulations change."""
        with self._budget._condition:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[int], None]) -> None:
        with self._budget._condition:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _notify_simulations_locked(self) -> None:
        active = self._simulations_locked()
        for callback in tuple(self._listeners):
            callback(active)

    def close(self) -> None:
        """Release every slot still held, warning about the leak. Idempotent."""
        budget = self._budget
        with budget._condition:
            if self._closed:
                return
            self._closed = True
            leaked = []
            for pool in _POOLS:
                count = self._held.get(pool, 0)
                if count:
                    leaked.append(f"{pool}={count}")
                    budget._in_use[pool] -= count
                    self._held[pool] = 0
                    self._tokens[pool].clear()
                budget._waiters[pool] = [w for w in budget._waiters[pool]
                                         if w.client is not self]
            budget._condition.notify_all()
            if leaked:
                self._notify_simulations_locked()
        if leaked:
            logger("compute").warning(
                "compute client %r closed with slots still held (%s); releasing them",
                self.name, ", ".join(leaked))

    def _acquire(self, pool: str, cancel: CancelToken | None) -> object:
        budget = self._budget
        with budget._condition:
            if self._closed:
                raise RuntimeError(f"compute client {self.name!r} is closed")
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            if self._limit_locked(pool) is None:
                return self._grant_locked(pool)
            waiter = _Waiter(budget._next_seq_locked(), self)
            budget._waiters[pool].append(waiter)
            try:
                while True:
                    if cancel is not None and cancel.cancelled:
                        raise Cancelled("cancelled")
                    if self._closed:
                        raise RuntimeError(f"compute client {self.name!r} is closed")
                    capacity = self._limit_locked(pool)
                    if capacity is None or (
                        budget._in_use[pool] < capacity and budget._first_waiter(pool) is waiter
                    ):
                        budget._waiters[pool].remove(waiter)
                        return self._grant_locked(pool)
                    budget._condition.wait(timeout=_POLL_S)
            finally:
                waiting = budget._waiters[pool]
                if waiter in waiting:
                    waiting.remove(waiter)
                    budget._condition.notify_all()

    def _limit_locked(self, pool: str) -> int | None:
        if self.interactive and (pool != LOCAL or not self._budget._hard_local):
            return None
        return self._budget._capacities[pool]

    def _grant_locked(self, pool: str) -> object:
        token = object()
        self._tokens[pool].add(token)
        self._held[pool] = self._held.get(pool, 0) + 1
        self._budget._in_use[pool] += 1
        if pool in (LOCAL, FARM):
            self._notify_simulations_locked()
        return token

    def _release(self, pool: str, token: object) -> None:
        budget = self._budget
        with budget._condition:
            if token not in self._tokens[pool]:
                return  # already released by close()
            self._tokens[pool].remove(token)
            self._held[pool] -= 1
            budget._in_use[pool] -= 1
            budget._condition.notify_all()
            if pool in (LOCAL, FARM):
                self._notify_simulations_locked()


class ComputeBudget:
    """The three pools and the grant rule, under one condition variable."""

    def __init__(self, *, local: int | None = None, farm: int | None = None,
                 preparation: int | None = None,
                 study_nice: int | None = None, hard_local: bool = False) -> None:
        self._capacities = {LOCAL: local, FARM: farm, PREPARATION: preparation}
        self._hard_local = hard_local
        self._study_nice = study_nice
        self._condition = threading.Condition()
        self._in_use = {pool: 0 for pool in _POOLS}
        self._waiters: dict[str, list[_Waiter]] = {pool: [] for pool in _POOLS}
        self._seq = 0
        self._default_client: ComputeClient | None = None

    def client(self, name: str, *, interactive: bool) -> ComputeClient:
        """A new client of this budget, named `name`."""
        nice = (DEFAULT_NICE if interactive or self._study_nice is None
                else self._study_nice)
        return ComputeClient(self, name, interactive, nice)

    @property
    def default_client(self) -> ComputeClient:
        """The one shared non-interactive client, created on first use."""
        with self._condition:
            if self._default_client is None:
                self._default_client = self.client("default", interactive=False)
            return self._default_client

    def capacity(self, pool: str) -> int | None:
        """The pool's capacity, or None when unlimited."""
        with self._condition:
            return self._capacities[pool]

    def set_launch_limits(self, *, local: int, farm: int | None, hard_local: bool) -> None:
        """Update admissions while preserving existing clients and their slots.

        When LSF is disabled, existing farm studies retain their shared cap.
        """
        with self._condition:
            self._capacities[LOCAL] = local
            if farm is not None:
                self._capacities[FARM] = farm
            self._hard_local = hard_local
            self._condition.notify_all()

    def in_use(self, pool: str) -> int:
        """Slots currently held in `pool`, across every client."""
        with self._condition:
            return self._in_use[pool]

    def _next_seq_locked(self) -> int:
        self._seq += 1
        return self._seq

    def _first_waiter(self, pool: str) -> _Waiter:
        return min(self._waiters[pool],
                   key=lambda waiter: (not waiter.client.interactive,
                                       waiter.client._held.get(pool, 0), waiter.seq))


def window_budget(workers: int, max_jobs: int | None, *, local_max_jobs: int = 0) -> ComputeBudget:
    """The GUI window's budget, with an optional hard local simulator limit."""
    return ComputeBudget(local=local_max_jobs or workers, farm=max_jobs,
                         hard_local=bool(local_max_jobs),
                         preparation=max(1, workers // 2), study_nice=19)

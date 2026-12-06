"""The one active GUI job: its ID, mode and cancel token, and who owns the busy state."""

import itertools
from dataclasses import dataclass, field

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from longhaul.ngspice import CancelToken, raise_if_cancelled

SOLVE, SWEEP, OPTIMIZE = "solve", "sweep", "optimize"
# An interactive solve is a preview: it yields the slot to whatever asks next.
# A study owns the slot until its worker has exited.
INTERRUPTIBLE = frozenset({SOLVE})


@dataclass(eq=False)
class Job:
    """One unit of GUI work. Acquisition, cancellation and release all name its ID,
    so a late signal from a finished or superseded job cannot touch the next one."""

    id: int
    mode: str
    token: CancelToken = field(default_factory=CancelToken)
    worker: QThread | None = None
    progress: str = ""
    predecessor: QThread | None = None

    def technology(self, tech):
        """Wait for superseded work off the UI thread, then open this run's revision."""
        if self.predecessor is not None:
            self.predecessor.wait()
        raise_if_cancelled(self.token)
        refresh = getattr(tech, "for_run", None)
        return tech if refresh is None else refresh(self.token)


class JobCoordinator(QObject):
    """The single job slot of the window, and the one place that owns busy."""

    changed = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ids = itertools.count(1)
        self._active: Job | None = None
        self._closing = False

    @property
    def active(self) -> Job | None:
        return self._active

    @property
    def active_id(self) -> int | None:
        return None if self._active is None else self._active.id

    @property
    def busy(self) -> bool:
        return self._active is not None

    @property
    def closing(self) -> bool:
        return self._closing

    def acquire(self, mode: str) -> Job | None:
        """Claim the slot for `mode`, or None when a job that must not be interrupted
        holds it. An interrupted job's token is cancelled and its ID owns nothing."""
        if self._closing:
            return None
        active = self._active
        if active is not None:
            if active.mode not in INTERRUPTIBLE:
                return None
            active.token.cancel()
        predecessor = active.worker if active is not None else None
        self._active = Job(next(self._ids), mode, predecessor=predecessor)
        if predecessor is not None and predecessor.isRunning():
            self._active.progress = "waiting for the previous solve to stop"
        self.changed.emit()
        return self._active

    def owns(self, job_id: int | None) -> bool:
        return self._active is not None and job_id is not None and self._active.id == job_id

    def report(self, job_id: int, message: str) -> bool:
        """Record what the owning job is doing; a late report from another ID is dropped."""
        if not self.owns(job_id):
            return False
        self._active.progress = message
        self.changed.emit()
        return True

    def cancel(self, job_id: int | None) -> bool:
        if not self.owns(job_id):
            return False
        self._active.token.cancel()
        self.changed.emit()
        return True

    def release(self, job_id: int | None) -> bool:
        """Free the slot. Only the owning job's ID can: a late finish from a superseded
        one leaves the next job busy."""
        if not self.owns(job_id):
            return False
        self._active = None
        self.changed.emit()
        return True

    def close(self) -> None:
        """Stop accepting jobs and cancel the active one, if any."""
        self._closing = True
        if self._active is not None:
            self._active.token.cancel()
        self.changed.emit()

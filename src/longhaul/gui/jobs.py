"""One active GUI job per mode: its ID, mode and cancel token, and who owns the busy state."""

import itertools
from dataclasses import dataclass, field

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from longhaul.compute import ComputeClient
from longhaul.ngspice import CancelToken, raise_if_cancelled

SOLVE, SWEEP, OPTIMIZE = "solve", "sweep", "optimize"
# Accurate solve: a long check beside the interactive Solve, never superseded by it.
ACCURATE = "accurate"
_MODES = (SOLVE, SWEEP, OPTIMIZE, ACCURATE)
# An interactive solve is a preview: a new solve supersedes the running one.
# A study owns its mode's slot until its worker has exited.
INTERRUPTIBLE = frozenset({SOLVE})
# Studies keep their finished work when stopped; a solve or accurate solve
# keeps nothing, so its button says Cancel.
STOP_MODES = frozenset({SWEEP, OPTIMIZE})


@dataclass(eq=False)
class Job:
    """One unit of GUI work. Acquisition, cancellation and release all name its ID,
    so a late signal from a finished or superseded job cannot touch the next one."""

    id: int
    mode: str
    token: CancelToken = field(default_factory=CancelToken)
    worker: QThread | None = None
    progress: str = ""
    cancelling: bool = False
    predecessor: QThread | None = None
    client: ComputeClient | None = None

    def technology(self, tech):
        """Wait for superseded work off the UI thread, then open this run's revision.

        The run carries this job's compute client (interactive for Solve, a
        study otherwise) when the technology has a shared budget; stand-ins
        without one open their revision exactly as before.
        """
        if self.predecessor is not None:
            self.predecessor.wait()
        raise_if_cancelled(self.token)
        refresh = getattr(tech, "for_run", None)
        if refresh is None:
            return tech
        if getattr(tech, "compute", None) is None:
            return refresh(self.token)
        if self.client is None:
            self.client = tech.compute.client(
                self.mode, interactive=self.mode == SOLVE)
        return refresh(self.token, client=self.client)

    def finish(self) -> None:
        """Close this job's compute client. Idempotent, and called by every
        worker's finished path, owner or not: a superseded solve's client
        must not leak just because its late finish frees no slot."""
        if self.client is not None:
            self.client.close()


class JobCoordinator(QObject):
    """One job slot per mode, and the one place that owns busy."""

    changed = pyqtSignal()
    # Progress-only ticks: listeners refresh the activity line, not every tab.
    progress_changed = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ids = itertools.count(1)
        self._by_mode: dict[str, Job] = {}
        self._closing = False

    def job(self, mode: str) -> Job | None:
        return self._by_mode.get(mode)

    def jobs(self) -> list[Job]:
        """Every running job, in SOLVE, SWEEP, OPTIMIZE order."""
        return [self._by_mode[mode] for mode in _MODES if mode in self._by_mode]

    @property
    def busy(self) -> bool:
        return bool(self._by_mode)

    @property
    def closing(self) -> bool:
        return self._closing

    def acquire(self, mode: str) -> Job | None:
        """Claim `mode`'s slot, or None when that mode already has a job that
        must not be interrupted. A new solve supersedes the running one: its
        token is cancelled, its ID owns nothing, and the new job waits for
        its worker as its predecessor."""
        if self._closing:
            return None
        current = self._by_mode.get(mode)
        predecessor = None
        if current is not None:
            if mode not in INTERRUPTIBLE:
                return None
            current.token.cancel()
            current.cancelling = True
            predecessor = current.worker
        job = Job(next(self._ids), mode, predecessor=predecessor)
        self._by_mode[mode] = job
        if predecessor is not None and predecessor.isRunning():
            job.progress = "waiting for the previous solve to stop"
        self.changed.emit()
        return job

    def _find(self, job_id: int | None) -> Job | None:
        if job_id is None:
            return None
        return next((job for job in self._by_mode.values() if job.id == job_id), None)

    def owns(self, job_id: int | None) -> bool:
        return self._find(job_id) is not None

    def report(self, job_id: int, message: str) -> bool:
        """Record what the owning job is doing; a late report from another ID is dropped.

        A job the user has cancelled reports nothing more: its worker is only
        draining, and a "running" tick would overwrite the cancelling state.
        """
        job = self._find(job_id)
        if job is None:
            return False
        if job.cancelling or job.token.cancelled:
            return False
        if job.progress == message:
            return True
        job.progress = message
        self.progress_changed.emit()
        return True

    def cancel(self, job_id: int | None) -> bool:
        job = self._find(job_id)
        if job is None:
            return False
        job.token.cancel()
        job.cancelling = True
        word = "stopping" if job.mode in STOP_MODES else "cancelling"
        job.progress = f"{job.mode} {word}…"
        self.changed.emit()
        return True

    def release(self, job_id: int | None) -> bool:
        """Free the job's mode slot. Only the owning job's ID can: a late
        finish from a superseded one leaves the next job busy."""
        job = self._find(job_id)
        if job is None:
            return False
        del self._by_mode[job.mode]
        self.changed.emit()
        return True

    def close(self) -> None:
        """Stop accepting jobs and cancel every running one."""
        self._closing = True
        for job in self.jobs():
            job.token.cancel()
            job.cancelling = True
        self.changed.emit()

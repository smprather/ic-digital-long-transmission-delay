"""LSF scheduler client and the LSF probe executor.

The scheduler seam is small on purpose: tests drive a fake scheduler, and a site
plugs in its own queue, resources and filesystem settings through
``[execution.lsf]`` without changing the probe coordinator.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from longhaul.errors import SimulationFailed
from longhaul.ngspice import ToolOutput, run_tool

# Every scheduler call is bounded: a hung bsub or bjobs must not hold a probe.
SCHED_CALL_TIMEOUT_S = 60.0

PENDING, RUNNING, DONE, FAILED, GONE, UNKNOWN = (
    "pending", "running", "done", "failed", "gone", "unknown")

# bjobs STAT words. A suspended or unknown job is not progress; the deadline
# decides what happens to it.
_STATUS = {"PEND": PENDING, "PROV": PENDING, "WAIT": PENDING, "RUN": RUNNING,
           "DONE": DONE, "EXIT": FAILED}


@dataclass(frozen=True)
class JobSpec:
    """One scheduler submission."""

    name: str
    command: tuple[str, ...]
    queue: str
    project: str | None
    slots: int
    memory_mb: int
    memory_limit_mb: int | None
    wall_minutes: int
    log_path: Path
    cwd: Path


class Scheduler(Protocol):
    """What the executor needs from a batch system."""

    def submit(self, spec: JobSpec) -> str: ...

    def status(self, job_id: str) -> tuple[str, str]: ...

    def cancel(self, job_id: str) -> None: ...

    def find(self, name: str) -> str | None: ...


_SUBMITTED = re.compile(r"Job <(\d+)> is submitted")
_NOT_FOUND = re.compile(r"Job <\d+> is not found")


def parse_submitted(text: str) -> str | None:
    """The job ID in bsub's answer, or None when it did not answer with one."""
    match = _SUBMITTED.search(text)
    return match.group(1) if match else None


def parse_status(text: str) -> tuple[str, str] | None:
    """(status, job name) from one `bjobs -o "jobid name stat"` line, or None."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        return _STATUS.get(parts[2].upper(), UNKNOWN), parts[1]
    return None


class LsfScheduler:
    """The real LSF commands, with every call bounded and parsed in one place."""

    def __init__(self, runner=run_tool) -> None:
        self.runner = runner

    def _call(self, argv: list[str], phase: str) -> ToolOutput:
        return self.runner(argv, timeout_s=SCHED_CALL_TIMEOUT_S, tool="LSF", phase=phase)

    def submit(self, spec: JobSpec) -> str:
        out = self._call(submit_argv(spec), "submission")
        job_id = parse_submitted(out.stdout + out.stderr)
        if out.code != 0 or job_id is None:
            detail = (out.stderr or out.stdout).strip()
            raise SimulationFailed(
                f"bsub did not submit {spec.name}"
                + (f": {detail}" if detail else f" (exit {out.code})"))
        return job_id

    def status(self, job_id: str) -> tuple[str, str]:
        out = self._call(["bjobs", "-noheader", "-o", "jobid name stat", job_id],
                         "status")
        text = out.stdout + out.stderr
        if _NOT_FOUND.search(text):
            return GONE, ""
        if out.code != 0:
            raise SimulationFailed(f"bjobs {job_id} failed: {text.strip() or out.code}")
        parsed = parse_status(out.stdout)
        if parsed is None:
            raise SimulationFailed(f"bjobs {job_id} gave no job line: {text.strip()}")
        return parsed

    def cancel(self, job_id: str) -> None:
        out = self._call(["bkill", job_id], "cancellation")
        text = out.stdout + out.stderr
        if out.code != 0 and not _NOT_FOUND.search(text):
            raise SimulationFailed(f"bkill {job_id} failed: {text.strip() or out.code}")

    def find(self, name: str) -> str | None:
        out = self._call(["bjobs", "-J", name, "-noheader", "-o", "jobid"], "lookup")
        text = out.stdout + out.stderr
        if _NOT_FOUND.search(text):
            return None
        if out.code != 0:
            raise SimulationFailed(f"bjobs -J {name} failed: {text.strip() or out.code}")
        for token in out.stdout.split():
            if token.isdigit():
                return token
        return None


def submit_argv(spec: JobSpec) -> list[str]:
    """The exact bsub command line for one job."""
    resource = []
    if spec.slots > 1:
        resource.append("span[hosts=1]")
    resource.append(f"rusage[mem={spec.memory_mb}]")
    argv = ["bsub", "-q", spec.queue]
    if spec.project:
        argv += ["-P", spec.project]
    argv += ["-J", spec.name, "-n", str(spec.slots), "-R", " ".join(resource)]
    if spec.memory_limit_mb is not None:
        argv += ["-M", str(spec.memory_limit_mb)]
    argv += ["-W", str(spec.wall_minutes),
             "-o", str(spec.log_path), "-e", str(spec.log_path),
             *spec.command]
    return argv


def wall_minutes(timeout_s: float) -> int:
    """LSF's wall-time limit in whole minutes, rounded up and never zero."""
    return max(1, math.ceil(timeout_s / 60.0))

"""LSF scheduler client and the LSF probe executor.

The scheduler seam is small on purpose: tests drive a fake scheduler, and a site
plugs in its own queue, resources and filesystem settings through
``[execution.lsf]`` without changing the probe coordinator.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from longhaul.cache import spice_file_reference
from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import (
    EdgeOutcome,
    FarmStats,
    ProbeExecutor,
    ProbeJob,
    ProbeOutcome,
)
from longhaul.logging_setup import logger
from longhaul.ngspice import CancelToken, ToolOutput, raise_if_cancelled, run_tool
from longhaul.transient import SimulationOutput

REQUEST_VERSION = 1
RESPONSE_VERSION = 1
# LSF job names are short identifiers, not paths.
_PREFIX = "longhaul-"
_PRE_OSDI = re.compile(r"^(\s*pre_osdi\s+)(\S+)(.*)$", re.I)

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


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _references(line: str) -> list[tuple[int, int, Path, bool]]:
    """(start, end, path, follow includes) of every file a deck line references.

    A SPICE include (`.include`, `.lib`) is text and may include more files; an
    OSDI module is a binary the simulator loads whole, never parsed as text.
    """
    out = []
    reference = spice_file_reference(line)
    if reference is not None:
        _directive, path, (start, end) = reference
        out.append((start, end, path, True))
    match = _PRE_OSDI.match(line)
    if match is not None:
        out.append((match.start(2), match.end(2), Path(match.group(2)), False))
    return out


def _stage(path: Path, staging: Path, staged: dict[Path, Path], follow: bool) -> Path:
    """Copy one referenced file (and, for text, its own references) under `staging`."""
    target = staged.get(path)
    if target is not None:
        return target
    target = staging / str(path).lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    staged[path] = target  # before the rewrite, so an include cycle terminates
    if not path.is_file():
        return target
    shutil.copy2(path, target)
    if follow:
        text = path.read_text(errors="replace")
        rewritten = _rewrite_text(text, staging, staged)
        if rewritten != text:
            target.write_text(rewritten)
    return target


def _rewrite_text(text: str, staging: Path, staged: dict[Path, Path]) -> str:
    lines = []
    for line in text.splitlines(keepends=True):
        pieces, cursor = [], 0
        for start, end, path, follow in _references(line):
            target = _stage(path, staging, staged, follow)
            token = line[start:end]
            quoted = len(token) >= 2 and token[0] in "\"'" and token[-1] == token[0]
            replacement = f"{token[0]}{target}{token[-1]}" if quoted else str(target)
            pieces.append(line[cursor:start])
            pieces.append(replacement)
            cursor = end
        pieces.append(line[cursor:])
        lines.append("".join(pieces))
    return "".join(lines)


def stage_inputs(text: str, staging: Path,
                 staged: dict[Path, Path] | None = None) -> str:
    """Copy every file a deck references under `staging` and point the deck there.

    Staged copies keep each file's absolute layout and their own include lines
    are rewritten the same way, so both relative and absolute includes resolve
    on the worker. `staged` memoizes the copies across a probe's retry decks.
    """
    return _rewrite_text(text, staging, {} if staged is None else staged)


class LsfExecutor(ProbeExecutor):
    """Run an admitted probe's edge decks as one LSF job.

    The coordinator still owns cache lookup, admission, validation and
    publication: this executor only hands the decks to the farm and brings
    their artifacts back. Scheduler metadata stays in `FarmStats`.
    """

    def __init__(self, settings: LsfSettings, *, ngspice_id: str = "",
                 backend_identity: str = "", scheduler: Scheduler | None = None,
                 study_id: str | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.ngspice_id = ngspice_id
        self.backend_identity = backend_identity
        self.scheduler = scheduler if scheduler is not None else LsfScheduler()
        self.study_id = study_id or uuid.uuid4().hex[:8]
        self.sleep = sleep
        self.clock = clock
        self._prefix = f"{_PREFIX}{self.study_id}-"
        self._slots = threading.BoundedSemaphore(settings.max_jobs)
        self._closed = False

    # -- the ProbeExecutor interface ------------------------------------------

    def run_probe(self, job: ProbeJob, work_dir: Path, *,
                  progress: Callable[[str], None] | None = None,
                  cancel: CancelToken | None = None) -> ProbeOutcome:
        raise_if_cancelled(cancel)
        while not self._slots.acquire(timeout=0.05):
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
        try:
            return self._run(job, work_dir, progress, cancel)
        finally:
            self._slots.release()

    def close(self) -> None:
        self._closed = True

    # -- one job --------------------------------------------------------------

    def _run(self, job: ProbeJob, work_dir: Path,
             progress: Callable[[str], None] | None,
             cancel: CancelToken | None) -> ProbeOutcome:
        directory, name, request = self._prepare(job)
        spec = JobSpec(
            name=name, command=("/bin/sh", str(directory / "job.sh")),
            queue=self.settings.queue, project=self.settings.project,
            slots=self.settings.slots, memory_mb=self.settings.memory_mb,
            memory_limit_mb=self.settings.memory_limit_mb,
            wall_minutes=wall_minutes(self.settings.timeout_s),
            log_path=directory / "scheduler.log", cwd=directory)
        submitted = self.clock()
        job_id = self._submit(spec, name)
        self._say(progress, f"LSF job {job_id}: submitted as {name}")
        seen_name = name
        run_start = done_at = None
        deadline = submitted + self.settings.timeout_s
        last_status = None
        while True:
            if cancel is not None and cancel.cancelled:
                self._kill_owned(job_id, seen_name)
                raise Cancelled("cancelled")
            try:
                status, seen_name = self.scheduler.status(job_id)
            except SimulationFailed as error:
                if self.clock() >= deadline:
                    self._kill_owned(job_id, seen_name)
                    raise SimulationFailed(
                        f"LSF job {job_id}: status could not be read before the "
                        f"deadline: {error}") from None
                self.sleep(self.settings.poll_interval_s)
                continue
            if seen_name and not seen_name.startswith(self._prefix):
                raise SimulationFailed(
                    f"LSF job {job_id} does not belong to this study "
                    f"(the scheduler reports {seen_name!r}); not touching it")
            if status == RUNNING and run_start is None:
                run_start = self.clock()
                self._say(progress, f"LSF job {job_id}: running")
            elif status == PENDING and last_status != PENDING:
                self._say(progress, f"LSF job {job_id}: queued")
            last_status = status
            if status == DONE:
                done_at = self.clock()
                break
            if status in (FAILED, GONE):
                # A purged job may still have written its response.
                if status == GONE and (directory / "response.json").is_file():
                    done_at = self.clock()
                    break
                self._kill_owned(job_id, seen_name)
                raise SimulationFailed(
                    f"LSF job {job_id} ended with status {status}; "
                    f"see {directory / 'scheduler.log'}")
            if self.clock() >= deadline:
                self._kill_owned(job_id, seen_name)
                raise SimulationFailed(
                    f"LSF job {job_id} timed out after {self.settings.timeout_s:g} s "
                    f"(queue wait included); see {directory / 'scheduler.log'}")
            self.sleep(self.settings.poll_interval_s)

        response_path = directory / "response.json"
        grace_end = self.clock() + self.settings.grace_s
        while not response_path.is_file():
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            if self.clock() >= grace_end:
                raise SimulationFailed(
                    f"LSF job {job_id} finished but wrote no response after "
                    f"{self.settings.grace_s:g} s; see {directory / 'scheduler.log'}")
            self.sleep(self.settings.poll_interval_s)
        received = self.clock()
        edges = self._validate(job, request, response_path)
        self._copy_back(directory / "result", work_dir)
        started = submitted if run_start is None else run_start
        stats = FarmStats(
            job_id=job_id, submit_name=name,
            queue_wait_s=started - submitted, runtime_s=done_at - started,
            transfer_s=received - done_at)
        self._say(progress, f"LSF {stats.text()}")
        shutil.rmtree(directory, ignore_errors=True)
        return ProbeOutcome(edges, farm=stats)

    def _submit(self, spec: JobSpec, name: str) -> str:
        try:
            return self.scheduler.submit(spec)
        except SimulationFailed:
            # bsub may have reached LSF before the call failed: adopt the job
            # instead of submitting it twice.
            found = self.scheduler.find(name)
            if found is not None:
                return found
            raise

    def _kill_owned(self, job_id: str, name: str) -> None:
        if not name.startswith(self._prefix):
            return
        try:
            self.scheduler.cancel(job_id)
        except SimulationFailed as error:
            logger("lsf").warning("could not cancel LSF job %s: %s", job_id, error)

    def _say(self, progress: Callable[[str], None] | None, message: str) -> None:
        logger("lsf").debug("%s", message)
        if progress is not None:
            progress(message)

    # -- the handoff ----------------------------------------------------------

    def _prepare(self, job: ProbeJob) -> tuple[Path, str, dict]:
        """Write the request, the staged inputs and the job script."""
        name = f"{self._prefix}{job.key[:8]}-{uuid.uuid4().hex[:6]}"
        directory = self.settings.work_dir / name
        directory.mkdir(parents=True, exist_ok=True)
        staging = directory / "inputs" / "root"
        staged: dict[Path, Path] = {}
        edges = []
        for edge in ("rise", "fall"):
            attempts, tstop = [], None
            for _ in range(job.retries + 1):
                deck = job.make_deck(edge, tstop)
                text = stage_inputs(deck.text, staging, staged)
                attempts.append({
                    "text": text, "n_stages": deck.n_stages, "tstop_s": deck.tstop_s,
                    "names": list(deck.names), "derate": deck.derate,
                    "tran_step_ps": deck.tran_step_ps,
                    "sha256": hashlib.sha256(text.encode()).hexdigest()})
                tstop = deck.tstop_s * 2
            edges.append({"edge": edge, "attempts": attempts})
        request = {"version": REQUEST_VERSION, "key": job.key,
                   "backend": job.backend_identity, "ngspice": job.ngspice_identity,
                   "edges": edges}
        _write_atomic(directory / "request.json", json.dumps(request, indent=2))
        script = directory / "job.sh"
        lines = ["#!/bin/sh", f'cd "{directory}"']
        # Names only: a variable's value never reaches the job spec or a log.
        lines += [f"export {variable}" for variable in self.settings.env]
        lines.append(f'exec "{sys.executable}" -m longhaul.farm_worker '
                     f'request.json response.json')
        script.write_text("\n".join(lines) + "\n")
        script.chmod(0o755)
        return directory, name, request

    def _validate(self, job: ProbeJob, request: dict,
                  path: Path) -> dict[str, EdgeOutcome]:
        """The response's edges, after checking it answers this exact request."""
        try:
            response = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise SimulationFailed(f"the LSF response is unreadable: {error}") from None
        if not isinstance(response, dict) or response.get("version") != RESPONSE_VERSION:
            raise SimulationFailed("the LSF response has an unknown version")
        if response.get("key") != job.key:
            raise SimulationFailed(
                f"the LSF response does not answer probe {job.key}: "
                f"{response.get('key')!r}")
        if job.backend_identity and response.get("backend") != job.backend_identity:
            raise SimulationFailed(
                f"the LSF response came from another backend: {response.get('backend')!r}")
        if job.ngspice_identity and response.get("ngspice") != job.ngspice_identity:
            raise SimulationFailed(
                f"the LSF response came from another simulator: "
                f"{response.get('ngspice')!r}")
        edges: dict[str, EdgeOutcome] = {}
        for wanted in request["edges"]:
            edge = wanted["edge"]
            item = (response.get("edges") or {}).get(edge)
            if not isinstance(item, dict):
                raise SimulationFailed(f"the LSF response has no {edge} edge")
            attempt = item.get("attempt")
            if (isinstance(attempt, bool) or not isinstance(attempt, int)
                    or not 0 <= attempt < len(wanted["attempts"])):
                raise SimulationFailed(f"the LSF response names no valid {edge} attempt")
            submitted = wanted["attempts"][attempt]
            if item.get("deck_sha256") != submitted["sha256"]:
                raise SimulationFailed(
                    f"the LSF response's {edge} deck is not the one submitted")
            values = item.get("values")
            names = submitted["names"]
            if not isinstance(values, dict) or set(values) != set(names):
                raise SimulationFailed(
                    f"the LSF response's {edge} measurements do not match the deck")
            for value in values.values():
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value)):
                    raise SimulationFailed(
                        f"the LSF response's {edge} measurements are not finite numbers")
            deck = Deck(text=submitted["text"], edge=edge,
                        n_stages=submitted["n_stages"], tstop_s=submitted["tstop_s"],
                        names=tuple(names), derate=submitted["derate"],
                        tran_step_ps=submitted["tran_step_ps"])
            runs = item.get("runs", 1)
            seconds = item.get("seconds", 0.0)
            edges[edge] = EdgeOutcome(deck, SimulationOutput(
                values, "", float(seconds), int(runs)))
        return edges

    @staticmethod
    def _copy_back(source: Path, work_dir: Path) -> None:
        if not source.is_dir():
            return
        for path in source.iterdir():
            if path.is_file():
                shutil.copy2(path, work_dir / path.name)

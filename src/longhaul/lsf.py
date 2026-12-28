"""LSF scheduler client and the LSF probe executor.

The scheduler seam is small on purpose: tests drive a fake scheduler, and a site
plugs in its own queue, resources and filesystem settings through
``[execution.lsf]`` without changing the probe coordinator.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import re
import shlex
import shutil
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import spice_tools

from longhaul.cache import _PRE_OSDI, spice_file_reference
from longhaul.compute import FARM, ComputeBudget, ComputeClient
from longhaul.config import LsfSettings, is_local_asset_fallback
from longhaul.deck import Deck
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import (
    EdgeOutcome,
    FarmStats,
    ProbeExecutor,
    ProbeJob,
    ProbeOutcome,
)
from longhaul.logging_setup import logger
from longhaul.measure import measure_from_json, measure_to_json, signal_to_json
from longhaul.ngspice import CancelToken, ToolOutput, raise_if_cancelled, run_tool
from longhaul.run_dir import current_run_paths
from longhaul.spice_read import parse_spice
from longhaul.transient import SimulationOutput

REQUEST_VERSION = 3
RESPONSE_VERSION = 3
# LSF job names are short identifiers, not paths.
_PREFIX = "longhaul-"
# Failed job directories are kept for their scheduler logs; this is how long.
STALE_JOB_S = 7 * 24 * 3600.0
# How often a study looks for other studies' abandoned directories.
CLEANUP_INTERVAL_S = 3600.0

# Every scheduler call is bounded: a hung bsub or bjobs must not hold a probe.
SCHED_CALL_TIMEOUT_S = 60.0
# Killing owned farm jobs must not wait out a full scheduler timeout.
BKILL_TIMEOUT_S = 15.0
# How often an explaining executor may ask why a job is still pending.
PENDING_REASON_INTERVAL_S = 10.0
# Post-exit flush window for the `-oo` scheduler log: LSF writes it
# asynchronously after the job ends and NFS visibility lags the response
# file, so packratting must wait briefly for it (bounded by the remaining
# grace period) instead of copying whatever exists at exit.
LOG_FLUSH_S = 5.0
_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic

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
    env_names: tuple[str, ...] = ()  # forwarded names; never their values
    select: str | None = None  # bare resource expression: the -R select[...] term
    pending_limit_min: float | None = None  # bsub -ptl: pending time limit (minutes)
    env: tuple[tuple[str, str], ...] = ()  # submit-process env values; never argv


@dataclass(frozen=True)
class SchedulerCall:
    """One scheduler command a scheduler client issued (for doctor output)."""

    command: str
    ids: int = 0


def _accepts_keyword(fn, keyword: str) -> bool:
    """Whether `fn` can be called with `keyword=...` (a parameter or **kwargs).

    Site schedulers and test doubles predate the cancel token: those that
    cannot take it keep being called exactly as before.
    """
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    named = parameters.get(keyword)
    if named is not None and named.kind is not inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values())


class Scheduler(Protocol):
    """What the executor needs from a batch system."""

    def submit(self, spec: JobSpec, cancel: CancelToken | None = None) -> str: ...

    def status(self, job_id: str,
               cancel: CancelToken | None = None) -> tuple[str, str]: ...

    def statuses(self, job_ids: Sequence[str],
                 cancel: CancelToken | None = None) -> dict[str, tuple[str, str]]: ...

    def cancel(self, job_id: str) -> None: ...

    def cancel_many(self, job_ids: Sequence[str]) -> None: ...

    def find(self, name: str, cancel: CancelToken | None = None) -> str | None: ...


_SUBMITTED = re.compile(r"Job <(\d+)> is submitted")
_NOT_FOUND = re.compile(
    r"Job <[^>\r\n]+> is not found|No (?:matching )?job found|Job has already finished",
    re.I)


def parse_submitted(text: str) -> str | None:
    """The job ID in bsub's answer, or None when it did not answer with one."""
    match = _SUBMITTED.search(text)
    return match.group(1) if match else None


def parse_status(text: str, job_id: str | None = None) -> tuple[str, str] | None:
    """(status, "") from a plain bjobs table row, or None.

    The plain table is what every LSF version prints, emulator included. Its
    columns are only whitespace-aligned, so long host and job names collide
    into neighbouring fields; the name is never read from it. Callers that
    need the name use `bjobs -o` instead (see `_parse_status_fields`).
    """
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        if job_id is not None and parts[0] != job_id:
            continue
        return _STATUS.get(parts[2].upper(), UNKNOWN), ""
    return None


def _parse_status_fields(text: str, job_id: str) -> tuple[str, str] | None:
    """(status, name) from `bjobs -o` output, indexed by its header row."""
    fields = _parse_status_details_many(text)
    if job_id not in fields:
        return None
    status, name, _exit_code = fields[job_id]
    return status, name


def _parse_status_details_many(
        text: str) -> dict[str, tuple[str, str, int | None]]:
    """Every row of `bjobs -o` output, including EXIT_CODE when requested."""
    lines = [line.split() for line in text.splitlines() if line.split()]
    if not lines or "STAT" not in lines[0] or "JOBID" not in lines[0]:
        return {}
    header = lines[0]
    stat_at = header.index("STAT")
    name_at = header.index("JOB_NAME") if "JOB_NAME" in header else None
    exit_at = header.index("EXIT_CODE") if "EXIT_CODE" in header else None
    job_at = header.index("JOBID")
    parsed: dict[str, tuple[str, str, int | None]] = {}
    for parts in lines[1:]:
        if len(parts) <= job_at or not parts[job_at].isdigit():
            continue
        job_id = parts[job_at]
        status = (_STATUS.get(parts[stat_at].upper(), UNKNOWN)
                  if len(parts) > stat_at else UNKNOWN)
        name = parts[name_at] if name_at is not None and len(parts) > name_at else ""
        exit_code: int | None = None
        if exit_at is not None and len(parts) > exit_at:
            try:
                exit_code = int(parts[exit_at])
            except ValueError:
                pass
        parsed[job_id] = (status, name, exit_code)
    return parsed


def _parse_status_fields_many(text: str) -> dict[str, tuple[str, str]]:
    """Every job row of `bjobs -o "JOBID STAT JOB_NAME"` output, by job id."""
    return {job_id: (status, name)
            for job_id, (status, name, _exit_code)
            in _parse_status_details_many(text).items()}


# Real LSF: "Completed <exit>; TERM_PEND_TIME_LIMIT: job killed after reaching
# the pending time limit." The lsf-emulator: "Killed: pending time limit
# reached." / "Killed by TERM_ADMIN."
_EXIT_REASON_RES = (
    re.compile(r"\b(TERM_[A-Z_]+:\s*.+?)\.?\s*$"),
    re.compile(r"(?:Killed:|Killed by)\s+(.+?)\.?\s*$"),
)


def parse_exit_reason(text: str) -> str | None:
    """The short reason bjobs -l gives for a killed/EXIT job, if any."""
    for pattern in _EXIT_REASON_RES:
        for line in text.splitlines():
            match = pattern.search(line)
            if match is not None and match.group(1).strip():
                return match.group(1).strip()
    return None


class LsfScheduler:
    """The real LSF commands, with every call bounded and parsed in one place."""

    def __init__(self, runner: Callable[..., ToolOutput] = run_tool) -> None:
        self.runner: Callable[..., ToolOutput] = runner
        self.calls: list[SchedulerCall] = []
        self._calls_lock = threading.Lock()
        self._pending_limit_supported: bool | None = None

    def _call(self, argv: list[str], phase: str, cancel: CancelToken | None = None,
              timeout_s: float = SCHED_CALL_TIMEOUT_S, *, ids: int = 0,
              env_values: Mapping[str, str] | None = None) -> ToolOutput:
        kwargs: dict[str, object] = {
            "timeout_s": timeout_s, "tool": "LSF", "phase": phase}
        if cancel is not None and _accepts_keyword(self.runner, "cancel"):
            kwargs["cancel"] = cancel
        if argv and Path(argv[0]).name == "bsub" \
                and _accepts_keyword(self.runner, "env"):
            # LSF must never email job-completion reports about our jobs; the
            # pilot secret travels only here, in bsub's environment.
            env = {**os.environ, "LSB_JOB_REPORT_MAIL": "N"}
            if env_values:
                env.update(env_values)
            kwargs["env"] = env
        command = Path(argv[0]).name if argv else "?"
        with self._calls_lock:
            self.calls.append(SchedulerCall(command, ids))
        logger("lsf").debug("scheduler call: %s (%d id(s))", command, ids)
        started = time.monotonic()
        try:
            out = self.runner(argv, **kwargs)
        except BaseException as error:
            logger("lsf").verbose("LSF %s (%s): failed after %.3f s: %s; argv=%r",
                                  argv[0] if argv else "?", phase,
                                  time.monotonic() - started, error, argv)
            raise
        logger("lsf").verbose(
            "LSF %s (%s): exit %d in %.3f s; argv=%r stdout=%r stderr=%r",
            argv[0] if argv else "?", phase, out.code,
            time.monotonic() - started, argv, out.stdout, out.stderr)
        return out

    def calls_text(self) -> str:
        """A compact description of every scheduler call made so far."""
        with self._calls_lock:
            calls = list(self.calls)
        if not calls:
            return "none"
        counts: dict[tuple[str, int], int] = {}
        for call in calls:
            key = (call.command, call.ids)
            counts[key] = counts.get(key, 0) + 1
        parts = []
        for (command, ids), count in counts.items():
            ids_text = f" ({ids} id{'s' if ids != 1 else ''})" if ids else ""
            parts.append(f"{command}{ids_text} x{count}")
        return ", ".join(parts)

    def supports_pending_limit(self) -> bool:
        """Whether this bsub documents -ptl (the pending time limit option)."""
        if self._pending_limit_supported is None:
            try:
                out = self._call(["bsub", "-h", "all"], "option probe",
                                 timeout_s=min(SCHED_CALL_TIMEOUT_S, 15.0))
                text = out.stdout + out.stderr
                self._pending_limit_supported = (
                    re.search(r"(?:^|\s)-ptl(?:\s|$|<|\[)", text) is not None)
            except (OSError, SimulationFailed, Cancelled):
                self._pending_limit_supported = False
        return self._pending_limit_supported

    def submit(self, spec: JobSpec, cancel: CancelToken | None = None) -> str:
        out = self._call(submit_argv(spec), "submission", cancel=cancel, ids=0,
                         env_values=dict(spec.env))
        job_id = parse_submitted(out.stdout + out.stderr)
        if out.code != 0 or job_id is None:
            detail = (out.stderr or out.stdout).strip()
            raise SimulationFailed(
                f"bsub did not submit {spec.name}"
                + (f": {detail}" if detail else f" (exit {out.code})"))
        return job_id

    def status(self, job_id: str,
               cancel: CancelToken | None = None) -> tuple[str, str]:
        out = self._call(["bjobs", "-a", "-o", "JOBID STAT JOB_NAME", job_id], "status",
                         cancel=cancel, ids=1)
        text = out.stdout + out.stderr
        if _NOT_FOUND.search(text):
            return GONE, ""
        parsed = _parse_status_fields(out.stdout, job_id) if out.code == 0 else None
        if parsed is not None:
            return parsed
        # A scheduler without usable -o fields still answers the plain table;
        # its status word is readable even though its name column is not.
        plain = self._call(["bjobs", "-a", job_id], "status", cancel=cancel, ids=1)
        plain_text = plain.stdout + plain.stderr
        if _NOT_FOUND.search(plain_text):
            return GONE, ""
        parsed = parse_status(plain.stdout, job_id) if plain.code == 0 else None
        if parsed is None:
            detail = plain_text.strip() or text.strip()
            raise SimulationFailed(f"bjobs {job_id} gave no job line: {detail}")
        return parsed

    def statuses(self, job_ids: Sequence[str],
                 cancel: CancelToken | None = None) -> dict[str, tuple[str, str]]:
        """One batched `bjobs -a -o ... id1 id2 ...` per 200 ids.

        Returns one (status, name) per requested id; an id the scheduler no
        longer lists is gone.  A scheduler without usable -o output falls back
        to the per-job status path for the ids that did not parse.
        """
        rows = self._status_rows(job_ids, "JOBID STAT JOB_NAME", cancel=cancel)
        return {job_id: (status, name)
                for job_id, (status, name, _exit_code) in rows.items()}

    def status_details(
            self, job_ids: Sequence[str],
            cancel: CancelToken | None = None) -> dict[str, tuple[str, str, int | None]]:
        """`statuses` plus the scheduler's EXIT_CODE for ended jobs."""
        return self._status_rows(
            job_ids, "JOBID STAT JOB_NAME EXIT_CODE", cancel=cancel)

    def exit_reason(self, job_id: str,
                    cancel: CancelToken | None = None) -> str | None:
        """The reason `bjobs -l` gives for an ended job (e.g. pending limit)."""
        out = self._call(["bjobs", "-a", "-l", job_id], "status",
                         cancel=cancel, ids=1,
                         timeout_s=min(SCHED_CALL_TIMEOUT_S, 15.0))
        if out.code != 0:
            return None
        return parse_exit_reason(out.stdout)

    def _status_rows(self, job_ids: Sequence[str], fields: str,
                     cancel: CancelToken | None = None
                     ) -> dict[str, tuple[str, str, int | None]]:
        requested = list(dict.fromkeys(str(job_id) for job_id in job_ids))
        results: dict[str, tuple[str, str, int | None]] = {}
        for start in range(0, len(requested), 200):
            chunk = requested[start:start + 200]
            out = self._call(
                ["bjobs", "-a", "-o", fields, *chunk], "status",
                cancel=cancel, ids=len(chunk))
            text = out.stdout + out.stderr
            parsed = _parse_status_details_many(out.stdout) if out.code == 0 else {}
            for job_id, value in parsed.items():
                if job_id in chunk:
                    results[job_id] = value
            missing = [job_id for job_id in chunk if job_id not in results]
            if not missing:
                continue
            if _NOT_FOUND.search(text):
                for job_id in missing:
                    results[job_id] = (GONE, "", None)
                continue
            if out.code == 0 and not parsed:
                # No header/rows at all on a "successful" call is not enough
                # to call the jobs gone; consult the per-job fallback.
                pass
            for job_id in missing:
                status, name = self.status(job_id, cancel=cancel)
                results[job_id] = (status, name, None)
        return results

    def pending_reason(self, job_id: str,
                       cancel: CancelToken | None = None) -> str | None:
        """Why a job is pending, or None when the scheduler gives no reason.

        Best-effort diagnostics for the doctor: a failed call is None, never
        an exception (cancellation still propagates from the call itself).
        """
        for headerless in (True, False):
            # Real LSF takes -noheader; a scheduler without it rejects the
            # option outright, so fall back to the headed form and skip the
            # header line.
            argv = ["bjobs", "-o", "pend_reason"]
            if headerless:
                argv.append("-noheader")
            argv.append(job_id)
            try:
                out = self._call(argv, "pending reason", cancel=cancel, ids=1)
            except Cancelled:
                raise
            except SimulationFailed:
                continue
            if out.code != 0:
                continue
            lines = [line.strip() for line in out.stdout.splitlines() if line.strip()]
            if lines and lines[0].upper() == "PEND_REASON":
                lines = lines[1:]
            return lines[0] if lines else None
        return None

    def cancel(self, job_id: str) -> None:
        # Uncancellable on purpose: owned jobs must still be killed, within
        # a shorter bound than a hung status call may take.
        out = self._call(["bkill", job_id], "cancellation", timeout_s=BKILL_TIMEOUT_S,
                         ids=1)
        text = out.stdout + out.stderr
        if out.code != 0 and not _NOT_FOUND.search(text):
            raise SimulationFailed(f"bkill {job_id} failed: {text.strip() or out.code}")

    def cancel_many(self, job_ids: Sequence[str]) -> None:
        """Cancel several owned jobs with batched `bkill` (200 ids per call)."""
        requested = list(dict.fromkeys(str(job_id) for job_id in job_ids))
        for start in range(0, len(requested), 200):
            chunk = requested[start:start + 200]
            out = self._call(["bkill", *chunk], "cancellation",
                             timeout_s=BKILL_TIMEOUT_S, ids=len(chunk))
            text = out.stdout + out.stderr
            if out.code != 0 and not _NOT_FOUND.search(text):
                raise SimulationFailed(
                    f"bkill {' '.join(chunk)} failed: {text.strip() or out.code}")

    def find(self, name: str, cancel: CancelToken | None = None) -> str | None:
        out = self._call(["bjobs", "-a", "-J", name], "lookup", cancel=cancel, ids=0)
        text = out.stdout + out.stderr
        if _NOT_FOUND.search(text):
            return None
        if out.code != 0:
            raise SimulationFailed(f"bjobs -J {name} failed: {text.strip() or out.code}")
        for line in out.stdout.splitlines():
            first = line.split()[0] if line.split() else ""
            if first.isdigit():
                return first
        return None


def submit_argv(spec: JobSpec) -> list[str]:
    """The exact bsub command line for one job.

    Memory values carry an explicit `M` suffix: LSF's bare number follows the
    site's `LSF_UNIT_FOR_LIMITS`, so a KB site would otherwise turn a megabyte
    reservation into a fraction of a megabyte.
    """
    resource = []
    if spec.select:
        resource.append(f"select[{spec.select}]")
    if spec.slots > 1:
        resource.append("span[hosts=1]")
    resource.append(f"rusage[mem={spec.memory_mb}M]")
    argv = ["bsub", "-q", spec.queue]
    if spec.project:
        argv += ["-P", spec.project]
    argv += ["-J", spec.name, "-n", str(spec.slots), "-R", " ".join(resource)]
    if spec.memory_limit_mb is not None:
        argv += ["-M", f"{spec.memory_limit_mb}M"]
    argv += ["-W", str(spec.wall_minutes)]
    if spec.pending_limit_min is not None and spec.pending_limit_min > 0:
        argv += ["-ptl", f"{spec.pending_limit_min:g}"]
    argv += ["-oo", str(spec.log_path),
             *spec.command]
    return argv


def wall_minutes(timeout_s: float) -> int:
    """LSF's wall-time limit in whole minutes, rounded up and never zero."""
    return max(1, math.ceil(timeout_s / 60.0))


def job_spec(settings: LsfSettings, *, name: str, command: tuple[str, ...],
             directory: Path, timeout_s: float,
             pending_limit_min: float | None = None,
             env: Mapping[str, str] | None = None) -> JobSpec:
    """The one JobSpec construction, shared by the executor and the doctor.

    The doctor prints `submit_argv` of this spec for a sample job, so the
    bsub line it shows is the line a real submission would use.  `env` values
    go only to the submit process (never argv, never the printed line).
    """
    return JobSpec(
        name=name, command=command, queue=settings.queue, project=settings.project,
        slots=settings.slots, memory_mb=settings.memory_mb,
        memory_limit_mb=settings.memory_limit_mb,
        wall_minutes=wall_minutes(timeout_s),
        log_path=directory / "scheduler.log", cwd=directory,
        env_names=settings.env, select=settings.select,
        pending_limit_min=pending_limit_min,
        env=tuple(sorted(env.items())) if env else ())


def scheduler_statuses(scheduler, job_ids: Sequence[str],
                       cancel: CancelToken | None = None) -> dict[str, tuple[str, str]]:
    """Batch status for `job_ids`, falling back to per-job `status` loops.

    `Scheduler.statuses` is the batched operation; a third-party scheduler or
    test double without a callable `statuses` (some doubles use that name for
    a list) gets one `status` call per job, exactly as before.
    """
    ids = list(dict.fromkeys(str(job_id) for job_id in job_ids))
    if not ids:
        return {}
    batch = getattr(scheduler, "statuses", None)
    if callable(batch):
        if cancel is not None and _accepts_keyword(batch, "cancel"):
            result = batch(ids, cancel=cancel)
        else:
            result = batch(ids)
        if isinstance(result, Mapping):
            return {job_id: result[job_id] for job_id in ids if job_id in result}
        return {}
    out: dict[str, tuple[str, str]] = {}
    for job_id in ids:
        fn = scheduler.status
        if cancel is not None and _accepts_keyword(fn, "cancel"):
            out[job_id] = fn(job_id, cancel=cancel)
        else:
            out[job_id] = fn(job_id)
    return out


def scheduler_status_details(
        scheduler, job_ids: Sequence[str],
        cancel: CancelToken | None = None
) -> dict[str, tuple[str, str, int | None]]:
    """Batched status with EXIT_CODE where the scheduler can provide it.

    A scheduler with `status_details` answers in one batched call; older
    schedulers and test doubles get `statuses` and their exit code is None.
    """
    ids = list(dict.fromkeys(str(job_id) for job_id in job_ids))
    if not ids:
        return {}
    detail = getattr(scheduler, "status_details", None)
    if callable(detail):
        if cancel is not None and _accepts_keyword(detail, "cancel"):
            result = detail(ids, cancel=cancel)
        else:
            result = detail(ids)
        if isinstance(result, Mapping):
            return {job_id: _status_details_value(result[job_id])
                    for job_id in ids if job_id in result}
        return {}
    pairs = scheduler_statuses(scheduler, ids, cancel)
    return {job_id: _status_details_value(value)
            for job_id, value in pairs.items()}


def _status_details_value(value) -> tuple[str, str, int | None]:
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        status, reported, exit_code = value[:3]
        return (str(status), str(reported),
                exit_code if isinstance(exit_code, int)
                and not isinstance(exit_code, bool) else None)
    status, reported = value
    return str(status), str(reported), None


def scheduler_exit_reason(scheduler, job_id: str,
                          cancel: CancelToken | None = None) -> str | None:
    """Ask a scheduler for one ended job's long-format reason, if it can."""
    reason = getattr(scheduler, "exit_reason", None)
    if not callable(reason):
        return None
    if cancel is not None and _accepts_keyword(reason, "cancel"):
        return reason(job_id, cancel=cancel)
    return reason(job_id)


def _remove_stale_jobs(work_dir: Path, max_age_s: float = STALE_JOB_S) -> None:
    """Remove job directories left behind by killed or failed studies."""
    if not work_dir.is_dir():
        return
    cutoff = time.time() - max_age_s
    for path in work_dir.glob(f"{_PREFIX}*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except FileNotFoundError:
            pass  # another study removed it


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


def _resolve(path: Path, base: Path) -> Path:
    """An absolute, normalized path: a relative reference resolves beside its file."""
    absolute = path if path.is_absolute() else base / path
    # Path keeps ".."; normpath collapses it, and an absolute path cannot climb
    # above the filesystem root.
    return Path(os.path.normpath(absolute))


# Companion sidecars a library file may name relative to itself, anywhere on
# a line (.option, Spectre `options`, an instance option): `key = "value"`,
# `key='value'` or a bare value, any case.
_COMPANION_OPTION = re.compile(
    r"\b(tmiInput|tmipath|etmiUsrInput|tmi_?cfg|agePath)\s*=\s*"
    r"(?:\"([^\"]+)\"|'([^']+)'|([^\s;),]+))", re.IGNORECASE)


def _copy_into_place(source: Path, target: Path) -> None:
    """Copy `source` onto `target`, replacing (never following) what is there.

    A link at the target — to the source itself, most likely — is unlinked
    first, so copy2 can never raise "are the same file" or write through it.
    """
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    shutil.copy2(source, target)


def _link_in_parents(target: Path, staging: Path) -> Path | None:
    """The first symlinked parent of `target` below `staging`, if any.

    A companion directory is symlinked under staging; anything staged beneath
    it would be written through the link into the source tree, so staging
    never does that.
    """
    try:
        relative = target.relative_to(staging)
    except ValueError:
        return None
    current = staging
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            return current
    return None


def _stage_companions(text: str, source: Path, staging: Path) -> None:
    """Stage sidecars named by companion options in an already-read file.

    A relative value resolves beside `source`: a file is copied to the same
    relative place beside the staged copy, a directory is symlinked there.
    Absolute values are left alone; a missing sidecar is a warning.
    """
    for match in _COMPANION_OPTION.finditer(text):
        value = next(group for group in match.groups()[1:] if group is not None)
        if "$" in value or Path(value).is_absolute():
            continue  # an environment spelling, or already absolute: not ours to stage
        companion = _resolve(Path(value), source.parent)
        target = staging / str(companion).lstrip("/")
        if _link_in_parents(target, staging) is not None:
            continue  # already reachable through a linked directory
        if companion.is_dir():
            if target.is_symlink():
                if target.resolve() == companion.resolve():
                    continue
                target.unlink()
            elif target.exists():
                # Files under it were already staged as real copies.
                logger("lsf").warning(
                    "companion directory %s is already staged as a real "
                    "directory beside %s; not linking it", value, source)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(companion, target_is_directory=True)
        elif companion.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_into_place(companion, target)
        else:
            logger("lsf").warning(
                "companion %s named by %s does not exist beside it (%s); "
                "leaving it unstaged", value, source.name, companion)


def _stage(path: Path, staging: Path, staged: dict[Path, Path], follow: bool,
           base: Path) -> Path:
    """Copy one referenced file (and, for text, its own references) under `staging`."""
    source = _resolve(path, base)
    target = staged.get(source)
    if target is not None:
        return target
    target = staging / str(source).lstrip("/")
    linked = _link_in_parents(target, staging)
    if linked is not None:
        # Under a linked companion directory: copying here would write through
        # the link into the source tree. Read the file in place (like an
        # unstaged input; the farm needs the same absolute path anyway).
        logger("lsf").warning(
            "%s lies under the linked companion directory %s; "
            "it is referenced in place, not staged", source, linked)
        staged[source] = source
        return source
    target.parent.mkdir(parents=True, exist_ok=True)
    staged[source] = target  # before the rewrite, so an include cycle terminates
    if not source.is_file():
        return target
    _copy_into_place(source, target)
    # copy2 keeps the source's mode, and a locked PDK is 0444: the staged copy
    # must stay writable to its owner, so an include rewrite can replace it.
    target.chmod(stat.S_IMODE(target.stat().st_mode) | stat.S_IRUSR | stat.S_IWUSR)
    if follow:
        doc = parse_spice(source)
        directives = [
            *doc.directives(),
            *(d for sub in doc.subckts() for d in sub.directives()),
        ]
        references = [
            d for d in directives
            if (d.name in ("include", "inc") and len(d.args) >= 1)
            or (d.name == "lib" and len(d.args) >= 2)
        ]
        references.sort(key=lambda d: d.line)
        rewritten: list[tuple[spice_tools.Directive, str]] = []
        for directive in references:
            raw = directive.args[0]
            filename = (
                raw[1:-1]
                if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]
                else raw)
            staged_path = _stage(Path(filename), staging, staged, True, source.parent)
            keyword_end = (
                len(directive.source) - len(directive.source.lstrip())
                + 1 + len(directive.name))
            at = directive.source.find(raw, keyword_end)
            if at < 0:
                # Never leave a staged file pointing at the submit host's copy.
                raise ConfigError(
                    f"cannot stage {source}: the .{directive.name} at line "
                    f"{directive.line} does not spell its file as {raw}")
            rewritten.append((
                directive,
                directive.source[:at]
                + _replacement(raw, staged_path)
                + directive.source[at + len(raw):]))
        # Companions are scanned in the text already read for the include
        # rewrite, after the includes themselves are staged as real copies.
        _stage_companions(doc.source, source, staging)
        lines = doc.source.splitlines(keepends=True)
        for directive, new_source in sorted(
                rewritten, key=lambda event: event[0].line, reverse=True):
            lines[directive.line - 1:directive.end_line] = [new_source]
        rebuilt = "".join(lines)
        data = target.read_bytes()
        codec = "utf-8" if data == doc.source.encode("utf-8") else "latin-1"
        if data != doc.source.encode(codec):
            raise ConfigError(f"cannot stage {source}: not a plain text SPICE file")
        if rebuilt != doc.source:
            if target.is_symlink():
                raise ConfigError(
                    f"cannot stage {source}: the staged copy is a link; "
                    "refusing to write through it")
            target.write_bytes(rebuilt.encode(codec))
    return target


def _replacement(token: str, target: Path) -> str:
    """`target` spelled with the original token's quotes, if it had any."""
    if len(token) >= 2 and token[0] in "\"'" and token[-1] == token[0]:
        return f"{token[0]}{target}{token[-1]}"
    return str(target)


def _rewrite_text(text: str, staging: Path, staged: dict[Path, Path],
                  base: Path) -> str:
    lines = []
    for line in text.splitlines(keepends=True):
        pieces, cursor = [], 0
        for start, end, path, follow in _references(line):
            target = _stage(path, staging, staged, follow, base)
            pieces.append(line[cursor:start])
            pieces.append(_replacement(line[start:end], target))
            cursor = end
        pieces.append(line[cursor:])
        lines.append("".join(pieces))
    return "".join(lines)


def stage_inputs(text: str, staging: Path,
                 staged: dict[Path, Path] | None = None,
                 base: Path | None = None) -> str:
    """Copy every file a deck references under `staging` and point the deck there.

    Staged copies keep each file's absolute layout and their own include lines
    are rewritten the same way, so both relative and absolute includes resolve
    on the worker. `staged` memoizes the copies across a probe's retry decks.
    """
    return _rewrite_text(text, staging, {} if staged is None else staged,
                         Path.cwd() if base is None else base)


def absolute_inputs(text: str, base: Path | None = None) -> str:
    """Point every referenced file at its absolute path, copying nothing.

    The unstaged alternative to `stage_inputs`: a relative reference resolves
    against `base` (the submit host's working directory by default, exactly
    as staging resolves it), quotes are kept, and the files stay where they
    are. The worker must see the same absolute paths, and a model file's own
    includes resolve beside the original.
    """
    base = Path.cwd() if base is None else base
    lines = []
    for line in text.splitlines(keepends=True):
        pieces, cursor = [], 0
        for start, end, path, _follow in _references(line):
            resolved = _resolve(path, base)
            if is_local_asset_fallback(resolved):
                # A host-local alias under the submit host's temp directory:
                # no execution host can read it, and this unstaged path
                # copies nothing that could fix that.
                raise ConfigError(
                    f"stage_inputs = false cannot reference the host-local "
                    f"aliased input {resolved}: it lives in this host's "
                    "private temp fallback (the umbrella root contains "
                    "characters the simulator cannot take in a path), which "
                    "execution hosts cannot read. Enable stage_inputs or "
                    "move the run root to a path without those characters")
            pieces.append(line[cursor:start])
            pieces.append(_replacement(line[start:end], resolved))
            cursor = end
        pieces.append(line[cursor:])
        lines.append("".join(pieces))
    return "".join(lines)


def prepare_request(directory: Path, job: ProbeJob, settings: LsfSettings, *,
                    simulator_id: str, backend_identity: str,
                    simulator_args: Sequence[str] = (),
                    deck_timeout_min: float | None = None,
                    cancel: CancelToken | None = None) -> dict:
    """Stage the job's decks under `directory` and write `request.json`.

    Shared by the one-job-per-probe executor and the pilot executor so both
    send the exact same request for a probe. `directory` must already exist.
    """
    staging = directory / "inputs" / "root"
    staged: dict[Path, Path] = {}
    edges = []
    for edge in job.decks:
        raise_if_cancelled(cancel)
        attempts, tstop = [], None
        for _ in range(job.retry_count() + 1):
            raise_if_cancelled(cancel)
            deck = job.make_deck(edge, tstop)
            text = (stage_inputs(deck.text, staging, staged)
                    if settings.stage_inputs else absolute_inputs(deck.text))
            attempts.append({
                "text": text, "n_stages": deck.n_stages, "tstop_s": deck.tstop_s,
                "names": list(deck.names), "optional": list(deck.optional),
                "derate": deck.derate,
                "tran_step_ps": deck.tran_step_ps,
                "measures": [measure_to_json(m) for m in deck.measures],
                "waveform": [signal_to_json(s) for s in deck.waveform],
                "sha256": hashlib.sha256(text.encode()).hexdigest()})
            tstop = deck.tstop_s * 2
        edges.append({"edge": edge, "attempts": attempts})
    request = {"version": REQUEST_VERSION, "key": job.key,
               "backend": job.backend_identity or backend_identity,
               "simulator": job.simulator_identity or simulator_id,
               "edges": edges}
    sim_args = job.simulator_args or tuple(simulator_args)
    if sim_args:
        request["simulator_args"] = list(sim_args)
    timeout = (job.deck_timeout_min if job.deck_timeout_min is not None
               else deck_timeout_min)
    if timeout is not None:
        request["deck_timeout_min"] = float(timeout)
    _write_atomic(directory / "request.json", json.dumps(request, indent=2))
    return request


def validate_response(job: ProbeJob, request: dict, path: Path, *,
                      backend_identity: str, simulator_id: str
                      ) -> tuple[dict[str, EdgeOutcome], str]:
    """The response's edges and host, after checking it answers this request."""
    try:
        response = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise SimulationFailed(f"the LSF response is unreadable: {error}") from None
    return validate_response_doc(
        job, request, response, backend_identity=backend_identity,
        simulator_id=simulator_id)


def validate_response_doc(job: ProbeJob, request: dict, response: object, *,
                          backend_identity: str, simulator_id: str
                          ) -> tuple[dict[str, EdgeOutcome], str]:
    """Validate an already-parsed response document for `request`."""
    if not isinstance(response, dict) or response.get("version") != RESPONSE_VERSION:
        raise SimulationFailed("the LSF response has an unknown version")
    if response.get("key") != job.key:
        raise SimulationFailed(
            f"the LSF response does not answer probe {job.key}: "
            f"{response.get('key')!r}")
    backend = job.backend_identity or backend_identity
    simulator = job.simulator_identity or simulator_id
    if backend and response.get("backend") != backend:
        raise SimulationFailed(
            f"the LSF response came from another backend: {response.get('backend')!r}")
    if simulator and response.get("simulator") != simulator:
        raise SimulationFailed(
            f"the LSF response came from another simulator: "
            f"{response.get('simulator')!r}")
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
        names = set(submitted["names"])
        optional = set(submitted.get("optional", ()))
        if (not isinstance(values, dict) or not set(values) <= names
                or not names - optional <= set(values)):
            raise SimulationFailed(
                f"the LSF response's {edge} measurements do not match the deck")
        for value in values.values():
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value)):
                raise SimulationFailed(
                    f"the LSF response's {edge} measurements are not finite numbers")
        deck = Deck(text=submitted["text"], edge=edge,
                    n_stages=submitted["n_stages"], tstop_s=submitted["tstop_s"],
                    names=tuple(submitted["names"]), derate=submitted["derate"],
                    tran_step_ps=submitted["tran_step_ps"],
                    measures=tuple(measure_from_json(m)
                                   for m in submitted.get("measures", ())),
                    optional=tuple(submitted.get("optional", ())))
        runs = item.get("runs", 1)
        seconds = item.get("seconds", 0.0)
        if (isinstance(runs, bool) or not isinstance(runs, int) or runs < 1):
            raise SimulationFailed(
                f"the LSF response's {edge} run count is not a positive integer")
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds < 0):
            raise SimulationFailed(
                f"the LSF response's {edge} runtime is not a finite number")
        edges[edge] = EdgeOutcome(deck, SimulationOutput(
            values, "", float(seconds), runs))
    host = response.get("host")
    return edges, host if isinstance(host, str) else ""


class _StatusWaiter:
    __slots__ = ("deadline", "error", "event", "job_id", "result")

    def __init__(self, job_id: str, deadline: float | None = None) -> None:
        self.job_id = job_id
        self.deadline = deadline
        self.event = threading.Event()
        self.result: tuple[str, str] | None = None
        self.error: BaseException | None = None


class _BatchStatusPoller:
    """Coalesces every probe job's status poll into one batched call per interval.

    Concurrent run_probe calls wait for a poll round; each round asks the
    scheduler for all outstanding job ids in one `Scheduler.statuses` call
    (or a looping fallback for third-party schedulers).  A job is never
    polled more often than `poll_interval_s`.
    """

    def __init__(self, scheduler, poll_interval_s: float,
                 clock: Callable[[], float], sleep: Callable[[float], None]) -> None:
        self._scheduler = scheduler
        self._interval = max(0.0, float(poll_interval_s))
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._waiters: list[_StatusWaiter] = []
        self._thread: threading.Thread | None = None
        self._last_poll: float | None = None
        self._closed = False

    def close(self) -> None:
        with self._cv:
            self._closed = True
            for waiter in self._waiters:
                if not waiter.event.is_set():
                    waiter.error = RuntimeError("the LSF executor is closed")
                    waiter.event.set()
            self._waiters.clear()
            self._cv.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def status(self, job_id: str, cancel: CancelToken | None = None, *,
               deadline: float | None = None) -> tuple[str, str]:
        waiter = _StatusWaiter(job_id, deadline)
        with self._cv:
            if self._closed:
                raise RuntimeError("the LSF executor is closed")
            self._waiters.append(waiter)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._loop, daemon=True,name="lsf-status-poller")
                self._thread.start()
            self._cv.notify_all()
            try:
                while not waiter.event.is_set():
                    # The waiter may already be in a blocked bjobs call.
                    if self._closed:
                        raise RuntimeError("the LSF executor is closed")
                    raise_if_cancelled(cancel)
                    timeout = 0.02
                    if deadline is not None:
                        timeout = min(timeout, deadline - self._clock())
                        if timeout <= 0:
                            raise TimeoutError("timed out waiting for the LSF status poll")
                    self._cv.wait(timeout)
            finally:
                if not waiter.event.is_set() and waiter in self._waiters:
                    self._waiters.remove(waiter)
                    self._cv.notify_all()
        if waiter.error is not None:
            raise waiter.error
        return waiter.result if waiter.result is not None else (UNKNOWN, "")

    def _loop(self) -> None:
        real_clock = (self._sleep is _REAL_SLEEP
                      and self._clock is _REAL_MONOTONIC)
        while True:
            with self._cv:
                if self._closed:
                    return
                if not self._waiters:
                    self._cv.wait(0.2)
                    continue
                now = self._clock()
                expired = [
                    waiter for waiter in self._waiters
                    if waiter.deadline is not None and waiter.deadline <= now]
                if expired:
                    for waiter in expired:
                        if not waiter.event.is_set():
                            waiter.error = TimeoutError(
                                "timed out waiting for the LSF status poll")
                            waiter.event.set()
                    self._waiters = [
                        waiter for waiter in self._waiters
                        if waiter.deadline is None or waiter.deadline > now]
                    self._cv.notify_all()
                    continue
                wait_s = 0.0
                if self._last_poll is not None and self._interval > 0:
                    due = self._last_poll + self._interval
                    if now < due:
                        wait_s = due - now
                if wait_s > 0:
                    deadlines = [
                        waiter.deadline for waiter in self._waiters
                        if waiter.deadline is not None]
                    if deadlines:
                        wait_s = min(wait_s, min(deadlines) - now)
                    if real_clock:
                        self._cv.wait(timeout=min(wait_s, 0.2))
                        continue
                else:
                    batch, self._waiters = self._waiters, []
                    poll_time = now
            if wait_s > 0:
                self._sleep(wait_s)
                continue
            ids = list(dict.fromkeys(w.job_id for w in batch))
            try:
                results = scheduler_statuses(self._scheduler, ids)
            except BaseException as error:  # noqa: BLE001 - handed to waiters
                for waiter in batch:
                    if not waiter.event.is_set():
                        waiter.error = error
                        waiter.event.set()
            else:
                for waiter in batch:
                    if waiter.event.is_set():
                        continue
                    if self._closed:
                        waiter.error = RuntimeError("the LSF executor is closed")
                    else:
                        value = results.get(waiter.job_id)
                        if value is None:
                            waiter.error = SimulationFailed(
                                f"bjobs gave no status for job {waiter.job_id}")
                        else:
                            waiter.result = value
                    waiter.event.set()
            with self._cv:
                self._last_poll = poll_time
                self._cv.notify_all()


class LsfExecutor(ProbeExecutor):
    """Run an admitted probe's edge decks as one LSF job.

    The coordinator still owns cache lookup, admission, validation and
    publication: this executor only hands the decks to the farm and brings
    their artifacts back. Scheduler metadata stays in `FarmStats`.
    """

    def __init__(self, settings: LsfSettings, *, simulator_id: str = "",
                 backend_identity: str = "",
                 simulator_args: Sequence[str] = (),
                 deck_timeout_min: float | None = None,
                 scheduler: Scheduler | None = None,
                 study_id: str | None = None, client: ComputeClient | None = None,
                 explain_pending: bool = False, work_dir: Path | None = None,
                 sleep: Callable[[float], None] | None = None,
                 clock: Callable[[], float] | None = None,
                 log_flush_s: float | None = None) -> None:
        self.settings = settings
        self._work_dir = (Path(work_dir) if work_dir is not None else
                          current_run_paths().farm_dir)
        # Only the doctor turns this on: studies never pay for the extra
        # bjobs calls a pending explanation needs.
        self.explain_pending = explain_pending
        self.simulator_id = simulator_id
        self.backend_identity = backend_identity
        self.simulator_args = tuple(simulator_args)
        self.deck_timeout_min = (None if deck_timeout_min is None
                                 else float(deck_timeout_min))
        self.scheduler = scheduler if scheduler is not None else LsfScheduler()
        self.study_id = study_id or uuid.uuid4().hex[:8]
        self.sleep = time.sleep if sleep is None else sleep
        self.clock = time.monotonic if clock is None else clock
        self.log_flush_s = LOG_FLUSH_S if log_flush_s is None else float(log_flush_s)
        self._prefix = f"{_PREFIX}{self.study_id}-"
        # The farm cap is a slot in the run's compute budget. With no shared
        # client (a direct construction) this executor keeps today's private
        # cap of `settings.max_jobs` out of the same rule.
        self._client = (client if client is not None else
                        ComputeBudget(farm=settings.max_jobs).client(
                            "lsf", interactive=False))
        # Local preparation (deck building, staging, hashing) is CPU work on
        # this machine: bound it to all but one core however wide the farm
        # cap is, so a 32-job study cannot stampede a small VM's GIL.
        self._prep_slots = threading.BoundedSemaphore(
            max(1, (os.cpu_count() or 1) - 1))
        self._closed = False
        self._status_poller = _BatchStatusPoller(
            self.scheduler, self.settings.poll_interval_s, self.clock, self.sleep)
        # Not 0.0: time.monotonic counts from boot, so the first job must clean up
        # even on a host booted less than CLEANUP_INTERVAL_S ago.
        self._last_cleanup = -math.inf

    # A study may run several sweep points against this one executor at once;
    # the farm slot is what keeps pending plus running jobs at the cap.
    allows_concurrent_points = True

    @property
    def max_jobs(self) -> int:
        return self.settings.max_jobs

    # -- the ProbeExecutor interface ------------------------------------------

    def run_probe(self, job: ProbeJob, work_dir: Path, *,
                  progress: Callable[[str], None] | None = None,
                  cancel: CancelToken | None = None) -> ProbeOutcome:
        if self._closed:
            raise RuntimeError("the LSF executor is closed")
        raise_if_cancelled(cancel)
        with self._client.slot(FARM, cancel):
            return self._run(job, work_dir, progress, cancel)

    def close(self) -> None:
        self._closed = True
        self._status_poller.close()

    # -- one job --------------------------------------------------------------

    def _run(self, job: ProbeJob, work_dir: Path,
             progress: Callable[[str], None] | None,
             cancel: CancelToken | None) -> ProbeOutcome:
        try:
            directory, name, request = self._prepare(job, cancel)
        except OSError as error:
            raise SimulationFailed(f"cannot prepare the LSF job: {error}") from None
        submitted_flag = [False]
        try:
            return self._run_job(job, work_dir, progress, cancel, directory, name, request,
                                 submitted_flag)
        except SimulationFailed as error:
            if isinstance(error, Cancelled):
                raise
            # A submission that never happened has no job and no `-oo` log
            # to wait for.
            submit_failed = not submitted_flag[0]
            if not submit_failed:
                # LSF flushes `-oo` output asynchronously (and `bkill` is
                # async): give the scheduler log a bounded window to become
                # visible on the shared filesystem before packratting. The
                # job directory stays intact either way; when the log never
                # arrives its path is named in error.log_paths below, where
                # LSF will still deliver it.
                self._wait_for_scheduler_log(
                    directory, cancel,
                    self.clock() + self._flush_window_s(self.settings.grace_s))
            # Packrat what the worker left behind: its failed/attempt decks
            # and logs, plus the scheduler log and the request/response pair.
            # A plain <edge>.sp / waveform from a *rejected* response is never
            # copied (the run that produced it was refused), but the failed
            # job's own .failed.* and .attempt* artifacts always come back.
            result_dir = directory / "result"
            try:
                if result_dir.is_dir():
                    for path in sorted(result_dir.iterdir()):
                        if not path.is_file():
                            continue
                        if ".failed." in path.name or ".attempt" in path.name \
                                or path.name.endswith(".log"):
                            shutil.copy2(path, work_dir / path.name)
            except OSError:
                pass
            # Only a non-empty log counts as arrived: an empty placeholder
            # LSF created but has not flushed yet must not be copied into
            # work_dir and ranked first among the logs.
            copied_scheduler = (
                not submit_failed
                and self._nonempty_file(directory / "scheduler.log")
                and self._copy_best_effort(
                    directory / "scheduler.log", work_dir / "scheduler.log"))
            self._copy_best_effort(directory / "request.json",
                                   work_dir / "farm_request.json")
            self._copy_best_effort(directory / "response.json",
                                   work_dir / "farm_response.json")
            if copied_scheduler:
                error.log_paths.insert(0, work_dir / "scheduler.log")
            elif not submit_failed:
                # Not copied (the flush never arrived in time): name where
                # LSF will still deliver it, in the kept job directory.
                error.log_paths.append(directory / "scheduler.log")
            raise

    def _run_job(self, job: ProbeJob, work_dir: Path,
                 progress: Callable[[str], None] | None, cancel: CancelToken | None,
                 directory: Path, name: str, request: dict,
                 submitted_flag: list[bool]) -> ProbeOutcome:
        timeout_s = job.timeout_s or self.settings.timeout_s
        spec = job_spec(self.settings, name=name,
                        command=("/bin/sh", str(directory / "job.sh")),
                        directory=directory, timeout_s=timeout_s)
        submitted = self.clock()
        raise_if_cancelled(cancel)
        job_id = self._submit(spec, name, cancel)
        submitted_flag[0] = True
        owned_live = True
        try:
            self._say(progress, f"LSF job {job_id}: submitted as {name}")
            reported_name = name
            run_start = done_at = None
            deadline = submitted + timeout_s
            last_status = None
            purged = False
            pending_reason_text = None
            pending_asked_at = None
            response_path = directory / "response.json"

            def timeout_failure() -> SimulationFailed:
                still_pending = (
                    f" still pending: {pending_reason_text}"
                    if last_status == PENDING and pending_reason_text else "")
                return SimulationFailed(
                    f"LSF job {job_id} timed out after {timeout_s:g} s "
                    f"(queue wait included){still_pending}; "
                    f"see {directory / 'scheduler.log'}")

            while True:
                if cancel is not None and cancel.cancelled:
                    raise Cancelled("cancelled")
                if self.clock() >= deadline:
                    # A job can finish between the last poll and the deadline:
                    # its response decides, not a poll we no longer make.
                    if not response_path.is_file():
                        raise timeout_failure()
                    owned_live = False
                    done_at = self.clock()
                    break
                try:
                    status, reported = self._status(job_id, cancel, deadline=deadline)
                except Cancelled:
                    raise
                except TimeoutError:
                    if not response_path.is_file():
                        raise timeout_failure() from None
                    owned_live = False
                    done_at = self.clock()
                    break
                except SimulationFailed as error:
                    if self.clock() >= deadline:
                        raise SimulationFailed(
                            f"LSF job {job_id}: status could not be read before the "
                            f"deadline: {error}") from None
                    self._wait_poll(cancel, max_s=deadline - self.clock())
                    continue
                if reported:
                    reported_name = reported
                if reported_name and not reported_name.startswith(self._prefix):
                    owned_live = False
                    raise SimulationFailed(
                        f"LSF job {job_id} does not belong to this study "
                        f"(the scheduler reports {reported_name!r}); not touching it")
                if status == RUNNING and run_start is None:
                    run_start = self.clock()
                    self._say(progress, f"LSF job {job_id}: running")
                elif status == PENDING:
                    if last_status != PENDING:
                        self._say(progress, f"LSF job {job_id}: queued")
                    if self.explain_pending:
                        now = self.clock()
                        if (pending_asked_at is None
                                or now - pending_asked_at >= PENDING_REASON_INTERVAL_S):
                            pending_asked_at = now
                            reason = self._pending_reason(job_id, cancel)
                            if reason and reason != pending_reason_text:
                                pending_reason_text = reason
                                self._say(progress,
                                          f"LSF job {job_id}: pending: {reason}")
                last_status = status
                if status in (DONE, GONE):
                    owned_live = False
                    # Finished LSF jobs are commonly purged at once; either way, the
                    # result is the response file, not the scheduler's word.
                    done_at = self.clock()
                    purged = status == GONE
                    if purged:
                        self._say(progress, f"LSF job {job_id}: finished (already purged)")
                    break
                if status == FAILED:
                    raise SimulationFailed(
                        f"LSF job {job_id} ended with status {status}; "
                        f"see {directory / 'scheduler.log'}")
                self._wait_poll(cancel, max_s=max(0.0, deadline - self.clock()))

        except BaseException:
            if owned_live:
                self._kill_owned(job_id, name)
            raise

        # A scheduler DONE is not a result: wait for the response to become
        # visible on the shared filesystem, whether the job finished or was purged.
        grace_end = self.clock() + self.settings.grace_s
        while not response_path.is_file():
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            if self.clock() >= grace_end:
                how = ("was purged before its response became visible"
                       if purged else "finished but wrote no response")
                raise SimulationFailed(
                    f"LSF job {job_id} {how} after {self.settings.grace_s:g} s; "
                    f"see {directory / 'scheduler.log'}")
            self._wait_poll(cancel, max_s=grace_end - self.clock())
        edges, host = self._validate(job, request, response_path)
        try:
            self._copy_back(directory / "result", work_dir)
        except OSError as error:
            raise SimulationFailed(
                f"cannot copy the LSF job's artifacts back: {error}") from None
        received = self.clock()
        # `response.json` is written before the worker exits, but LSF flushes
        # the `-oo` scheduler log asynchronously after exit: wait out the
        # remaining grace (bounded by the short flush timeout) for a
        # non-empty log before copying it and removing the job directory,
        # or the log is lost with the directory. Transfer time above stays
        # the response's visibility lag, unpolluted by this wait.
        self._wait_for_scheduler_log(
            directory, cancel,
            min(grace_end, self.clock()
                + self._flush_window_s(grace_end - self.clock())))
        # The scheduler log and the exact request/response pair ride along, so
        # a published probe dir carries its farm provenance files too.
        self._copy_best_effort(directory / "scheduler.log",
                               work_dir / "scheduler.log")
        self._copy_best_effort(directory / "request.json",
                               work_dir / "farm_request.json")
        self._copy_best_effort(directory / "response.json",
                               work_dir / "farm_response.json")
        # A job whose RUN was never observed (the poll interval outlasted it)
        # reports its whole life as runtime and no queue wait.
        started = submitted if run_start is None else run_start
        stats = FarmStats(
            job_id=job_id, submit_name=name,
            queue_wait_s=started - submitted, runtime_s=done_at - started,
            transfer_s=received - done_at, host=host)
        self._say(progress, f"LSF {stats.text()}")
        shutil.rmtree(directory, ignore_errors=True)
        return ProbeOutcome(edges, farm=stats)

    def _wait_poll(self, cancel: CancelToken | None,
                   max_s: float | None = None) -> None:
        """Sleep one poll interval, waking at once when `cancel` fires.

        `max_s` clamps the sleep so a wait bounded by a deadline never
        oversleeps it by a whole poll interval; a non-positive budget
        returns at once without sleeping.

        Only the real clock sleeps this way: a test-injected `sleep` keeps
        being called, so scripted tests observe the same pauses as before.
        """
        duration = self.settings.poll_interval_s
        if max_s is not None:
            duration = min(duration, max(0.0, max_s))
            if duration <= 0:
                return
        if cancel is not None and self.sleep is _REAL_SLEEP:
            cancel.wait(duration)
        elif self.sleep is _REAL_SLEEP:
            time.sleep(duration)
        else:
            self.sleep(duration)

    def _flush_window_s(self, remaining_s: float) -> float:
        """The post-exit log-flush wait: at most the remaining grace period
        and at most the short flush timeout."""
        return max(0.0, min(remaining_s, self.log_flush_s))

    @staticmethod
    def _nonempty_file(path: Path) -> bool:
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def _wait_for_scheduler_log(self, directory: Path,
                                cancel: CancelToken | None,
                                deadline: float) -> bool:
        """Wait until `directory/scheduler.log` is present and non-empty.

        Bounded by `deadline` on this executor's clock and, because a
        scripted test clock may never advance while its `sleep` is a no-op,
        by an iteration cap derived from the poll interval and the window
        (a fake clock then terminates in a bounded number of polls instead
        of spinning). Returns whether a non-empty log arrived. Cancellation
        raises `Cancelled`, as the other waits do.
        """
        log = directory / "scheduler.log"
        if self._nonempty_file(log):
            return True
        window = max(0.0, deadline - self.clock())
        interval = self.settings.poll_interval_s
        max_polls = int(window / interval) + 2 if interval > 0 else 2
        polls = 0
        while polls < max_polls:
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            if self.clock() >= deadline:
                break
            polls += 1
            self._wait_poll(cancel, max_s=deadline - self.clock())
            if self._nonempty_file(log):
                return True
        return self._nonempty_file(log)

    def _pending_reason(self, job_id: str,
                        cancel: CancelToken | None = None) -> str | None:
        """The scheduler's pending reason when it can give one, else None.

        Site schedulers and test doubles predate the query; one without it
        simply explains nothing.
        """
        fn = getattr(self.scheduler, "pending_reason", None)
        if fn is None:
            return None
        if cancel is not None and _accepts_keyword(fn, "cancel"):
            return fn(job_id, cancel=cancel)
        return fn(job_id)

    def _status(self, job_id: str,
                cancel: CancelToken | None = None,
                *, deadline: float | None = None) -> tuple[str, str]:
        return self._status_poller.status(job_id, cancel=cancel, deadline=deadline)

    def _find(self, name: str, cancel: CancelToken | None = None) -> str | None:
        if cancel is not None and _accepts_keyword(self.scheduler.find, "cancel"):
            return self.scheduler.find(name, cancel=cancel)
        return self.scheduler.find(name)

    def _submit(self, spec: JobSpec, name: str,
                cancel: CancelToken | None = None) -> str:
        try:
            if cancel is not None and _accepts_keyword(self.scheduler.submit, "cancel"):
                return self.scheduler.submit(spec, cancel=cancel)
            return self.scheduler.submit(spec)
        except Cancelled:
            try:
                # bsub may have accepted the job before seeing the cancellation.
                found = self._find(name)
                if found is not None:
                    self._kill_owned(found, name)
            except SimulationFailed as error:
                logger("lsf").warning("could not check cancelled submission %s: %s", name, error)
            raise
        except SimulationFailed:
            # bsub may have reached LSF before the call failed: adopt the job
            # instead of submitting it twice.
            try:
                found = self._find(name, cancel)
            except SimulationFailed:
                found = None
            if found is not None:
                logger("lsf").warning(
                    "bsub failed but job %s exists; adopting it instead of resubmitting",
                    found)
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

    def _prepare(self, job: ProbeJob,
                 cancel: CancelToken | None = None) -> tuple[Path, str, dict]:
        """Write the request, the staged inputs and the job script.

        Runs under the bounded prep semaphore, so local CPU work stays
        within the machine; the wait for a slot wakes at once on cancel.
        """
        while not self._prep_slots.acquire(timeout=0.05):
            if cancel is not None and cancel.wait(0.05):
                raise Cancelled("cancelled")
            raise_if_cancelled(cancel)
        try:
            return self._prepare_job(job, cancel)
        finally:
            self._prep_slots.release()

    def _prepare_job(self, job: ProbeJob,
                     cancel: CancelToken | None = None) -> tuple[Path, str, dict]:
        now = self.clock()
        if now - self._last_cleanup > CLEANUP_INTERVAL_S:
            self._last_cleanup = now
            _remove_stale_jobs(self._work_dir)
        self._work_dir.mkdir(parents=True, exist_ok=True)
        name = f"{self._prefix}{job.key[:8]}-{uuid.uuid4().hex[:6]}"
        directory = self._work_dir / name
        directory.mkdir(parents=True, exist_ok=True)
        # A private job directory: request, inputs and response are the study's.
        # Unstaged jobs reference the original files by absolute path instead
        # and need no inputs tree; the originals' own includes resolve beside
        # them on the worker.
        directory.chmod(0o700)
        request = prepare_request(
            directory, job, self.settings, simulator_id=self.simulator_id,
            backend_identity=self.backend_identity,
            simulator_args=self.simulator_args,
            deck_timeout_min=self.deck_timeout_min, cancel=cancel)
        self._write_environment(directory)
        script = directory / "job.sh"
        forwarded = [name for name in dict.fromkeys(
            ("PATH", "HOME", "PYTHONPATH", *self.settings.env)) if name in os.environ]
        assignments = " ".join(f'{name}="${{{name}:-}}"' for name in forwarded)
        script.write_text("\n".join([
            "#!/bin/sh",
            "set -eu",
            f"cd {shlex.quote(str(directory))}",
            "if [ -f worker-env.sh ]; then . ./worker-env.sh; fi",
            # A clean environment: only the runtime essentials and the
            # explicitly configured names reach the worker, whatever LSF
            # forwarded to this shell.
            f"exec env -i {assignments} {shlex.quote(sys.executable)} "
            "-m longhaul.farm_worker request.json response.json",
        ]) + "\n")
        script.chmod(0o700)
        return directory, name, request

    def _write_environment(self, directory: Path) -> None:
        """The configured variables' values, in a private file, never in job.sh."""
        path = directory / "worker-env.sh"
        lines = [f"{name}={shlex.quote(os.environ[name])}"
                 for name in self.settings.env if name in os.environ]
        path.write_text("\n".join(lines) + ("\n" if lines else ""))
        path.chmod(0o600)

    def _validate(self, job: ProbeJob, request: dict,
                  path: Path) -> tuple[dict[str, EdgeOutcome], str]:
        """The response's edges and host, after checking it answers this request."""
        return validate_response(
            job, request, path, backend_identity=self.backend_identity,
            simulator_id=self.simulator_id)

    @staticmethod
    def _copy_best_effort(source: Path, destination: Path) -> bool:
        """Copy one packrat file, returning whether it landed (never raises)."""
        try:
            if source.is_file():
                shutil.copy2(source, destination)
                return True
        except OSError:
            pass
        return False

    @staticmethod
    def _copy_back(source: Path, work_dir: Path) -> None:
        if not source.is_dir():
            return
        for path in source.iterdir():
            if path.is_file():
                shutil.copy2(path, work_dir / path.name)

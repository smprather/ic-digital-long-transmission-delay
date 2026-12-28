"""Diagnose a config: its paths, the full load, a local sample probe, and
when LSF is enabled the same probe as a real farm job beside the local one.

Every finding is a `Check` (`ok`, `warn` or `FAIL`, FAILs with a hint) or a
plain section/progress string, handed to `emit` in order. The sample probe
never touches the probe cache: it is built with `probe_job` and run through
an executor into a temporary staging directory, so a second doctor run
simulates again.
"""

import contextlib
import dataclasses
import os
import shlex
import shutil
import tempfile
import time
import tomllib
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from longhaul.config import ConfigError, load_config
from longhaul.errors import Cancelled, RouteError, SimulationFailed
from longhaul.execution import LocalExecutor, ProbeOutcome, _lsf_executor
from longhaul.farm_worker import PILOT_LIFETIME_CAP_S
from longhaul.liberty import find_libraries, liberty_pool_plan
from longhaul.logging_setup import logger
from longhaul.lsf import (
    _COMPANION_OPTION,
    DONE,
    FAILED,
    GONE,
    LsfScheduler,
    job_spec,
    scheduler_status_details,
    stage_inputs,
    submit_argv,
)
from longhaul.model import default_route, end_spec
from longhaul.ngspice import CancelToken
from longhaul.outputs import format_si
from longhaul.probe import probe_job
from longhaul.run_dir import RunPaths, current_run_paths
from longhaul.tech import load_tech

JOB_NAME_PLACEHOLDER = "<job name>"
# How a killed job reads in the bkill check: LSF's own words.
KILLED_STATES = {"failed": "EXIT", "done": "DONE", "gone": "no longer listed"}

# Filesystem types an execution host can usually see. A work_dir on anything
# else is probably a local disk the farm cannot reach.
NETWORK_FS = {"nfs", "nfs4", "cifs", "smb", "smb3", "glusterfs", "ceph",
              "lustre", "gpfs", "beegfs", "ocfs2", "gfs2", "autofs"}

SCHEDULER_COMMANDS = ("bsub", "bjobs", "bkill")

MATCH_TOLERANCE_PCT = 0.1


@dataclass(frozen=True)
class Check:
    """One doctor finding: `ok`, `warn` or `FAIL`, with a hint for failures."""

    status: str
    text: str
    hint: str = ""


def _named_paths(value: object, prefix: str = "") -> Iterator[tuple[str, Path]]:
    """Every `Path` in a config value, with its dotted field key."""
    if isinstance(value, Path):
        yield prefix, value
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            key = f"{prefix}.{f.name}" if prefix else f.name
            yield from _named_paths(getattr(value, f.name), key)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _named_paths(item, f"{prefix}.{key}")
    elif isinstance(value, (tuple, list)):
        for i, item in enumerate(value):
            yield from _named_paths(item, f"{prefix}[{i}]")


def _bytes(n: int) -> str:
    """A byte count at three significant digits, e.g. `1.23 GB`."""
    for scale, suffix in ((1e12, "TB"), (1e9, "GB"), (1e6, "MB"), (1e3, "kB")):
        if n >= scale:
            return f"{n / scale:.3g} {suffix}"
    return f"{n} B"


def _liberty_memory(cfg, ok, warn) -> None:
    """Report the Liberty parse pool and each file's memory estimate."""
    paths = [path for path, _vth in find_libraries(cfg)]
    plan = liberty_pool_plan(paths, cfg.liberty_workers or None,
                             cfg.liberty_skip_kinds)
    available_text = (_bytes(plan.available)
                      if plan.available is not None else "unknown")
    ok(f"Liberty pool: {plan.pool} of {len(paths)} files "
       f"(largest estimated peak {_bytes(plan.largest_peak)}, "
       f"available memory {available_text})")
    ok(f"Liberty skip_kinds: {', '.join(cfg.liberty_skip_kinds) or '(none)'}")
    growth = plan.growth
    if growth is not None:
        ok(f"Liberty memory ceiling: {_bytes(plan.ceiling or 0)} "
           f"({_bytes(plan.held)} held + 90% of available), "
           f"{_bytes(growth)} for parsing")
    if plan.fitted is not None and plan.pool > plan.fitted:
        warn(f"[liberty] workers pins {plan.pool} parallel parses; only "
             f"{plan.fitted} fit in available memory",
             "set [liberty] workers = 0 (a pin cannot raise the ceiling)")
    streamed = {f.path for f in plan.streamed}
    for f in plan.files:
        text = (f"Liberty {f.path.name}: estimated peak {_bytes(f.upper)}, "
                f"{_bytes(f.floor)} to hold it whole")
        if f.path in streamed:
            ok(f"{text}; streams, holding only the cells cells.regex selects "
               f"(more than the {_bytes(growth or 0)} left for parsing)")
        elif growth is not None and f.upper > growth:
            warn(f"{text}; may not fit the {_bytes(growth)} left for parsing",
                 "the estimate assumes every cell is selected: try it, or run "
                 "on a host with more memory")
        else:
            ok(text)


def _identity_line(identity: str) -> str:
    """One line of a tool identity: a banner's first real line, plus its
    `sha256=...` token when the identity carries one."""
    first = next((line.strip(" *") for line in identity.splitlines()
                  if line.strip(" *")), identity.strip())
    if "sha256=" in identity and "sha256=" not in first:
        digest = identity.split("sha256=", 1)[1].split()[0]
        return f"{first} (sha256={digest})"
    return first


def _mounts_text() -> str:
    try:
        return Path("/proc/mounts").read_text()
    except OSError:
        return ""


def _fs_type(path: Path, mounts_text: str) -> str | None:
    """The filesystem type of the longest mount prefix covering `path`."""
    best: str | None = None
    best_len = -1
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mount = parts[1].replace("\\040", " ")
        if (mount == "/" or str(path) == mount
                or str(path).startswith(mount.rstrip("/") + "/")) and len(mount) > best_len:
            best_len = len(mount)
            best = parts[2]
    return best


@dataclass(frozen=True)
class _Farm:
    enabled: bool
    work_dir: Path | None
    env: tuple[str, ...]


def _farm_settings(cfg, tech, config: Path, run: RunPaths) -> _Farm | None:
    """The farm's static-check inputs: the loaded tech's settings when the
    load succeeded, else the raw `[execution.lsf]` table (the static checks
    still run after a load failure). Farm jobs always stage under the run's
    own farm directory."""
    if tech is not None:
        settings = tech.cfg.execution_lsf
        if settings is None:
            return None
        return _Farm(settings.enabled, run.farm_dir, settings.env)
    try:
        root = tomllib.loads(Path(config).read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    table = root.get("execution", {}).get("lsf") if isinstance(root.get("execution"), dict) else None
    if not isinstance(table, dict):
        return None
    env = table.get("env", ())
    return _Farm(bool(table.get("enabled", False)), run.farm_dir,
                 tuple(str(name) for name in env) if isinstance(env, (list, tuple)) else ())


def _measure(outcome: ProbeOutcome, route, end) -> tuple[float, float, float]:
    """Rise delay, fall delay and worst transition of one probe outcome."""
    from longhaul.active_deck import CYCLE, CycleTiming, cycle_arrivals, derive_cycle
    from longhaul.deck import QUIET_S

    edge = outcome.edges[CYCLE]
    restorer = end.kind == "restorer"
    derived = derive_cycle(edge.output.values,
                           CycleTiming(QUIET_S, route.sides.period_ns * 1e-9),
                           1 + (1 if restorer else 0), restorer=restorer,
                           arrivals=cycle_arrivals(edge.deck.measures))
    if derived.infeasible is not None:
        raise SimulationFailed(f"cycle deck: {derived.infeasible}")
    worst = max(value / edge.deck.derate
                for values in derived.edges.values()
                for name, value in values.items()
                if name.startswith("tr_"))
    return (derived.edges["rise"]["delay"], derived.edges["fall"]["delay"], worst)


def _kept_job_dir(work_dir: Path | None, before: set[Path]) -> Path | None:
    if work_dir is None or not work_dir.is_dir():
        return None
    new = [p for p in work_dir.iterdir() if p.is_dir() and p not in before]
    return max(new, key=lambda p: p.stat().st_mtime) if new else None


def _log_tail(directory: Path | None, lines: int = 20) -> str:
    if directory is None:
        return ""
    log = directory / "scheduler.log"
    if not log.is_file():
        return ""
    return "\n".join(log.read_text(errors="replace").splitlines()[-lines:])


def _unresolved_companions(job, staging: Path) -> list[str]:
    """Companions farm staging would leave behind for `job`'s decks.

    Stages both edge decks exactly as the farm executor does, then scans
    every staged file for companion options whose relative value does not
    resolve beside the staged copy. One description per miss.
    """
    staged: dict[Path, Path] = {}
    for edge in ("rise", "fall"):
        deck = job.make_deck(edge, None)
        stage_inputs(deck.text, staging, staged)
    missing: list[str] = []
    seen: set[tuple[str, Path]] = set()
    for source, target in sorted(staged.items()):
        if target.is_symlink() or not target.is_file():
            continue
        try:
            text = target.read_text(errors="replace")
        except OSError:
            continue
        for match in _COMPANION_OPTION.finditer(text):
            value = next(group for group in match.groups()[1:] if group is not None)
            if "$" in value or Path(value).is_absolute():
                continue  # an environment spelling, or already absolute: not staged
            beside = Path(os.path.normpath(target.parent / value))
            if not beside.exists() and (value, source) not in seen:
                seen.add((value, source))
                missing.append(
                    f"companion {value!r} named by {source} does not resolve "
                    "beside its staged copy")
    return missing


def _doctor_staging(run: RunPaths) -> Path:
    """A fresh doctor staging directory under the run's tmp tree (never /tmp)."""
    run.tmp_dir.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="longhaul-doctor-", dir=run.tmp_dir))


def _preserve_doctor_staging(staging: Path, run: RunPaths, kind: str) -> Path:
    """Copy a failed sample's staging tree into the run's logs for inspection."""
    preserved = run.logs_dir / f"doctor-{kind}-failed-{uuid.uuid4().hex[:8]}"
    shutil.copytree(staging, preserved)
    return preserved


def run_doctor(config: Path, *, local_only: bool = False,
               emit: Callable[[Check | str], None],
               cancel: CancelToken | None = None,
               run: RunPaths | None = None) -> int:
    """Diagnose `config`, emitting checks and section lines; the exit status.

    0 with no FAIL, 1 with any FAIL, 130 when cancelled.
    """
    failed = False
    run = current_run_paths() if run is None else run
    log = logger("doctor")

    def ok(text: str) -> None:
        emit(Check("ok", text))
        log.info("ok: %s", text)

    def warn(text: str, hint: str = "") -> None:
        emit(Check("warn", text, hint))
        log.warning("warn: %s", text)

    def fail(text: str, hint: str = "") -> None:
        nonlocal failed
        failed = True
        emit(Check("FAIL", text, hint))
        log.error("FAIL: %s", text)

    def section(text: str) -> None:
        emit(text)
        log.info("%s", text)

    try:
        cfg = None
        tech = None
        section("config")
        try:
            cfg = load_config(config)
        except ConfigError as e:
            fail(str(e), "fix the config and rerun doctor")
        if cfg is not None:
            for key, path in _named_paths(cfg):
                if (key == "liberty_index_dir" or key.startswith("lpe_prebuilt[")
                        or (key == "reduce_binary" and cfg.reduce_algorithm == "none")):
                    continue
                if not path.exists():
                    fail(f"{key}: {path} does not exist",
                         "create the file or fix the path in the config")
            _liberty_memory(cfg, ok, warn)
            try:
                tech = load_tech(config, run=run)
                begin = getattr(tech, "begin_run", None)
                if begin is not None:
                    begin()
            except (ConfigError, OSError) as e:
                fail(str(e), "fix the config and rerun doctor")
        if tech is not None:
            pvt = tech.pvt
            ok(f"PVT {pvt.corner} {pvt.voltage:g} V {pvt.temperature:g} C")
            ok(f"catalog: {len(tech.catalog.cells)} cells "
               f"({', '.join(tech.catalog.vths())})")
            for warning in tech.catalog.warnings:
                warn(warning)
            ok(f"simulator: {_identity_line(tech.transient_backend.simulator_identity)}")
            if cfg.simulator_args:
                ok(f"simulator args: {shlex.join(cfg.simulator_args)}")
            if cfg.deck_lines:
                ok(f"deck lines: {len(cfg.deck_lines)} extra line(s)")
            ok(f"deck timeout: {tech.cfg.deck_timeout_min:g} min "
               "(spice.deck_timeout_min; 0 = no limit)")
            backend = tech.wire_rc_backend
            backend_summary = backend.summary(tech.cfg)
            ok(f"Wire RC: {backend.name} — {backend_summary}"
               if backend_summary is not None else f"Wire RC: {backend.name}")
            if tech.magic_id:
                ok(f"magic: {_identity_line(tech.magic_id)}")
            try:
                tech.cache_dir.mkdir(parents=True, exist_ok=True)
                probe = tech.cache_dir / ".doctor-write-test"
                probe.write_text("")
                probe.unlink()
                ok(f"cache: {tech.cache_dir} writable")
            except OSError as e:
                fail(f"cache: {tech.cache_dir} is not writable ({e})",
                     "make the cache directory writable")

        section("local simulation")
        local_values = None
        job = None
        if tech is None:
            emit("skipped (config failed to load)")
        else:
            assert cfg is not None  # a loaded tech implies a loaded config
            preserved_local = None
            try:
                route = replace(
                    default_route(cfg, tech.catalog, tech.stack),
                    length_um=min(cfg.default_length_um, 1000.0))
                emit(f"sample route: {format_si(route.length_um, 'um')} {route.layer}, "
                     f"{route.vth} {route.family} drive {route.drive}, 1 stage, "
                     f"max tran {cfg.default_max_tran_ns:g} ns")
                job = probe_job(tech, route, 1,
                                max_tran_ns=cfg.default_max_tran_ns, cancel=cancel)
                staging = _doctor_staging(run)
                preserved_local = None
                try:
                    started = time.monotonic()
                    outcome = LocalExecutor(tech.transient_backend).run_probe(
                        job, staging, cancel=cancel)
                    wall = time.monotonic() - started
                except BaseException as run_error:
                    if not isinstance(run_error, Cancelled):
                        try:
                            preserved_local = _preserve_doctor_staging(
                                staging, run, "local")
                        except OSError:
                            preserved_local = None
                    raise
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
                local_values = _measure(outcome, route,
                                        end_spec(cfg, tech.catalog, route))
                rise, fall, worst = local_values
                ok(f"rise {rise * 1e9:.4g} ns, fall {fall * 1e9:.4g} ns, "
                   f"worst transition {worst * 1e9:.4g} ns in {wall:.3g} s")
            except Cancelled:
                raise
            except (ConfigError, SimulationFailed, RouteError, ValueError, OSError) as e:
                fail(f"local sample failed: {e}"
                     + (f"; staging kept at {preserved_local}"
                        if preserved_local else ""),
                     "the message names the failing tool or file")

        section("staged inputs")
        if tech is None:
            emit("skipped (config failed to load)")
        elif job is None:
            emit("skipped (sample deck failed to build)")
        else:
            staging = _doctor_staging(run)
            try:
                unresolved = _unresolved_companions(job, staging)
            except Cancelled:
                raise
            except (SimulationFailed, RouteError, ValueError, OSError) as e:
                fail(f"staged inputs: cannot stage the sample deck ({e})",
                     "the farm jobs stage the same files; fix the named input")
            else:
                if unresolved:
                    for text in unresolved:
                        fail(text,
                             "create the companion beside the file that names it "
                             "(staging copies it from there) or fix the option")
                else:
                    ok("staged inputs: every companion resolves beside its staged copy")
            finally:
                shutil.rmtree(staging, ignore_errors=True)

        section("farm")
        if local_only:
            emit("skipped (--local)")
            return 1 if failed else 0
        farm = _farm_settings(cfg, tech, config, run)
        if farm is None or not farm.enabled:
            emit("not configured")
            return 1 if failed else 0
        for command in SCHEDULER_COMMANDS:
            found = shutil.which(command)
            if found is None:
                fail(f"{command} not on PATH",
                     f"install LSF (or the emulator) and put {command} on PATH")
            else:
                ok(f"{command}: {found}")
        if farm.work_dir is not None:
            try:
                farm.work_dir.mkdir(parents=True, exist_ok=True)
                probe = farm.work_dir / ".doctor-write-test"
                probe.write_text("")
                probe.unlink()
                ok(f"farm dir {farm.work_dir} writable")
            except OSError as e:
                fail(f"farm dir {farm.work_dir} is not writable ({e})",
                     "launch from a directory shared with the execution hosts")
            fstype = _fs_type(farm.work_dir, _mounts_text())
            if fstype is not None and fstype not in NETWORK_FS:
                warn(f"farm dir is on a local filesystem ({fstype}); "
                     "execution hosts usually cannot see it",
                     "TCP pilots bootstrap inline, so a local run root works, "
                     "but the scheduler log stays on the execution host and the "
                     "file-queue fallback needs the pool dir shared")
        for name in farm.env:
            if name not in os.environ:
                warn(f"environment variable {name} is unset here; "
                     "the job will not get it")
        if tech is None:
            emit("skipped (config failed to load)")
            return 1 if failed else 0
        if job is None:
            emit("skipped (local sample failed)")
            return 1 if failed else 0
        scheduler = LsfScheduler()
        settings = tech.cfg.execution_lsf
        assert settings is not None
        if shutil.which("bsub") is not None:
            _report_pilot_support(settings, scheduler, ok, warn)
        _farm_sample(tech, job, local_values, farm, emit, ok, warn, fail, cancel,
                     route, end_spec(cfg, tech.catalog, route), run,
                     scheduler=scheduler)
    except Cancelled:
        emit("cancelled")
        return 130
    return 1 if failed else 0


def _report_pilot_support(settings, scheduler, ok, warn) -> None:
    """Report whether this bsub documents -ptl and whether it will be used."""
    value = float(getattr(settings, "pilot_pending_limit_min", 0.0) or 0.0)
    supported = False
    probe = getattr(scheduler, "supports_pending_limit", None)
    if callable(probe):
        try:
            supported = bool(probe())
        except Exception:  # noqa: BLE001 - diagnostics only
            supported = False
    if supported:
        suffix = (f"; pilots get -ptl {value:g} min" if value > 0
                  else " (pilot_pending_limit_min is off)")
        ok(f"bsub -ptl: supported{suffix}")
    elif value > 0:
        warn(
            f"pilot_pending_limit_min = {value:g} min is set, but this bsub "
            "does not support -ptl; the limit is ignored",
            "upgrade LSF or set execution.lsf.pilot_pending_limit_min = 0")
    else:
        ok("bsub -ptl: not supported by this bsub (pilot_pending_limit_min is off)")


def _scheduler_calls_text(scheduler) -> str | None:
    fmt = getattr(scheduler, "calls_text", None)
    if not callable(fmt):
        return None
    try:
        return str(fmt()) or None
    except Exception:  # noqa: BLE001 - diagnostics only
        return None


def _report_scheduler_calls(text: str | None, ok) -> None:
    if text is not None:
        ok(f"scheduler calls during the sample: {text}")


def _report_pilot_diagnostics(pool, ok, warn, fail) -> None:
    """Report the 1-pilot sample's connection, latency, fallback and collateral."""
    if pool is None:
        return
    stats = pool.stats()
    reasons_fn = getattr(pool, "fallback_reasons", None)
    reasons = reasons_fn() if callable(reasons_fn) else {}
    if stats.via_files:
        detail = "; ".join(f"{pilot}: {reason}"
                           for pilot, reason in sorted(reasons.items()))
        if not detail:
            detail = "unknown reason"
        warn(
            f"pilot connect: {stats.via_files} pilot(s) fell back to files "
            f"({detail})",
            "check pilot_host/pilot_port reachability and the firewall between "
            "the submit and execution hosts")
    elif stats.running:
        ok(f"pilot connect: TCP connected ({stats.running} pilot(s))")
        ping = getattr(pool, "ping", None)
        latency = ping(timeout_s=2.0) if callable(ping) else None
        if latency is not None:
            ok(f"pilot round-trip latency: {latency * 1000:.3g} ms")
        else:
            warn("pilot round-trip latency: no answer to ping")
    else:
        warn("pilot connect: no pilot connected",
             "check bsub, queue, project and select, and pilot_host/pilot_port")
    unreadable_attr = getattr(pool, "unreadable_collateral", None)
    unreadable = (unreadable_attr() if callable(unreadable_attr)
                  else (unreadable_attr or {}))
    if unreadable:
        for path in sorted(unreadable):
            fail(
                f"collateral path unreadable on the execution host: {path}",
                "make the file readable at the same absolute path on every "
                "execution host (PDK models and .lib/.include collateral are "
                "never copied into pilot payloads)")


def _farm_executor(settings, tech, *, farm: _Farm, run: RunPaths,
                   scheduler=None, explain_pending: bool = False):
    """The executor for the sample probe, and the pilot pool when one is used."""
    if getattr(settings, "pilot_idle_min", 10.0) > 0:
        from longhaul.pilot import PilotExecutor, PilotPool

        sample_settings = replace(settings, max_jobs=1)
        work_dir = farm.work_dir if farm.work_dir is not None else run.farm_dir
        pool = PilotPool(sample_settings, work_dir, scheduler=scheduler,
                         run_root=run.run_dir)
        pool.start()
        sim_args = tuple(getattr(tech.transient_backend, "simulator_args", ())) or tuple(
            getattr(tech.cfg, "simulator_args", ()))
        executor = PilotExecutor(
            sample_settings, pool,
            simulator_id=tech.transient_backend.simulator_identity,
            backend_identity=tech.transient_backend.identity,
            simulator_args=sim_args,
            deck_timeout_min=getattr(tech.cfg, "deck_timeout_min", None),
            owns_pool=True)
        return executor, pool
    return _lsf_executor(settings, tech, explain_pending=explain_pending,
                         scheduler=scheduler), None


# The longest the sample waits for `bsub` itself, which a busy cluster can slow.
_SUBMIT_WAIT_S = 30.0


def _wait_pilot_start(pool, scheduler, settings, emit, cancel):
    """Give the 1-pilot sample a moment to connect, or fail fast if it ended.

    Returns the pending reason text when the pilot is still queued after the
    short grace period (the sample then waits in the queue as configured). The
    pool submits from its own thread, so the period starts once it has.
    """
    ids_fn = getattr(pool, "unconnected_pilots", None)
    submit_by = time.monotonic() + min(_SUBMIT_WAIT_S, float(settings.timeout_s))
    deadline = None
    while True:
        if cancel is not None and cancel.cancelled:
            raise Cancelled("cancelled")
        stats = pool.stats()
        if stats.running > 0 or stats.via_files > 0:
            return None
        now = time.monotonic()
        if deadline is None:
            if (not callable(ids_fn) or ids_fn() or now >= submit_by
                    or getattr(pool, "submit_error", None)):
                deadline = now + min(1.0, max(0.05, float(settings.timeout_s)))
        elif now >= deadline:
            break
        time.sleep(0.05)
    if not callable(ids_fn) or scheduler is None:
        return None
    pilots = ids_fn()
    if not pilots:
        return None
    ids = [job_id for job_id, _name in pilots]
    try:
        statuses = scheduler_status_details(scheduler, ids)
    except Exception:  # noqa: BLE001 - diagnostics only
        return None
    ended = []
    for job_id, name in pilots:
        status, _reported, exit_code = statuses.get(
            job_id, ("unknown", "", None))
        if status in (DONE, FAILED, GONE):
            ended.append((job_id, name, status, exit_code))
    if ended and len(ended) == len(pilots):
        from longhaul.pilot import pilot_ended_failure, pilot_ended_reasons
        reasons = pilot_ended_reasons(scheduler, ended, cancel=cancel)
        raise SimulationFailed(
            pilot_ended_failure(
                ended, getattr(pool, "jobs_dir", None), reasons=reasons))
    asked = getattr(scheduler, "pending_reason", None)
    if not callable(asked):
        return None
    for job_id, _name in pilots:
        try:
            reason = asked(job_id, cancel=cancel)
        except TypeError:
            try:
                reason = asked(job_id)
            except Exception:  # noqa: BLE001
                reason = None
        except Exception:  # noqa: BLE001
            reason = None
        if reason:
            emit(f"LSF pilot job {job_id}: pending: {reason}")
            return str(reason)
    return None


def _farm_sample(tech, job, local_values, farm: _Farm, emit, ok, warn, fail,
                 cancel, route, end, run: RunPaths, scheduler=None) -> None:
    """Run the sample probe on the farm and compare it with the local one."""
    settings = tech.cfg.execution_lsf
    assert settings is not None
    if settings.stage_inputs:
        ok("inputs staged into each job")
    else:
        ok("inputs read in place (stage_inputs = false): every input must be at the "
           "same absolute path on the execution hosts")
    if settings.pilot_idle_min > 0:
        ok(f"LSF pilots: up to {settings.max_jobs} concurrent, idle exit after "
           f"pilot_idle_min = {settings.pilot_idle_min:g} min, "
           f"wall cap {PILOT_LIFETIME_CAP_S / 3600:g} h; TCP "
           f"{settings.pilot_host}:{settings.pilot_port or 'OS-chosen'}")
    else:
        ok("LSF pilots: disabled (pilot_idle_min = 0: one job per simulation)")
    # Shown before the run, so a bsub refusal (queue, project, select) has it
    # beside the error. The name and directory are generated per job.
    shown_pending_limit = None
    if settings.pilot_idle_min > 0 and settings.pilot_pending_limit_min > 0:
        probe = getattr(scheduler, "supports_pending_limit", None)
        if callable(probe):
            try:
                if probe():
                    shown_pending_limit = settings.pilot_pending_limit_min
            except Exception as error:  # noqa: BLE001 - diagnostics only
                logger("doctor").debug("bsub -ptl probe failed: %s", error)
    shown = job_spec(settings, name=JOB_NAME_PLACEHOLDER,
                     command=("/bin/sh", "<job script>"),
                     directory=(farm.work_dir or Path(".")) / JOB_NAME_PLACEHOLDER,
                     timeout_s=settings.timeout_s,
                     pending_limit_min=shown_pending_limit)
    bsub_line = f"bsub command: {shlex.join(submit_argv(shown))}"
    emit(bsub_line)
    logger("doctor").info("%s", bsub_line)
    executor, pool = _farm_executor(
        settings, tech, farm=farm, run=run, scheduler=scheduler,
        explain_pending=True)
    before = set(farm.work_dir.iterdir()) if farm.work_dir is not None \
        and farm.work_dir.is_dir() else set()
    staging = _doctor_staging(run)
    outcome = None
    failure = None
    pending_reason_text = None
    preserved = None
    if pool is not None:
        try:
            pending_reason_text = _wait_pilot_start(
                pool, scheduler, settings, emit, cancel)
        except Cancelled:
            _report_pilot_diagnostics(pool, ok, warn, fail)
            close = getattr(executor, "close", None)
            if callable(close):
                close()
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except SimulationFailed as error:
            failure = error
    if failure is None:
        try:
            outcome = executor.run_probe(job, staging,
                                         progress=lambda m: emit(m), cancel=cancel)
        except Cancelled:
            _report_pilot_diagnostics(pool, ok, warn, fail)
            close = getattr(executor, "close", None)
            if callable(close):
                close()
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except (ConfigError, SimulationFailed) as error:
            failure = error
            try:
                preserved = _preserve_doctor_staging(staging, run, "farm")
            except OSError:
                preserved = None
    calls_text = _scheduler_calls_text(scheduler)
    _report_pilot_diagnostics(pool, ok, warn, fail)
    kept = _kept_job_dir(farm.work_dir, before) if failure is not None else None
    close = getattr(executor, "close", None)
    if callable(close):
        try:
            close()
        except Exception as error:  # noqa: BLE001 - shutdown diagnostics only
            logger("doctor").debug("closing the sample executor failed: %s", error)
    shutil.rmtree(staging, ignore_errors=True)
    if failure is not None:
        tail = _log_tail(kept)
        message = str(failure)
        if pending_reason_text and pending_reason_text not in message:
            message = f"{message} (still pending: {pending_reason_text})"
        named = ([f"farm sample job failed: {message}"]
                 + ([f"(kept in {kept})"] if kept is not None else [])
                 + ([f"staging kept at {preserved}"] if preserved else [])
                 + ([f"scheduler log:\n{tail}"] if tail else []))
        if "pending" in message:
            hint = "the job never started: check queue, project and select"
        else:
            hint = ("a different simulator install on the execution host?"
                    if "simulator" in message or "backend" in message else
                    "the run's farm directory may not be shared with the execution "
                    "hosts, or this Python may be missing there")
            if not settings.stage_inputs:
                hint += (", or an input is not at the same path there "
                         "(stage_inputs = false)")
        fail(" ".join(named), hint)
        _report_scheduler_calls(calls_text, ok)
        _bkill_check(settings, ok, fail, cancel, work_dir=farm.work_dir, run=run)
        return
    _report_scheduler_calls(calls_text, ok)
    assert outcome is not None
    stats = outcome.farm
    assert stats is not None
    if stats.transfer_s > settings.grace_s / 2:
        warn(f"response visible {stats.transfer_s:.3g} s after DONE",
             f"raise grace_s (now {settings.grace_s:.3g} s): the shared filesystem "
             "can lag the scheduler's DONE by more than half the grace period")
    else:
        ok(f"response visible {stats.transfer_s:.3g} s after DONE")
    try:
        values = _measure(outcome, route, end)
    except (ConfigError, SimulationFailed) as error:
        fail(f"farm sample measurements failed: {error}")
        _bkill_check(settings, ok, fail, cancel, work_dir=farm.work_dir, run=run)
        return
    rise, fall, worst = values
    text = (f"job {stats.job_id} on {stats.host}: queue {stats.queue_wait_s:.3g} s, "
            f"run {stats.runtime_s:.3g} s, rise {rise * 1e9:.4g} ns, "
            f"fall {fall * 1e9:.4g} ns, worst transition {worst * 1e9:.4g} ns")
    if local_values is None:
        ok(text)
    else:
        diffs = [(value - local) / local * 100.0
                 for value, local in zip(values, local_values)]
        if all(abs(d) <= MATCH_TOLERANCE_PCT for d in diffs):
            ok(f"{text} - match")
        else:
            names = ("rise", "fall", "worst transition")
            differs = ", ".join(f"{name} {d:+.3g}%" for name, d in zip(names, diffs))
            warn(f"{text} - differs from local: {differs}",
                 "a different simulator or models on the execution host")
    _bkill_check(settings, ok, fail, cancel, work_dir=farm.work_dir, run=run)


def _bkill_check(settings, ok, fail, cancel, *, work_dir: Path | None = None,
                 run: RunPaths | None = None) -> None:
    """Submit a sleeping job and prove bkill ends it.

    Runs after the sample job, pass or fail, when all three scheduler
    commands are on PATH. The job is ours alone: its name is generated here
    and only its own id is ever killed; on cancellation it is still killed
    before the Cancelled propagates.
    """
    if any(shutil.which(command) is None for command in SCHEDULER_COMMANDS):
        return
    resolved_run = current_run_paths() if run is None else run
    target = work_dir or resolved_run.farm_dir
    try:
        target.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="longhaul-doctor-kill-",
                                          dir=target))
    except OSError as e:
        fail(f"bkill check: cannot create a job directory under {target} ({e})",
             "launch from a directory shared with the execution hosts")
        return
    scheduler = LsfScheduler()
    job_id = None
    killed = ended = False
    state = "unknown"
    try:
        spec = job_spec(settings, name=f"longhaul-doctor-kill-{uuid.uuid4().hex[:8]}",
                        command=("/bin/sh", "-c", "sleep 600"), directory=directory,
                        timeout_s=settings.timeout_s)
        try:
            job_id = scheduler.submit(spec, cancel)
        except SimulationFailed as e:
            fail(f"bkill check: bsub failed: {e}",
                 "check bsub, the queue and your LSF permissions")
            return
        try:
            scheduler.cancel(job_id)  # bkill right after bsub answers
            killed = True
        except SimulationFailed:
            killed = False  # the poll below reports the surviving job
        deadline = time.monotonic() + max(30.0, 3 * settings.poll_interval_s)
        while True:
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            try:
                state, _name = scheduler.status(job_id, cancel)
            except SimulationFailed:
                state = "unknown"
            if state in (FAILED, GONE, DONE):
                ended = True
                break
            if time.monotonic() >= deadline:
                break
            if cancel is not None:
                if cancel.wait(settings.poll_interval_s):
                    raise Cancelled("cancelled")
            else:
                time.sleep(settings.poll_interval_s)
        if ended:
            ok(f"bkill: job {job_id} ended after kill "
               f"({KILLED_STATES.get(state, state)})")
        else:
            fail(f"bkill: job {job_id} still {state} after kill",
                 f"bkill {job_id} by hand; check your LSF permissions")
    finally:
        if job_id is not None and not ended and not killed:
            with contextlib.suppress(SimulationFailed):
                scheduler.cancel(job_id)
        shutil.rmtree(directory, ignore_errors=True)

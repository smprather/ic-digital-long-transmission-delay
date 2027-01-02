"""Command line: check, solve, sweep and gui."""

import argparse
import contextlib
import json
import math
import os
import queue
import shlex
import signal
import sys
import threading
from typing import NoReturn
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from importlib.util import find_spec
from pathlib import Path

from longhaul import config_init, config_update, outputs
from longhaul.accurate import AccurateComparison, accurate_solve
from longhaul.config import ACCURATE_MESH_PIECES, GUI_THEMES, read_gui_theme
from longhaul.calibrate import calibrate
from longhaul.doctor import JOB_NAME_PLACEHOLDER, Check, run_doctor
from longhaul.errors import Cancelled, ConfigError, PlanError, RouteError
from longhaul.help_text import COMMAND_EPILOGS, TOPICS
from longhaul.liberty import find_libraries
from longhaul.logging_setup import attach_file_log, configure, logger
from longhaul.model import (
    RouteInputs,
    default_route,
    promote_via_cuts,
    rc_precheck,
    resolve_config_planes,
)
from longhaul.ngspice import CancelToken
from longhaul.optimize import (
    Schedule,
    best_of,
    display,
    display_text,
    find_view,
    point_counts,
    score_text,
    scored_view,
    search,
)
from longhaul.optimize_io import (
    CandidatesCsv,
    best_document,
    new_optimization_dir,
    publish_candidates,
    write_best,
    write_pareto,
    write_problem,
)
from longhaul.optimize_io import write_html as write_optimize_html
from longhaul.optimize_spec import (
    METRICS,
    SEARCH_MODES,
    check_problem,
    load_problem,
    parse_value,
)
from longhaul.run_dir import (
    RunPaths,
    create_run_paths,
    current_run_paths,
    open_run_paths,
    set_run_paths,
)
from longhaul.solve import SolveResult, solve
from longhaul.solve_file import SolveFile, load_solve
from longhaul.sweep import (
    PointResult,
    curve_label,
    describe,
    plan_sweep,
    point_error,
    preview,
    run_sweep,
)
from longhaul.sweep_io import (
    PointsCsv,
    new_sweep_dir,
    replay_report,
    write_sweep_toml,
)
from longhaul.sweep_spec import load_sweep
from longhaul.tech import Tech, load_tech


class _QuitNow(KeyboardInterrupt):
    """Raised by a second Ctrl-C: exit at once after the finished work is kept."""


@contextlib.contextmanager
def cancel_on_signals(cancel: CancelToken, signums: tuple[int, ...], *,
                      word: str = "cancelling"):
    """Cancel `cancel` on the first of `signums` and keep what was finished.

    A second signal raises KeyboardInterrupt immediately: in-flight work is
    killed through `cancel` and the main thread returns 130 at once. Yields a
    state dict whose `interrupted` is True once a signal arrived. Studies that
    keep their finished work pass `word="stopping"`."""
    state = {"interrupted": False, "count": 0}

    def handler(signum, frame) -> None:
        state["count"] += 1
        if state["count"] == 1:
            state["interrupted"] = True
            cancel.cancel()
            print(f"{word} (Ctrl-C again to quit now)", file=sys.stderr, flush=True)
        else:
            raise _QuitNow()

    previous = [(n, signal.signal(n, handler)) for n in signums]
    try:
        yield state
    finally:
        for n, old in previous:
            signal.signal(n, old)


def _load_progress():
    """The rich load bar on stderr when it is a terminal, else nothing."""
    if not sys.stderr.isatty():
        return None
    from rich.console import Console

    from longhaul.tui_progress import RichLoadProgress

    return RichLoadProgress(Console(stderr=True))


def _load(config, *, report: bool = True, run: RunPaths | None = None) -> Tech:
    """load_tech with the stderr progress bar when there is a terminal.

    A run never writes the config; with `report` it only names the missing
    options it takes at their defaults (and the --update command that adds
    them). `check --update` is the only writer."""
    if report:
        config_update.report_missing_cli(Path(config))
    if run is not None:
        return load_tech(config, cache_dir=run.cache_dir,
                         progress=_load_progress(), run=run)
    return load_tech(config, progress=_load_progress())


class _PilotPoolScope:
    """Own one CLI command's shared pilot pool from before load to exit."""

    def __init__(self, config_path, run: RunPaths | None) -> None:
        self.config_path = Path(config_path)
        self.run = run
        self.pool = None
        self.tech = None

    def _farm_dir(self, tech=None) -> Path:
        if tech is not None:
            value = getattr(tech, "farm_dir", None)
            if value is not None:
                return Path(value)
        if self.run is not None:
            return self.run.farm_dir
        return current_run_paths().farm_dir

    def _start(self, settings, farm_dir: Path) -> None:
        from longhaul.pilot import PilotPool

        if self.pool is not None:
            self.pool.close()
            self.pool = None
        if (settings is None or not settings.enabled
                or settings.pilot_idle_min <= 0):
            return
        pool = PilotPool(settings, farm_dir)
        pool.start()
        self.pool = pool

    def prestart(self) -> None:
        try:
            from longhaul.config import load_config

            cfg = load_config(self.config_path)
        except Exception:  # noqa: BLE001 - _load reports the real error
            return
        settings = getattr(cfg, "execution_lsf", None)
        if settings is None or not settings.enabled or settings.pilot_idle_min <= 0:
            return
        farm_dir = self._farm_dir()
        if (self.pool is not None and not getattr(self.pool, "closed", False)
                and self.pool.settings == settings and self.pool.farm_dir == farm_dir):
            return
        self._start(settings, farm_dir)

    def bind(self, tech) -> None:
        self.tech = tech
        settings = getattr(getattr(tech, "cfg", None), "execution_lsf", None)
        farm_dir = self._farm_dir(tech)
        if (settings is None or not settings.enabled
                or settings.pilot_idle_min <= 0):
            if self.pool is not None:
                self.pool.close()
                self.pool = None
            return
        if (self.pool is None or getattr(self.pool, "closed", False)
                or self.pool.settings != settings or self.pool.farm_dir != farm_dir):
            self._start(settings, farm_dir)
        if self.pool is not None:
            try:
                tech.pilot_pool = self.pool
            except Exception as error:  # noqa: BLE001 - stand-in tech may refuse it
                logger("cli").debug("could not attach pilot pool to tech: %s", error)

    def close(self) -> None:
        pool, self.pool = self.pool, None
        if pool is not None:
            pool.close()
            if self.tech is not None and getattr(self.tech, "pilot_pool", None) is pool:
                try:
                    self.tech.pilot_pool = None
                except Exception as error:  # noqa: BLE001 - best effort cleanup
                    logger("cli").debug("could not detach pilot pool: %s", error)


def _active_log(args) -> Path | None:
    return getattr(args, "_log_path", None)


def _run_subdir(tech: Tech, attr: str, subdir: str) -> Path:
    value = getattr(tech, attr, None)
    if value is not None:
        return Path(value)
    run = getattr(tech, "run", None)
    if run is not None:
        return Path(getattr(run, attr))
    return Path(tech.cache_dir) / subdir


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def _require_extra(feature: str, extra: str, *modules: str) -> None:
    missing = [module for module in modules if find_spec(module) is None]
    if missing:
        raise PlanError(f"{feature} requires {', '.join(missing)}. "
                        f"Install 'longhaul[{extra}]'.")


def _check_overrides(args) -> int:
    """Refuse out-of-domain numeric overrides before any tool, schedule or run output."""
    for name, value in (("--jobs", getattr(args, "jobs", None)),
                        ("--max-points", getattr(args, "max_points", None))):
        if value is not None and value < 1:
            return _fail(f"{name} must be an integer of at least 1, got {value}")
    max_minutes = getattr(args, "max_minutes", None)
    if max_minutes is not None and not (math.isfinite(max_minutes) and max_minutes > 0):
        return _fail(f"--max-minutes must be a finite number above 0, got {max_minutes}")
    search = getattr(args, "search", None)
    if search is not None and search not in SEARCH_MODES:
        return _fail(f"--search must be one of {', '.join(SEARCH_MODES)}, got {search}")
    return 0


def _begin_run(tech) -> None:
    """Open the logical run, so every probe it keys shares one technology revision.
    A Tech stand-in without the method is left alone."""
    begin = getattr(tech, "begin_run", None)
    if begin is not None:
        begin()


def _replay_guard(recorded: dict | None, tech, strict: bool, *, sigma: float | None = None) -> int:
    """Report a replay whose recorded inputs no longer match; refuse it under --strict."""
    if recorded is None:
        return 0
    changed, pre_fingerprint = replay_report(recorded, tech, sigma=sigma)
    if pre_fingerprint:
        print("warning: this study records no run fingerprint (it was written before "
              "longhaul fingerprinted its run inputs), so the stage scan and the "
              "inherited defaults it ran with cannot be checked", file=sys.stderr)
    if changed:
        print(f"warning: settings changed since this run was recorded: {', '.join(changed)}",
              file=sys.stderr)
    return 2 if strict and (changed or pre_fingerprint) else 0


def _parse_sets(pairs: list[str]) -> dict:
    """Convert key=value pairs with the shared typed parsers, so the command line and
    the GUI read the same text the same way; raise RouteError on any problem."""
    from longhaul.model import ROUTE_SCALAR_FIELDS

    fields = ROUTE_SCALAR_FIELDS
    out: dict = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise RouteError(f"--set expects key=value, got {pair!r}")
        if key == "sides":
            raise RouteError("sides cannot be set with --set; neighbor settings "
                             "come from a solve, sweep or optimize file")
        if key not in fields:
            raise RouteError(f"unknown --set key {key!r}; valid keys: {', '.join(fields)}")
        try:
            out[key] = parse_value(key, value, where=f"--set {key}")
        except PlanError as e:
            raise RouteError(str(e)) from None
    return out


def _check(args) -> int:
    if getattr(args, "update", False):
        config_update.update_config_cli(Path(args.config))
    else:
        config_update.report_config_cli(Path(args.config))
    for kind in ("solve", "sweep", "optimize"):
        study_path = getattr(args, "opt" if kind == "optimize" else kind, None)
        if study_path is None:
            continue
        message = config_update.check_study_file(
            Path(study_path), kind, update=bool(getattr(args, "update", False)))
        if message is not None:
            print(message, file=sys.stderr)
    tech = _load(args.config, report=False, run=getattr(args, "_run", None))
    if getattr(args, "opt", None) is not None:
        check_problem(load_problem(Path(args.opt)), tech)
    if getattr(args, "sweep", None) is not None:
        spec = load_sweep(Path(args.sweep))
        plan_sweep(spec, tech.cfg, tech.catalog, tech.stack, tech.th,
                   wire_rc_backend=tech.wire_rc_backend,
                   rc_precheck=partial(rc_precheck, tech))
    pvt = tech.pvt
    print(f"PVT: {pvt.corner} {pvt.voltage:g} V {pvt.temperature:.1f} C")
    backend = tech.wire_rc_backend
    summary = backend.summary(tech.cfg)
    print(f"Wire RC: {backend.name} — {summary}" if summary is not None
          else f"Wire RC: {backend.name}")
    print("libraries:")
    for path, _vth in find_libraries(tech.cfg):
        print(f"  {path}")
    vths = tech.catalog.vths()
    if len(vths) >= 2:
        line = f"vths (weakest -> strongest): {', '.join(vths)}"
        if tech.catalog.vth_nldm_delays and tech.catalog.vth_nldm_cell:
            detail = ", ".join(
                f"{v}={outputs.format_si(tech.catalog.vth_nldm_delays[v], 's')}"
                for v in vths if v in tech.catalog.vth_nldm_delays
            )
            line += f" (NLDM {tech.catalog.vth_nldm_cell} @ min-slew/max-load: {detail})"
        print(line)
    print("cells:")
    for (vth, family, drive), cell in sorted(tech.catalog.cells.items()):
        print(f"  {vth} {family} {drive} {cell.name}")
    if tech.catalog.decaps:
        print("decaps:")
        for name in tech.catalog.decap_names():
            decap = tech.catalog.decaps[name]
            print(f"  {name} ({decap.width_um:g}x{decap.height_um:g} um)")
    if tech.catalog.warnings:
        print("warnings:")
        for warning in tech.catalog.warnings:
            print(f"  {warning}")
    print("layers:")
    for layer in tech.stack.routing:
        spacing = layer.min_spacing(layer.min_width_um)
        print(f"  {layer.name} min_width={layer.min_width_um:g} min_spacing={spacing:g}")
    if tech.cfg.simulator_args:
        print(f"simulator args: {shlex.join(tech.cfg.simulator_args)}")
    if tech.cfg.deck_lines:
        print(f"deck lines: {len(tech.cfg.deck_lines)} line(s)")
    print(f"deck timeout: {tech.cfg.deck_timeout_min:g} min "
          "(spice.deck_timeout_min; 0 = no limit)")
    lsf = getattr(tech.cfg, "execution_lsf", None)
    if lsf is not None and lsf.enabled:
        from longhaul.lsf import job_spec, submit_argv

        run = getattr(args, "_run", None)
        farm_dir = (getattr(tech, "farm_dir", None)
                    or (run.farm_dir if run is not None else current_run_paths().farm_dir))
        shown = job_spec(lsf, name=JOB_NAME_PLACEHOLDER,
                         command=("/bin/sh", "<job script>"),
                         directory=farm_dir / JOB_NAME_PLACEHOLDER,
                         timeout_s=lsf.timeout_s)
        print(f"bsub command: {shlex.join(submit_argv(shown))}")
        print(f"lsf pilots: {lsf.max_jobs} slot(s), idle exit after "
              f"pilot_idle_min = {lsf.pilot_idle_min:g} min "
              "(0 = one job per simulation)")
        print(f"lsf pilot tcp: pilot_host = {lsf.pilot_host}, "
              f"pilot_port = {lsf.pilot_port} (0 = OS-chosen)")
        print(f"lsf pilot pending limit: pilot_pending_limit_min = "
              f"{lsf.pilot_pending_limit_min:g} min "
              "(-ptl when supported; 0 = off)")
    if (log_path := _active_log(args)) is not None:
        print(f"log: {log_path}")
    return 0


def _doctor(args) -> int:
    def emit(item) -> None:
        if isinstance(item, Check):
            hint = f" (hint: {item.hint})" if item.hint else ""
            print(f"{item.status:<4} {item.text}{hint}")
        else:
            print(item)

    if (log_path := _active_log(args)) is not None:
        emit(f"log: {log_path}")
    cancel = CancelToken()
    with cancel_on_signals(cancel, (signal.SIGINT, signal.SIGTERM)):
        return run_doctor(args.config, local_only=args.local, emit=emit, cancel=cancel)


def _run_cancellable[T](work: Callable[[CancelToken], T]) -> tuple[T | None, bool]:
    """Run `work` in a worker thread; the first Ctrl-C cancels its token and
    waits, a second raises immediately. Returns (result, interrupted)."""
    cancel = CancelToken()
    box: dict = {}

    def run() -> None:
        try:
            box["result"] = work(cancel)
        except BaseException as e:  # re-raised in the main thread
            box["error"] = e

    worker = threading.Thread(target=run, daemon=True)
    with cancel_on_signals(cancel, (signal.SIGINT, signal.SIGTERM)) as state:
        worker.start()
        while worker.is_alive():
            worker.join(0.2)
    if "error" in box:
        raise box["error"]
    return box.get("result"), state["interrupted"]


def _say_progress(message: str) -> None:
    """One line of what a running solve is doing; stdout stays the result."""
    print(message, file=sys.stderr, flush=True)


def _run_solve(tech: Tech, route: RouteInputs, max_tran_ns: float,
               sigma: float | None = None) -> tuple[SolveResult | None, bool]:
    """Run solve in a worker thread; on Ctrl-C cancel it and wait. Returns (result, interrupted)."""
    return _run_cancellable(lambda cancel: solve(tech, route, max_tran_ns, cancel=cancel,
                                                 progress=_say_progress, sigma=sigma))


def _run_accurate(tech: Tech, route: RouteInputs, max_tran_ns: float,
                  sigma: float | None = None) -> tuple[AccurateComparison | None, bool]:
    """`_run_solve` for the accurate comparison."""
    return _run_cancellable(lambda cancel: accurate_solve(
        tech, route, max_tran_ns, cancel=cancel, sigma=sigma, progress=_say_progress))


def _print_summary(result: SolveResult, stream=None) -> None:
    def say(text: str) -> None:
        print(text, file=stream)

    say(f"status: {result.status}")
    if result.status in ("met", "cannot_meet"):
        shown = [o for o in (outputs.by_name(name) for name in
                             ("min_space_um", "space_um", "um_per_bit",
                              "tracks_per_bit", "track_pitch_um"))
                 if outputs.shown(o, result)]
        if shown:
            say("geometry:")
            for output in shown:
                say(f"  {outputs.label(output, result)}: {outputs.format_output(output, output.derive(result))}")
    if result.status == "met":
        for group in ("timing", "variation", "structure", "energy", "supply",
                      "rc", "polarity"):
            shown = [o for o in outputs.in_group(group) if outputs.shown(o, result)]
            if not shown:
                continue
            say(f"{outputs.group_title(group)}:")
            for output in shown:
                say(f"  {outputs.label(output, result)}: {outputs.format_output(output, output.derive(result))}")
        say(f"simulated: {result.simulated}, cached: {result.cached}, seconds: {result.seconds:.4g}")
    elif result.status == "cannot_meet":
        if result.best_worst_tran_s is None:
            searched = (result.fast_seed is None
                        or result.fast_seed.decision != "below_one_stage")
            say(f"best: {'no feasible stage count' if searched else 'not searched'}")
        else:
            say(f"best: {result.best_n} stages, worst transition "
                f"{result.best_worst_tran_s * 1e9:.4g} ns")
    elif result.status == "failed":
        say(f"error: {result.error}")
    for warning in result.warnings:
        say(f"warning: {warning}")


def _solve(args) -> int:
    # Validate --set, --max-tran-ns and the Solve file before load_tech so a
    # typo needs no tools.
    overrides = _parse_sets(args.set)
    if args.max_tran_ns is not None and not (math.isfinite(args.max_tran_ns)
                                             and args.max_tran_ns > 0):
        return _fail(f"--max-tran-ns must be a finite number above 0, got {args.max_tran_ns}")
    solve_path = getattr(args, "solve", None)
    solve_file = load_solve(solve_path) if solve_path is not None else SolveFile()
    pool_scope = _PilotPoolScope(args.config, getattr(args, "_run", None))
    pool_scope.prestart()
    try:
        tech = _load(args.config, run=getattr(args, "_run", None))
        pool_scope.bind(tech)
        _begin_run(tech)
        base = default_route(tech.cfg, tech.catalog, tech.stack)
        route = solve_file.route(base, **overrides)
        sigma = solve_file.values.get("sigma")
        max_tran_ns = (args.max_tran_ns if args.max_tran_ns is not None
                       else solve_file.values.get("max_tran_ns", tech.cfg.default_max_tran_ns))
        given = {**solve_file.values, **overrides}
        route = resolve_config_planes(route, tech.cfg, tech.stack, given)
        if "via_cuts" not in given:
            route = promote_via_cuts(tech.cfg, tech.stack, route)
        # JSON mode keeps stdout to one document; the human rendering goes to stderr.
        # The log path comes before the solve, so it can be followed while it runs.
        if (log_path := _active_log(args)) is not None:
            print(f"log: {log_path}", file=sys.stderr if args.json else sys.stdout,
                  flush=True)
        if getattr(args, "accurate", False):
            return _print_accurate(args, *_run_accurate(tech, route, max_tran_ns, sigma=sigma))
        result, interrupted = _run_solve(tech, route, max_tran_ns, sigma=sigma)
        if args.json and result is not None:
            print(json.dumps(result.to_json(), indent=2))
        if result is not None:
            _print_summary(result, stream=sys.stderr if args.json else None)
        if interrupted:
            return 130
        return 0 if result.status in ("met", "cannot_meet") else 1
    finally:
        pool_scope.close()


def _print_accurate(args, comparison: AccurateComparison | None, interrupted: bool) -> int:
    """`solve --accurate`: the comparison table, or its JSON with the table on stderr."""
    if comparison is None:
        return 130
    if args.json:
        print(json.dumps(comparison.to_json(), indent=2))
    print(comparison.text(), file=sys.stderr if args.json else None)
    if interrupted:
        return 130
    return 0 if comparison.accurate.status in ("met", "cannot_meet") else 1


def _calibrate(args) -> int:
    # Validate before load_tech so a typo needs no tools, as in _solve.
    if not (math.isfinite(args.tolerance) and args.tolerance > 0):
        return _fail(f"--tolerance must be a finite number above 0, got {args.tolerance}")
    if args.max_tran_ns is not None and not (
            math.isfinite(args.max_tran_ns) and args.max_tran_ns > 0):
        return _fail(f"--max-tran-ns must be a finite number above 0, got {args.max_tran_ns}")
    if not isinstance(args.max_cases_per_layer, int) or args.max_cases_per_layer < 1:
        return _fail("--max-cases-per-layer must be an integer of at least 1, "
                     f"got {args.max_cases_per_layer}")
    if (code := _check_overrides(args)):
        return code
    overrides = _parse_sets(args.set)
    tech = _load(args.config, run=getattr(args, "_run", None))
    _begin_run(tech)
    # JSON mode keeps stdout to one document; progress and paths go to stderr.
    human = sys.stderr if args.json else sys.stdout

    def say(message: str) -> None:
        print(message, file=human, flush=True)

    if (log_path := _active_log(args)) is not None:
        say(f"log: {log_path}")
    run_paths = getattr(args, "_run", None)
    report_dir = Path(run_paths.run_dir) if run_paths is not None else None
    cancel = CancelToken()
    with cancel_on_signals(cancel, (signal.SIGINT, signal.SIGTERM)):
        result = calibrate(
            tech, tolerance_pct=args.tolerance, max_tran_ns=args.max_tran_ns,
            layers=args.layers, overrides=overrides,
            max_cases_per_layer=args.max_cases_per_layer, jobs=args.jobs,
            cancel=cancel, progress=say, report_dir=report_dir)
    for entry in result.failed:
        detail = (f"FAILED case {entry.get('case')}: {entry.get('layer')} "
                  f"drive {entry.get('drive')}")
        if entry.get("n_stages") is not None:
            detail += f" N={entry['n_stages']}"
        detail += (f" ({entry.get('phase', 'reference')}): "
                   f"{entry.get('reason')}")
        print(detail, file=sys.stderr, flush=True)
        for log in entry.get("logs", ()):
            print(f"  log: {log}", file=sys.stderr, flush=True)
    if args.json:
        print(json.dumps(result.to_json(), indent=2))
    else:
        print(result.markdown(), end="")
    if report_dir is not None:
        say(f"wrote {report_dir / 'calibration.md'} and {report_dir / 'calibration.json'}")
    measured_layers = {layer.layer for layer in result.layers
                       if layer.case_count > 0}
    failed_layers = {entry.get("layer") for entry in result.failed}
    return 1 if failed_layers - measured_layers else 0


def _point_line(k: int, total: int, pr: PointResult, x_param: str) -> str:
    res = pr.result
    if res is None:
        outcome = f"failed: {pr.error}"
    elif res.status == "met":
        worst = outputs.by_name("delay_worst_s")
        outcome = (f"met, N={res.n_stages}, delay "
                   f"{outputs.format_output(worst, worst.derive(res))}")
        if res.simulated == 0:
            outcome += " (cached)"
    elif res.status == "cannot_meet":
        outcome = f"cannot meet, best N={res.best_n}"
    elif res.status == "failed":
        outcome = f"failed: {res.error}"
    else:
        outcome = "cancelled"
    return f"[{k}/{total}] {_point_label(pr, x_param)}: {outcome}"


def _point_label(pr: PointResult, x_param: str) -> str:
    return (f"{curve_label(pr.point.curve)} | {x_param}={pr.point.x} | "
            f"max_tran {pr.point.max_tran_ns:g} ns")


def _run_points(tech: Tech, plan, sweep_id: str, csv_out: PointsCsv) -> tuple[list[PointResult], bool]:
    """Run the plan in a worker thread, printing and saving each point as it arrives.
    On Ctrl-C cancel and wait for the worker. Returns (points, interrupted)."""
    cancel = CancelToken()
    done = object()
    inbox: queue.Queue = queue.Queue()
    box: dict = {}

    def work() -> None:
        try:
            # `solve` is read here, not bound at import, so tests can patch longhaul.cli.solve.
            for point in run_sweep(tech, plan, sweep_id, cancel=cancel, solve_fn=solve):
                inbox.put(point)
        except Cancelled:
            cancel.cancel()
        except BaseException as e:  # noqa: BLE001  re-raised in the main thread
            box["error"] = e
        finally:
            inbox.put(done)

    with cancel_on_signals(cancel, (signal.SIGINT, signal.SIGTERM),
                           word="stopping") as state:
        threading.Thread(target=work, daemon=True).start()
        points: list[PointResult] = []
        while (item := inbox.get()) is not done:
            points.append(item)
            csv_out.write(item, sweep_id)
            print(_point_line(len(points), plan.point_count, item, plan.x_param), flush=True)
    if "error" in box:
        raise box["error"]
    return points, state["interrupted"]


def _sweep(args) -> int:
    if (code := _check_overrides(args)):
        return code
    spec = load_sweep(args.sweep)  # before load_tech: a bad sweep file needs no tools
    _require_extra("sweep PNG export", "plots", "matplotlib")
    if args.html:
        _require_extra("sweep --html", "plots", "plotly")
    pool_scope = _PilotPoolScope(args.config, getattr(args, "_run", None))
    pool_scope.prestart()
    try:
        tech = _load(args.config, run=getattr(args, "_run", None))
        pool_scope.bind(tech)
        _begin_run(tech)
        if (code := _replay_guard(spec.provenance.settings if spec.provenance else None,
                                  tech, args.strict, sigma=spec.fixed.get("sigma"))):
            return code
        if args.max_points is not None:
            spec = replace(spec, max_points=args.max_points)
        plan = plan_sweep(spec, tech.cfg, tech.catalog, tech.stack, tech.th,
                          wire_rc_backend=tech.wire_rc_backend,
                          rc_precheck=partial(rc_precheck, tech))
        print("\n".join(describe(plan, preview(tech, plan))))
        if args.out is not None:
            directory = args.out
            if (directory / "points.csv").exists():
                return _fail(f"{directory} already holds a sweep (points.csv)")
            directory.mkdir(parents=True, exist_ok=True)
        else:
            sweeps_base = _run_subdir(tech, "sweeps_dir", "sweeps")
            directory = new_sweep_dir(sweeps_base, spec.name)
        sweep_id = directory.resolve().name
        write_sweep_toml(directory, plan, tech, sweep_id)
        study_log = directory / "sweep.log"
        _log_handler, detach_log = attach_file_log(study_log, scoped=False)
        try:
            print(f"log: {study_log}")
            with PointsCsv(directory / "points.csv") as csv_out:
                points, interrupted = _run_points(tech, plan, sweep_id, csv_out)
            # Matplotlib is a plot extra: importing it here keeps check and solve light.
            from longhaul.sweep_plot import write_html, write_pngs

            write_pngs(directory, plan, points, spec.outputs)
            if args.html:
                write_html(directory / "index.html", plan, points, spec.outputs)
        finally:
            detach_log()
        count = {status: sum(p.status == status for p in points)
                 for status in ("met", "cannot_meet", "failed", "cancelled")}
        print(f"points: met {count['met']}, cannot meet {count['cannot_meet']}, "
              f"failed {count['failed']}, cancelled {count['cancelled']}")
        aborted_point = next((p for p in points if p.aborted), None)
        if interrupted:
            print(f"stopped after {len(points) - count['cancelled']} of "
                  f"{plan.point_count} points")
        elif aborted_point is not None:
            done = points.index(aborted_point) + 1
            error = point_error(aborted_point) or "the solve failed"
            print(f"aborted at the first failure, after {done} of {plan.point_count} "
                  f"points: {_point_label(aborted_point, plan.x_param)}: {error}")
        print(f"wrote {directory}")
        if interrupted:
            return 130
        if aborted_point is not None:
            return 1
        return 1 if count["failed"] else 0
    finally:
        pool_scope.close()


def _metric(value: float | None, metric: str) -> str:
    """A metric in the one unit every view shows it in; an unavailable one stays n/a."""
    shown, unit = display(metric, value)
    return f"n/a {unit}" if shown is None else f"{display_text(metric, value)} {unit}"


# Why a run stopped, for the human output; the token itself stays in the JSON.
STOP_REASONS = {
    "exhausted": "the whole domain was evaluated",
    "time_limit": "time limit reached",
    "cancelled": "the run was stopped",
    "no_feasible": "no feasible design was found before the search stopped",
    "infeasible": "every candidate in the domain was evaluated and none is feasible",
    "aborted": "a candidate failed and [execution] abort_on_failure is set",
}


def _summary_row(row) -> str:
    shield = " shielded" if row.route.shielded else ""
    return (f"N={row.n_stages} {row.route.layer} {row.route.family}_{row.route.drive} "
            f"w={row.route.width_factor:g} s={row.route.spacing_factor:g}{shield} "
            f"late variation delay {_metric(row.delay_late_s, 'delay')} "
            f"window {_metric(row.window_s, 'window')} "
            f"energy {_metric(row.energy_cycle_j, 'energy')} "
            f"area {_metric(row.area_um2, 'area')} "
            f"signal pitch {_metric(row.um_per_bit, 'um_per_bit')} "
            f"worst transition {_metric(row.worst_tran_s, 'worst_tran')}")


def _optimize(args) -> int:
    if (code := _check_overrides(args)):
        return code
    problem = load_problem(args.opt)
    if args.html:
        _require_extra("optimize --html", "plots", "plotly")
    pool_scope = _PilotPoolScope(args.config, getattr(args, "_run", None))
    pool_scope.prestart()
    try:
        return _run_optimize(args, problem, pool_scope)
    finally:
        pool_scope.close()


def _run_optimize(args, problem, pool_scope: _PilotPoolScope) -> int:
    tech = _load(args.config, run=getattr(args, "_run", None))
    pool_scope.bind(tech)
    _begin_run(tech)
    check_problem(problem, tech)
    if args.jobs is not None:
        problem = replace(problem, jobs=args.jobs)
    if getattr(args, "max_minutes", None) is not None:
        problem = replace(problem, max_minutes=args.max_minutes)
    if getattr(args, "search", None) is not None:
        problem = replace(problem, search=args.search)
    if (code := _replay_guard(problem.provenance.settings if problem.provenance else None,
                              tech, args.strict, sigma=problem.sigma)):
        return code
    if args.out is not None:
        directory = args.out
        if (directory / "candidates.csv").exists():
            return _fail(f"{directory} already holds an optimization (candidates.csv)")
        directory.mkdir(parents=True, exist_ok=True)
    else:
        opt_base = _run_subdir(tech, "optimizations_dir", "optimizations")
        directory = new_optimization_dir(opt_base, problem.name)
    # The journal header lands as soon as the run directory is known (and the
    # refusal above has passed), before anything can wait on a simulation, so
    # a watcher sees the file the run will fill. A run that fails before its
    # first row removes it again below: a header alone must not make the next
    # run with this --out a refusal for a study that never happened.
    journal = CandidatesCsv(directory / "candidates.csv", problem)
    result = None
    interrupted = False
    hard_exit = False
    detach_log = None
    try:
        # Both the CLI run log and the study's own `optimize.log` receive VERBOSE
        # records so either file is self-contained for debugging.
        log_path = directory / "optimize.log"
        _log_handler, detach_log = attach_file_log(log_path, scoped=False)
        # JSON mode keeps stdout to one document; everything a person reads goes to stderr.
        human = sys.stderr if args.json else sys.stdout

        def say(message: str) -> None:
            print(message, file=human, flush=True)

        say(f"log: {log_path}")
        refs: dict[str, float] = {}
        cancel = CancelToken()
        schedule = Schedule(tech, problem.jobs)
        with cancel_on_signals(cancel, (signal.SIGINT,), word="stopping"):
            try:
                result = search(
                    schedule, problem, cancel=cancel, progress=say, refs=refs,
                    on_row=journal.write, sigma=problem.sigma)
            except (KeyboardInterrupt, Cancelled) as exc:
                cancel.cancel()
                schedule.abort()
                interrupted = True
                hard_exit = isinstance(exc, _QuitNow)
            finally:
                schedule.shutdown(wait=False)
    except BaseException:
        journal.close()
        if not journal.rows:
            journal.path.unlink(missing_ok=True)
        raise
    finally:
        if detach_log is not None:
            detach_log()
        journal.close()
    if interrupted and not journal.rows:
        journal.path.unlink(missing_ok=True)
        print("stopped", file=sys.stderr)
        return 130
    # The scored view is built once, from the references the run froze, and every
    # export below reads it: an interrupted run still publishes what it finished.
    result_rows = result.rows if result is not None else journal.rows
    result_refs = result.refs if result is not None else refs
    weight_changes = tuple(result.weight_changes) if result is not None else ()
    final_weights = (dict(result.weights) if result is not None
                     and result.weights is not None else problem.final_weights)
    final_expression = (result.expression if result is not None
                        and result.expression is not None
                        else (None if result is not None and result.weights is not None
                              and any(result.weights.values())
                              else problem.final_expression))
    final_problem = replace(problem, weights=final_weights,
                            expression=final_expression,
                            weight_changes=weight_changes)
    recorded_problem = replace(problem, weight_changes=weight_changes)
    views = scored_view(final_problem, result_rows, result_refs)
    publish_candidates(directory / "candidates.csv", views)
    if interrupted:
        # A second Ctrl-C exits at once: the journal's finished rows and their
        # scored exports are kept, without waiting for in-flight work.
        if journal.rows:
            write_problem(directory, recorded_problem, tech,
                          candidates=len(journal.rows))
            best_view = best_of(views)
            if best_view is not None:
                write_best(directory, best_view, final_problem,
                           stopped="cancelled")
            write_pareto(directory, views)
            if args.html:
                write_optimize_html(directory / "optimize.html", views)
        print("stopped", file=sys.stderr, flush=True)
        if hard_exit:
            pool_scope.close()
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(130)
        return 130
    assert result is not None
    write_problem(directory, recorded_problem, tech,
                  candidates=len(result.rows))
    best = find_view(views, result.best) if result.best is not None else None
    if best is not None:
        write_best(directory, best, final_problem, stopped=result.stopped)
    front = write_pareto(directory, views)
    if args.html:
        write_optimize_html(directory / "optimize.html", views)

    reference = views[0] if views else None
    if reference is not None:
        say(f"reference: {_summary_row(reference)}")
    if best is not None:
        say(f"best: N={best.n_stages} {best.route.layer} {best.route.family}_"
            f"{best.route.drive} w={best.route.width_factor:g} "
            f"s={best.route.spacing_factor:g}"
            f"{' shielded' if best.route.shielded else ''} | "
            f"late variation delay {_metric(best.delay_late_s, 'delay')}, "
            f"window {_metric(best.window_s, 'window')}, "
            f"energy {_metric(best.energy_cycle_j, 'energy')}, "
            f"area {_metric(best.area_um2, 'area')}, "
            f"signal pitch {_metric(best.um_per_bit, 'um_per_bit')}, "
            f"worst transition {_metric(best.worst_tran_s, 'worst_tran')}, "
            f"objective {score_text(best.score)}")
    else:
        say("no feasible design")
    for change in weight_changes:
        if change.expression is not None:
            say(f"weights changed at point {change.after_points}: "
                f"expression={change.expression}")
        else:
            weights_text = ", ".join(
                f"{metric}={change.weights.get(metric, 0.0):g}"
                for metric in METRICS)
            say(f"weights changed at point {change.after_points}: {weights_text}")
    points, cached_points, fresh_points = point_counts(result.rows)
    cached_part = f" ({cached_points:,} cached)" if cached_points else ""
    summary = [f"{points:,} point{'s' if points != 1 else ''} solved{cached_part}"]
    if fresh_points > 0:
        summary.append(f"{max(0.0, result.elapsed_s) / fresh_points:.1f} s/point")
    summary.append(f"{result.waves:,} wave{'s' if result.waves != 1 else ''}")
    slot_pct = result.slot_use_pct
    if slot_pct is not None:
        summary.append(f"slots {slot_pct:.0f}% busy")
    summary.append(f"stopped: {result.stopped}")
    say(" · ".join(summary))
    say(f"stop reason: {STOP_REASONS.get(result.stopped, result.stopped)}")
    if result.aborted_by is not None:
        say(f"aborted by: {_summary_row(result.aborted_by)}")
        if result.aborted_by.reason:
            say(f"reason: {result.aborted_by.reason}")
    say(f"pareto: {front} designs")
    say(f"wrote {directory}")
    cancelled = result.stopped == "cancelled"
    if cancelled:
        say("stopped")
    # The document exists only when a winner does; a run cancelled before one has
    # nothing to hand a script and still exits 130.
    if args.json and best is not None:
        print(json.dumps(best_document(best, final_problem,
                                       stopped=result.stopped), indent=2))
    if cancelled:
        return 130
    if result.stopped == "aborted":
        return 1
    return 0 if result.best is not None else 1


def _install_gui_sigint_handler(app, on_sigint):
    """Wake the Qt event loop cleanly on SIGINT using `set_wakeup_fd` + `QSocketNotifier`."""
    import contextlib
    import socket
    from PyQt6.QtCore import QSocketNotifier

    @contextlib.contextmanager
    def _managed():
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        rsock = wsock = notifier = None
        prev_fd = None
        prev_sig = None
        wakeup_installed = False
        sig_installed = False
        triggered = False
        try:
            rsock, wsock = socket.socketpair()
            rsock.setblocking(False)
            wsock.setblocking(False)
            prev_fd = signal.set_wakeup_fd(wsock.fileno(), warn_on_full_buffer=False)
            wakeup_installed = True
            # Keep a no-op Python SIGINT handler so Python never raises KeyboardInterrupt
            # inside arbitrary Qt slots; `set_wakeup_fd` wakes `QSocketNotifier` instead.
            prev_sig = signal.signal(signal.SIGINT, lambda _signum, _frame: None)
            sig_installed = True
            notifier = QSocketNotifier(rsock.fileno(), QSocketNotifier.Type.Read, app)

            def _on_wakeup() -> None:
                nonlocal triggered, sig_installed
                received = bytearray()
                try:
                    while True:
                        chunk = rsock.recv(64)
                        if not chunk:
                            break
                        received.extend(chunk)
                except BlockingIOError:
                    pass
                if int(signal.SIGINT) not in received:
                    return
                if triggered:
                    return
                triggered = True
                if sig_installed:
                    signal.signal(signal.SIGINT, prev_sig)
                    sig_installed = False
                on_sigint()

            notifier.activated.connect(_on_wakeup)
            yield
        finally:
            if notifier is not None:
                try:
                    notifier.setEnabled(False)
                    notifier.deleteLater()
                except RuntimeError:
                    pass
            if sig_installed:
                signal.signal(signal.SIGINT, prev_sig)
            if wakeup_installed:
                signal.set_wakeup_fd(prev_fd)
            if rsock is not None:
                rsock.close()
            if wsock is not None:
                wsock.close()

    return _managed()


def _gui(args) -> int:
    # Qt is imported here so check and solve never load it.
    _require_extra("gui", "gui", "PyQt6", "matplotlib", "pyqtgraph")
    from PyQt6.QtWidgets import QApplication

    import longhaul.gui as gui
    from longhaul.gui.desktop import isolate_from_desktop
    from longhaul.gui.icon import install_app_icon
    from longhaul.gui.session import GuiSession
    from longhaul.gui.theme import install_theme

    app = QApplication.instance()
    if app is None:
        isolate_from_desktop()
        app = QApplication([sys.argv[0]])
    assert isinstance(app, QApplication)
    install_app_icon(app)
    theme_override = getattr(args, "theme", None)
    startup_theme = theme_override
    if startup_theme is None:
        config_path = getattr(args, "config", None)
        startup_theme = read_gui_theme(config_path) if config_path is not None else None
    install_theme(app, startup_theme)
    # The study files first: a bad one needs no tools. `demo --gui` has none.
    # The loading window shows at once; a failed load exits the app with 1
    # (recorded on the session), which still maps to `_fail`'s exit code.
    # No window local: the session owns the window, so a reload can free it.
    resume_state = getattr(args, "_resume_state", None)
    cache_from = getattr(args, "cache_from", None)
    if not cache_from and isinstance(resume_state, dict):
        stored = resume_state.get("cache_from")
        if isinstance(stored, (list, tuple)):
            cache_from = list(stored)
    session = GuiSession(args.config, solve_path=getattr(args, "solve", None),
                         sweep_path=getattr(args, "sweep", None),
                         opt_path=getattr(args, "opt", None),
                         run=getattr(args, "_run", None),
                         log_path=getattr(args, "_log_path", None),
                         resume_state=getattr(args, "_resume_state", None),
                         cache_from=cache_from or (),
                         theme=theme_override)
    echoed_cache_from = False

    def echo_cache_from(report) -> None:
        nonlocal echoed_cache_from
        if echoed_cache_from:
            return
        echoed_cache_from = True
        # A warning reaches stderr through the console log handler already.
        print(report.summary(), file=sys.stderr)

    session.on_cache_from_report = echo_cache_from
    try:
        with _install_gui_sigint_handler(app, getattr(session, "request_close", session.close)):
            session.start()
            code = app.exec()
    finally:
        session.close()
    if code == 130:  # the user cancelled the launch load: exit quietly
        return 130
    if code:
        return _fail(session.startup_error or "the GUI failed to load its config")
    return 0


DEMO_CONFIG = Path(__file__).parent / "demo" / "demo.toml"


def _demo(args) -> int:
    """The packaged demo: the shipped config, no arguments needed."""
    if args.gui:
        return _gui(args)
    return _solve(args)


def _init_cmd(args) -> int:
    dest = args.path
    if dest == "-":
        print(config_init.render_config_template(args.template), end="")
        return 0
    try:
        written = config_init.write_config_template(
            Path(dest), template=args.template, force=args.force)
    except FileExistsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: cannot write {e.filename or dest}: {e.strerror or e}",
              file=sys.stderr)
        return 1
    print(f"wrote {written} (template: {args.template})")
    print(f"next: edit paths/regexes in {written}, then run:")
    print(f"  longhaul check --root /tmp/lh-run --config {written}")
    return 0


def _install_skills_cmd(args) -> int:
    """Install (or list) the bundled agent skills; creates no run directory."""
    from longhaul.skill_install import (DestModifiedError, bundled_skills,
                                        install_skills, skill_description)

    if args.list:
        for skill_md in bundled_skills():
            print(f"{skill_md.parent.name} — {skill_description(skill_md)}")
        return 0
    target = Path.home() if args.global_ else Path(args.path)
    try:
        written = install_skills(target, force=args.force, dry_run=args.dry_run)
    except DestModifiedError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: cannot read or write {e.filename or 'a file'}: "
              f"{e.strerror or e}", file=sys.stderr)
        return 2
    verb = "would write" if args.dry_run else "wrote"
    for path in written:
        print(f"{verb} {path}")
    if written and not args.dry_run:
        print("Agents: ask your user before installing; the skill loads in a "
              "new session in some harnesses, or read the file directly now.")
    return 0


REMOVED_CALIBRATE_FLAGS = {
    "--target-pct": "--target-pct was removed; use --tolerance PCT instead",
    "--golden-um": ("--golden-um was removed; path.mesh_rc_fraction and "
                    "solve.tran_step_divisor are calibrated automatically"),
    "--solve": "--solve was removed; use --set KEY=VALUE instead",
}


class _Parser(argparse.ArgumentParser):
    """Argument parser that names replacements for removed calibrate flags."""

    removed_flags: dict[str, str] | None = None

    def error(self, message: str) -> NoReturn:
        notes = [text for flag, text in (self.removed_flags or {}).items()
                 if flag in message]
        if notes:
            message = message + "\n" + "\n".join(notes)
        super().error(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="longhaul", formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Topic help: 'longhaul help <topic>' — logs, results, config,\nstudies, agents, calibration (see 'longhaul help').")
    parser.removed_flags = REMOVED_CALIBRATE_FLAGS
    sub = parser.add_subparsers(dest="command", required=True,
                                 parser_class=_Parser)
    for name, handler, help_text in (
        ("check", _check, "validate the config and list the catalog"),
        ("solve", _solve, "find the repeater count for a route"),
        ("calibrate", _calibrate, "calibrate per-layer auto transient step and mesh settings"),
        ("doctor", _doctor, "diagnose a config: paths, a local sample probe, and the farm"),
        ("sweep", _sweep, "sweep route parameters and plot the results"),
        ("optimize", _optimize, "search route designs by simulation"),
        ("gui", _gui, "open the GUI"),
    ):
        p = sub.add_parser(name, help=help_text,
                           formatter_class=argparse.RawDescriptionHelpFormatter,
                           epilog=COMMAND_EPILOGS[name])
        p.add_argument("--config", type=Path, required=(name != "gui"), default=None,
                       help="path to the TOML config"
                            + (" (optional with --resume / --resume-last)" if name == "gui" else ""))
        p.add_argument("--root", type=Path, default=None,
                       help="launch-directory workspace umbrella "
                            "(default: $LONGHAUL_ROOT or ./longhaul)")
        p.set_defaults(handler=handler)
        if name == "check":
            p.add_argument("--update", action="store_true",
                           help="add the missing options to the config at their "
                                "defaults, delete obsolete keys, and rewrite old "
                                "[sides]/obsolete keys in the given study files "
                                "(the only command that writes them; a new numbered "
                                "backup is kept)")
            p.add_argument("--solve", type=Path, default=None,
                           help="also check (or --update) this Solve file's [sides] "
                                "form and obsolete keys")
            p.add_argument("--sweep", type=Path, default=None,
                           help="also check (or --update) this Sweep file's [sides] "
                                "form and obsolete keys")
            p.add_argument("--opt", type=Path, default=None,
                           help="also check (or --update) this Optimize file's [sides] "
                                "form and obsolete keys")
        if name == "solve":
            p.add_argument("--solve", type=Path, default=None,
                           help="start from this Solve TOML file (see README)")
            p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                           help="override a RouteInputs field (repeatable)")
            p.add_argument("--max-tran-ns", type=float, default=None,
                           help="maximum stage transition in ns (default: from config)")
            p.add_argument("--json", action="store_true", help="print the full result as JSON")
            p.add_argument("--accurate", action="store_true",
                           help="also solve with unreduced cell netlists and at least "
                                f"{ACCURATE_MESH_PIECES} mesh pieces per stage, and compare "
                                "every metric")
        if name == "calibrate":
            p.removed_flags = REMOVED_CALIBRATE_FLAGS
            p.add_argument("--tolerance", type=float, default=0.2, metavar="PCT",
                           help="allowed worst deviation in percent (default: 0.2)")
            p.add_argument("--max-tran-ns", type=float, default=None,
                           help="maximum stage transition in ns (default: from config)")
            p.add_argument("--layers", nargs="+", default=None, metavar="LAYER",
                           help="routing layers to calibrate (default: every stack layer)")
            p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                           help="override a RouteInputs field (repeatable)")
            p.add_argument("--jobs", type=int, default=None, metavar="N",
                           help="simulations/solves in flight (default: all local slots or farm cap)")
            p.add_argument("--max-cases-per-layer", type=int, default=6, metavar="N",
                           help="case cap per layer (default: 6)")
            p.add_argument("--json", action="store_true", help="print the full result as JSON")
        if name == "doctor":
            p.add_argument("--local", action="store_true",
                           help="skip the farm section (no LSF job)")
        if name == "sweep":
            p.add_argument("--sweep", type=Path, required=True, help="path to the sweep TOML")
            p.add_argument("--max-points", type=int, default=None,
                           help="route budget (overrides the sweep file)")
            p.add_argument("--out", type=Path, default=None,
                           help="run directory (default: a new one under the "
                                "run's sweeps directory)")
            p.add_argument("--html", action="store_true", help="also write index.html")
            p.add_argument("--strict", action="store_true",
                           help="refuse a replay whose settings changed")
        if name == "optimize":
            p.add_argument("--opt", type=Path, required=True,
                           help="path to the optimizer problem TOML")
            p.add_argument("--jobs", type=int, default=None,
                           help="candidates in flight (defaults to the configured job cap or half the workers)")
            p.add_argument("--max-minutes", type=float, default=None, metavar="MIN",
                           help="stop the search after this many wall-clock minutes")
            p.add_argument("--search", default=None, metavar="MODE",
                           help="search algorithm: batch (default, async) or pattern")
            p.add_argument("--out", type=Path, default=None,
                           help="run directory (default: a new one under the "
                                "run's optimizations directory)")
            p.add_argument("--html", action="store_true", help="also write optimize.html")
            p.add_argument("--strict", action="store_true",
                           help="refuse a replay whose settings changed")
            p.add_argument("--json", action="store_true", help="print the best design as JSON")
        if name == "gui":
            p.add_argument("--theme", choices=GUI_THEMES, default=None,
                           help="desktop color theme for this session (default: [gui] theme, else longhaul)")
            p.add_argument("--resume", type=Path, default=None, metavar="RUN_DIR",
                           help="resume a previous GUI run directory (requires matching version)")
            p.add_argument("--resume-last", action="store_true",
                           help="resume the latest saved GUI session in the workspace runs directory")
            p.add_argument("--cache-from", nargs="+", action="extend", default=None,
                           metavar="PATTERN",
                           help="read probes from other runs' caches (glob, quote it; "
                                "repeatable); new probes still go to this run")
            p.add_argument("--solve", type=Path, default=None,
                           help="load this Solve TOML into the Solve tab at startup")
            p.add_argument("--sweep", type=Path, default=None,
                           help="open the Sweep tab on this sweep TOML")
            p.add_argument("--opt", type=Path, default=None,
                           help="open the Optimize tab on this optimizer problem TOML")
    p = sub.add_parser("demo", help="solve the packaged demo route, offline",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog=COMMAND_EPILOGS["demo"])
    p.add_argument("--config", type=Path, default=DEMO_CONFIG,
                   help="path to the TOML config (default: the packaged demo)")
    p.add_argument("--root", type=Path, default=None,
                   help="launch-directory workspace umbrella "
                        "(default: $LONGHAUL_ROOT or ./longhaul)")
    p.add_argument("--gui", action="store_true", help="open the GUI on the demo config")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="override a RouteInputs field (repeatable)")
    p.add_argument("--max-tran-ns", type=float, default=None,
                   help="maximum stage transition in ns (default: from config)")
    p.add_argument("--json", action="store_true", help="print the full result as JSON")
    p.set_defaults(handler=_demo)
    p = sub.add_parser("init",
                       help="write a starter config.toml template",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog=COMMAND_EPILOGS["init"])
    p.add_argument("path", nargs="?", default="config.toml",
                   help="output config path, or - for stdout (default: config.toml)")
    p.add_argument("--template", choices=config_init.TEMPLATES, default="ngspice",
                   help="starter template: ngspice (Magic RC, default) or spectre (custom RC)")
    p.add_argument("--force", action="store_true",
                   help="overwrite an existing file at path")
    p.set_defaults(handler=None)
    p = sub.add_parser("install-skills",
                       help="install the bundled AI-agent skill(s) for "
                            "Claude Code/OpenCode/Codex",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog=COMMAND_EPILOGS["install-skills"])
    p.add_argument("path", nargs="?", default=".",
                   help="project directory to install into (default: .)")
    p.add_argument("--global", dest="global_", action="store_true",
                   help="install into the home directory instead of path")
    p.add_argument("--list", action="store_true",
                   help="list the bundled skills without installing")
    p.add_argument("--force", action="store_true",
                   help="overwrite a differing existing skill copy")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be written, writing nothing")
    p.set_defaults(handler=None)
    p = sub.add_parser("help", help="show topic help (longhaul help <topic>)",
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("topic", nargs="?", choices=sorted(TOPICS),
                   help="topic to show (default: list topics)")
    p.set_defaults(handler=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "gui":
        if args.resume is None and not args.resume_last and args.config is None:
            parser.error("the following arguments are required: --config (or --resume / --resume-last)")
        if args.resume is not None and args.resume_last:
            parser.error("--resume and --resume-last cannot be combined")
        if args.resume is not None:
            conflicts = [flag for flag, val in (
                ("--root", args.root), ("--solve", args.solve),
                ("--sweep", args.sweep), ("--opt", args.opt),
            ) if val is not None]
            if conflicts:
                parser.error(f"--resume cannot be combined with {', '.join(conflicts)}")
        elif args.resume_last:
            conflicts = [flag for flag, val in (
                ("--solve", args.solve), ("--sweep", args.sweep), ("--opt", args.opt),
            ) if val is not None]
            if conflicts:
                parser.error(f"--resume-last cannot be combined with {', '.join(conflicts)}")
    if args.command == "help":
        # Topic help is pure text: no run directory, no log line (as --help).
        if args.topic is None:
            print("longhaul help <topic> — topics:")
            for name in sorted(TOPICS):
                print(f"  {name:<10} {TOPICS[name].splitlines()[0]}")
        else:
            print(TOPICS[args.topic])
        return 0
    if args.command == "init":
        return _init_cmd(args)
    if args.command == "install-skills":
        return _install_skills_cmd(args)
    previous_run = None
    run_pinned = False
    log_path = None
    try:
        # Creating the run umbrella can itself fail (a read-only launch
        # directory or --root): that is an ordinary OSError exit below,
        # never a traceback before the error handling is in place.
        if args.command == "gui" and (args.resume is not None or args.resume_last):
            from longhaul.gui.state import find_last_resumable_run, load_gui_state

            resume_dir = find_last_resumable_run(args.root) if args.resume_last else args.resume
            snapshot = load_gui_state(resume_dir)
            args._resume_state = snapshot
            if args.config is None:
                args.config = Path(snapshot["config_path"])
            run = open_run_paths(resume_dir, activate=False)
        else:
            run = create_run_paths(root=getattr(args, "root", None), activate=False)
        run.configure_matplotlib_env()
        previous_run = set_run_paths(run)
        run_pinned = True
        log_path = configure(log_dir=run.logs_dir, name=f"{args.command}.log")
        args._run = run
        args._log_path = log_path
        logger("cli").verbose("start command=%s run_id=%s root=%s log=%s argv=%s",
                              args.command, run.run_id, run.root, log_path,
                              sys.argv[1:] if argv is None else argv)
        code = args.handler(args)
        logger("cli").verbose("finish command=%s exit=%d", args.command, code)
        return code
    except KeyboardInterrupt as exc:
        logger("cli").info("interrupted by user (KeyboardInterrupt)")
        if isinstance(exc, _QuitNow):
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(130)
        return 130
    except Cancelled:
        logger("cli").info("cancelled")
        return 130
    except ConfigError as e:
        logger("cli").info("config error: %s", e, exc_info=True)
        print(f"error: {e}" + (f" (log: {log_path})" if log_path is not None else ""),
              file=sys.stderr)
        config_path = getattr(args, "config", None)
        hint = ("" if config_path is None
                else config_update.config_hint(Path(config_path)))
        if hint:
            print(hint, file=sys.stderr)
        return 1
    except (RouteError, PlanError) as e:
        logger("cli").info("plan/route error: %s", e, exc_info=True)
        if log_path is not None:
            return _fail(f"{e} (log: {log_path})")
        return _fail(str(e))
    except OSError as e:
        logger("cli").info("I/O error: %s", e, exc_info=True)
        detail = f"cannot read or write {e.filename or 'a file'}: {e.strerror or e}"
        if log_path is not None:
            return _fail(f"{detail} (log: {log_path})")
        return _fail(detail)
    except Exception:
        logger("cli").exception("unhandled exception during longhaul %s", args.command)
        raise
    finally:
        if run_pinned:
            set_run_paths(previous_run)


if __name__ == "__main__":
    sys.exit(main())

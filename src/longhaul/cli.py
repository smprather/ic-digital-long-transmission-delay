"""Command line: check, solve, sweep and gui."""

import argparse
import contextlib
import dataclasses
import json
import math
import queue
import signal
import sys
import threading
from dataclasses import replace
from pathlib import Path

from longhaul import outputs
from longhaul.cache import run_settings
from longhaul.errors import ConfigError, PlanError, RouteError
from longhaul.liberty import find_libraries
from longhaul.logging_setup import configure
from longhaul.model import RouteInputs, default_route
from longhaul.ngspice import CancelToken
from longhaul.optimize import Schedule, objective, search
from longhaul.optimize_io import (
    CandidatesCsv,
    best_document,
    new_optimization_dir,
    write_best,
    write_pareto,
    write_problem,
)
from longhaul.optimize_io import write_html as write_optimize_html
from longhaul.optimize_spec import check_problem, load_problem
from longhaul.solve import SolveResult, solve
from longhaul.sweep import (
    PointResult,
    curve_label,
    describe,
    plan_sweep,
    preview,
    run_sweep,
)
from longhaul.sweep_io import (
    PointsCsv,
    changed_settings,
    new_sweep_dir,
    replay_changes,
    settings_digests,
    write_sweep_toml,
)
from longhaul.sweep_plot import write_html, write_pngs
from longhaul.sweep_spec import load_sweep
from longhaul.tech import Tech, load_tech

_BOOLS = {"true": True, "false": False, "1": True, "0": False}


@contextlib.contextmanager
def cancel_on_signals(cancel: CancelToken, signums: tuple[int, ...]):
    """Cancel `cancel` on any of `signums` instead of raising, then restore the old
    handlers. Used so Ctrl-C stops a run cleanly and keeps what was finished."""
    def handler(signum, frame) -> None:
        cancel.cancel()

    previous = [(n, signal.signal(n, handler)) for n in signums]
    try:
        yield
    finally:
        for n, old in previous:
            signal.signal(n, old)


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def _parse_sets(pairs: list[str]) -> dict:
    """Convert key=value pairs by RouteInputs field type; raise RouteError on any problem."""
    fields = {f.name: f.type for f in dataclasses.fields(RouteInputs)}
    out: dict = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise RouteError(f"--set expects key=value, got {pair!r}")
        if key not in fields:
            raise RouteError(f"unknown --set key {key!r}; valid keys: {', '.join(fields)}")
        kind = fields[key]
        try:
            if kind in (int, "int"):
                out[key] = int(value)
            elif kind in (float, "float"):
                out[key] = float(value)
            elif kind in (bool, "bool"):
                out[key] = _BOOLS[value.lower()]
            else:
                out[key] = value
        except (ValueError, KeyError):
            raise RouteError(f"{key}: cannot convert {value!r} to {getattr(kind, '__name__', kind)}") from None
    return out


def _check(args) -> int:
    tech = load_tech(args.config)
    pvt = tech.pvt
    print(f"PVT: {pvt.corner} {pvt.voltage:g} V {pvt.temperature:.1f} C")
    print("libraries:")
    for path, _vth in find_libraries(tech.cfg):
        print(f"  {path}")
    print("cells:")
    for (vth, family, drive), cell in sorted(tech.catalog.cells.items()):
        print(f"  {vth} {family} {drive} {cell.name}")
    if tech.catalog.warnings:
        print("warnings:")
        for warning in tech.catalog.warnings:
            print(f"  {warning}")
    print("layers:")
    for layer in tech.stack.routing:
        spacing = layer.min_spacing(layer.min_width_um)
        print(f"  {layer.name} min_width={layer.min_width_um:g} min_spacing={spacing:g}")
    return 0


def _run_solve(tech: Tech, route: RouteInputs, max_tran_ns: float) -> tuple[SolveResult | None, bool]:
    """Run solve in a worker thread; on Ctrl-C cancel it and wait. Returns (result, interrupted)."""
    cancel = CancelToken()
    box: dict = {}

    def work() -> None:
        try:
            box["result"] = solve(tech, route, max_tran_ns, cancel=cancel)
        except BaseException as e:  # re-raised in the main thread
            box["error"] = e

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    interrupted = False
    while worker.is_alive():
        try:
            worker.join(0.2)
        except KeyboardInterrupt:
            interrupted = True
            cancel.cancel()
    if "error" in box:
        raise box["error"]
    return box.get("result"), interrupted


def _print_summary(result: SolveResult) -> None:
    print(f"status: {result.status}")
    if result.status == "met":
        for group in ("timing", "repeaters", "energy", "polarity"):
            shown = [o for o in outputs.in_group(group) if outputs.shown(o, result)]
            if not shown:
                continue
            print(f"{group}:")
            for output in shown:
                print(f"  {output.label}: {outputs.format_output(output, output.derive(result))}")
        print(f"simulated: {result.simulated}, cached: {result.cached}, seconds: {result.seconds:.4g}")
    elif result.status == "cannot_meet":
        print(f"best: {result.best_n} stages, worst transition {result.best_worst_tran_s * 1e9:.4g} ns")
    elif result.status == "failed":
        print(f"error: {result.error}")
    for warning in result.warnings:
        print(f"warning: {warning}")


def _solve(args) -> int:
    # Validate --set and --max-tran-ns before load_tech so a typo needs no tools.
    overrides = _parse_sets(args.set)
    if args.max_tran_ns is not None and not (math.isfinite(args.max_tran_ns)
                                             and args.max_tran_ns > 0):
        return _fail(f"--max-tran-ns must be a finite number above 0, got {args.max_tran_ns}")
    tech = load_tech(args.config)
    route = replace(default_route(tech.cfg, tech.catalog, tech.stack), **overrides)
    max_tran_ns = args.max_tran_ns if args.max_tran_ns is not None else tech.cfg.default_max_tran_ns
    result, interrupted = _run_solve(tech, route, max_tran_ns)
    if interrupted:
        return 130
    if args.json:
        print(json.dumps(result.to_json(), indent=2))
    else:
        _print_summary(result)
    return 0 if result.status in ("met", "cannot_meet") else 1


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
    return (f"[{k}/{total}] {curve_label(pr.point.curve)} | {x_param}={pr.point.x} | "
            f"max_tran {pr.point.max_tran_ns:g} ns: {outcome}")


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
        except BaseException as e:  # noqa: BLE001  re-raised in the main thread
            box["error"] = e
        finally:
            inbox.put(done)

    interrupted = False

    def on_sigint(signum, frame) -> None:
        # Cancel instead of raising, so Ctrl-C never lands between a point and its CSV row.
        nonlocal interrupted
        interrupted = True
        cancel.cancel()

    previous = signal.signal(signal.SIGINT, on_sigint)
    try:
        threading.Thread(target=work, daemon=True).start()
        points: list[PointResult] = []
        while (item := inbox.get()) is not done:
            points.append(item)
            csv_out.write(item, sweep_id)
            print(_point_line(len(points), plan.point_count, item, plan.x_param), flush=True)
    finally:
        signal.signal(signal.SIGINT, previous)
    if "error" in box:
        raise box["error"]
    return points, interrupted


def _sweep(args) -> int:
    spec = load_sweep(args.sweep)  # before load_tech: a bad sweep file needs no tools
    tech = load_tech(args.config)
    changed = replay_changes(spec, tech)
    if changed:
        print(f"warning: settings changed since this sweep was recorded: {', '.join(changed)}",
              file=sys.stderr)
        if args.strict:
            return 2
    if args.max_points is not None:
        spec = replace(spec, max_points=args.max_points)
    plan = plan_sweep(spec, tech.cfg, tech.catalog, tech.stack, tech.th)
    print("\n".join(describe(plan, preview(tech, plan))))
    if args.out is not None:
        directory = args.out
        if (directory / "points.csv").exists():
            return _fail(f"{directory} already holds a sweep (points.csv)")
        directory.mkdir(parents=True, exist_ok=True)
    else:
        directory = new_sweep_dir(tech.cache_dir / "sweeps", spec.name)
    sweep_id = directory.resolve().name
    write_sweep_toml(directory, plan, tech, sweep_id)
    with PointsCsv(directory / "points.csv") as csv_out:
        points, interrupted = _run_points(tech, plan, sweep_id, csv_out)
    write_pngs(directory, plan, points, spec.outputs)
    if args.html:
        write_html(directory / "index.html", plan, points, spec.outputs)
    count = {status: sum(p.status == status for p in points)
             for status in ("met", "cannot_meet", "failed", "cancelled")}
    print(f"points: met {count['met']}, cannot meet {count['cannot_meet']}, "
          f"failed {count['failed']}, cancelled {count['cancelled']}")
    if interrupted:
        print(f"cancelled after {len(points) - count['cancelled']} of {plan.point_count} points")
    print(f"wrote {directory}")
    if interrupted:
        return 130
    return 1 if count["failed"] else 0


def _ns(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 1e9:.4g} ns"


def _value(value: float | None, scale: float, unit: str) -> str:
    return "n/a" if value is None else f"{value * scale:.4g} {unit}"


def _summary_row(row) -> str:
    return (f"N={row.n_stages} {row.route.layer} {row.route.family}_{row.route.drive} "
            f"w={row.route.width_factor:g} s={row.route.spacing_factor:g} "
            f"delay {_ns(row.delay_worst_s)} "
            f"energy {_value(row.energy_cycle_j, 1e12, 'pJ')} "
            f"area {_value(row.area_um2, 1.0, 'um2')}")


def _optimize(args) -> int:
    problem = load_problem(args.opt)
    tech = load_tech(args.config)
    check_problem(problem, tech)
    if args.jobs is not None:
        problem = replace(problem, jobs=args.jobs)
    if args.budget_sims is not None:
        problem = replace(problem, budget_sims=args.budget_sims)
    if problem.provenance is not None:
        changed = changed_settings(problem.provenance.settings,
                                   settings_digests(run_settings(tech)))
        if changed:
            print(f"warning: settings changed since this run was recorded: "
                  f"{', '.join(changed)}", file=sys.stderr)
            if args.strict:
                return 2
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    if args.out is not None:
        directory = args.out
        if (directory / "candidates.csv").exists():
            return _fail(f"{directory} already holds an optimization (candidates.csv)")
        directory.mkdir(parents=True, exist_ok=True)
    else:
        directory = new_optimization_dir(tech.cache_dir / "optimizations", problem.name)
    # A verbose flag raises the level; the run's log always exists, so the run can be
    # watched from another shell without the user arranging anything.
    log_path = configure("verbose" if args.debug else "debug" if args.verbose else "info",
                         log_dir=directory, name="optimize.log", debug=args.debug)
    print(f"log: {log_path}")
    refs: dict[str, float] = {}
    cancel = CancelToken()

    def on_wave(rows, writer) -> None:
        for row in rows:
            writer.write(row)

    schedule = Schedule(tech, problem.jobs)
    with cancel_on_signals(cancel, (signal.SIGINT,)):
        try:
            with CandidatesCsv(directory / "candidates.csv", problem, refs,
                               base=base) as csv_out:
                result = search(
                    schedule, problem, cancel=cancel, progress=print, refs=refs,
                    on_wave=lambda rows: on_wave(rows, csv_out))
        except KeyboardInterrupt:
            cancel.cancel()
            schedule.abort()
            print("cancelled", file=sys.stderr)
            return 130
        finally:
            schedule.shutdown(wait=False)
    write_problem(directory, problem, tech, candidates=len(result.rows))
    if result.best is not None:
        write_best(directory, result.best, problem)
    front = write_pareto(directory, result.rows, problem, result.refs)
    if args.html:
        write_optimize_html(directory / "optimize.html", result.rows, problem, result.refs)

    reference = result.rows[0] if result.rows else None
    if reference is not None:
        print(f"reference: {_summary_row(reference)}")
    if result.best is not None:
        score = objective(problem, result.best, result.refs)
        best = result.best
        print(f"best: N={best.n_stages} {best.route.layer} {best.route.family}_"
              f"{best.route.drive} w={best.route.width_factor:g} "
              f"s={best.route.spacing_factor:g} | delay {_ns(best.delay_worst_s)}, "
              f"energy {_value(best.energy_cycle_j, 1e12, 'pJ')}, "
              f"area {_value(best.area_um2, 1.0, 'um2')}, "
              f"objective {_value(score, 1.0, '')}")
    else:
        print("no feasible design")
    print(f"rows: {len(result.rows)}, new probes: {result.simulated}, "
          f"cached: {result.cached}, waves: {result.waves}, stopped: {result.stopped}")
    print(f"pareto: {front} designs")
    print(f"wrote {directory}")
    if args.json:
        if result.best is None:
            return 1
        print(json.dumps(best_document(result.best, problem), indent=2))
    if result.stopped == "cancelled":
        return 130
    return 0 if result.best is not None else 1


def _gui(args) -> int:
    # Qt is imported here so check and solve never load it.
    from PyQt6.QtWidgets import QApplication

    import longhaul.gui as gui
    from longhaul.gui.main_window import MainWindow

    app = QApplication.instance() or QApplication([sys.argv[0]])
    try:
        tech = load_tech(args.config)
    except ConfigError as e:
        gui.show_startup_error(str(e))
        return _fail(str(e))
    window = MainWindow(tech)
    window.show()
    return app.exec()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="longhaul")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, handler, help_text in (
        ("check", _check, "validate the config and list the catalog"),
        ("solve", _solve, "find the repeater count for a route"),
        ("sweep", _sweep, "sweep route parameters and plot the results"),
        ("optimize", _optimize, "search route designs by simulation"),
        ("gui", _gui, "open the GUI"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", type=Path, required=True, help="path to the TOML config")
        p.add_argument("-v", "--verbose", action="store_true",
                       help="log each wave and each stage-count probe")
        p.add_argument("--debug", action="store_true",
                       help="also log every ngspice run and cache hit")
        p.set_defaults(handler=handler)
        if name == "solve":
            p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                           help="override a RouteInputs field (repeatable)")
            p.add_argument("--max-tran-ns", type=float, default=None,
                           help="maximum stage transition in ns (default: from config)")
            p.add_argument("--json", action="store_true", help="print the full result as JSON")
        if name == "sweep":
            p.add_argument("--sweep", type=Path, required=True, help="path to the sweep TOML")
            p.add_argument("--max-points", type=int, default=None,
                           help="route budget (overrides the sweep file)")
            p.add_argument("--out", type=Path, default=None,
                           help="run directory (default: a new one under the cache)")
            p.add_argument("--html", action="store_true", help="also write index.html")
            p.add_argument("--strict", action="store_true",
                           help="refuse a replay whose settings changed")
        if name == "optimize":
            p.add_argument("--opt", type=Path, required=True,
                           help="path to the optimizer problem TOML")
            p.add_argument("--jobs", type=int, default=None,
                           help="candidates in flight (default: half the workers)")
            p.add_argument("--budget-sims", type=int, default=None,
                           help="newly simulated probes allowed (overrides the file)")
            p.add_argument("--out", type=Path, default=None,
                           help="run directory (default: a new one under the cache)")
            p.add_argument("--html", action="store_true", help="also write optimize.html")
            p.add_argument("--strict", action="store_true",
                           help="refuse a replay whose settings changed")
            p.add_argument("--json", action="store_true", help="print the best design as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configure("verbose" if getattr(args, "debug", False)
              else "info" if getattr(args, "verbose", False) else None,
              debug=getattr(args, "debug", False))
    try:
        return args.handler(args)
    except KeyboardInterrupt:
        return 130
    except (ConfigError, RouteError, PlanError) as e:
        return _fail(str(e))


if __name__ == "__main__":
    sys.exit(main())

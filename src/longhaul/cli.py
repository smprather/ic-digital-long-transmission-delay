"""Command line: check, solve and gui."""

import argparse
import dataclasses
import json
import math
import sys
import threading
from dataclasses import replace
from pathlib import Path

from longhaul import outputs
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import find_libraries
from longhaul.model import RouteInputs, default_route
from longhaul.ngspice import CancelToken
from longhaul.solve import SolveResult, solve
from longhaul.tech import Tech, load_tech

_BOOLS = {"true": True, "false": False, "1": True, "0": False}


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
        ("gui", _gui, "open the GUI"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", type=Path, required=True, help="path to the TOML config")
        p.set_defaults(handler=handler)
        if name == "solve":
            p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                           help="override a RouteInputs field (repeatable)")
            p.add_argument("--max-tran-ns", type=float, default=None,
                           help="maximum stage transition in ns (default: from config)")
            p.add_argument("--json", action="store_true", help="print the full result as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.handler(args)
    except (ConfigError, RouteError) as e:
        return _fail(str(e))


if __name__ == "__main__":
    sys.exit(main())

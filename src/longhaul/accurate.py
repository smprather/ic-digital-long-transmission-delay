"""Accurate solve: re-solve with unreduced cell netlists and a fine wire mesh.

The interactive settings trade accuracy for speed: cell netlists reduced by
the RC reducer and a coarse auto-sized wire mesh. This check re-solves the same
route with `[spice.lpe.reduce] algorithm = "none"` (the same extractions,
unreduced) and at least `ACCURATE_MESH_PIECES` mesh pieces per stage, and lays
every result metric side by side with the current answer, with signed
absolute and relative differences. When the stage counts differ, the current
count is also simulated accurately, so the answer's move and the model error
read separately.
"""

import copy
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from longhaul import outputs
from longhaul.config import ACCURATE_MESH_PIECES, Config
from longhaul.errors import Cancelled
from longhaul.execution import ProbeExecutor, run_executor
from longhaul.logging_setup import logger
from longhaul.model import RouteInputs, end_spec, route_facts
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.outputs import EM_DASH, Output
from longhaul.probe import simulate
from longhaul.solve import SolveResult, solve

ACCURATE_PI_PER_SPAN = ACCURATE_MESH_PIECES
# A row whose relative change exceeds this, in either comparison, is emphasised.
BOLD_REL_PCT = 1.0


def accurate_cfg(cfg: Config) -> Config:
    """`cfg` with unreduced cell netlists and at least 10 mesh pieces per stage."""
    return replace(cfg, reduce_algorithm="none", accurate_mesh=True)


def is_already_accurate(cfg: Config) -> bool:
    return cfg.reduce_algorithm == "none" and cfg.accurate_mesh


def accurate_tech(tech):
    """A shallow copy of `tech` with the accurate config, as calibrate makes its
    variants. It shares the run, caches and compute budget; the netlist memo is
    keyed by the reduction settings, so it builds its own unreduced files."""
    variant = copy.copy(tech)
    object.__setattr__(variant, "cfg", accurate_cfg(tech.cfg))
    # An unreduced run never reads the reducer binary, so its input snapshot
    # leaves it out, as `input_file_hashes` does for that config: the
    # stale-input check would otherwise see the binary as having left, and
    # unreduced probe keys would change with every reducer build.
    hashes = getattr(tech, "file_hashes", None)
    binary = tech.cfg.reduce_binary
    if hashes is not None and binary is not None and tech.cfg.reduce_algorithm != "none":
        dropped = str(Path(binary).resolve())
        object.__setattr__(variant, "file_hashes",
                           {path: digest for path, digest in hashes.items() if path != dropped})
    return variant


def _settings(cfg: Config) -> dict:
    return {"algorithm": cfg.reduce_algorithm, "mesh": cfg.mesh,
            "min_mesh_pieces": ACCURATE_MESH_PIECES if cfg.accurate_mesh else 0}


@dataclass(frozen=True)
class Delta:
    abs_value: float | None
    rel_pct: float | None
    abs_text: str
    rel_text: str


def delta_for(output: Output, current: Any, other: Any) -> Delta | None:
    """`other` - `current` for a numeric output; None for text, a missing side,
    or a stage index (which stage is worst has no meaningful difference)."""
    if output.kind not in ("number", "integer"):
        return None
    if output.kind == "integer" and output.name.endswith("_stage"):
        return None
    numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool)
                  and math.isfinite(v) for v in (current, other))
    if not numeric:
        return None
    diff = other - current
    rel = diff / abs(current) * 100.0 if current != 0 else None
    if rel is None:
        rel_text = EM_DASH
    elif round(rel, 1) == 0:  # no "-0.0%" for a change too small to show
        rel_text = "0.0%"
    else:
        rel_text = f"{rel:+.1f}%"
    return Delta(diff, rel, outputs.format_delta(output, diff), rel_text)


@dataclass(frozen=True)
class Row:
    """One table line. A group header has `name == ""` and `label` the title."""

    group: str | None
    name: str
    label: str
    output: Output | None
    values: tuple[Any, ...]
    cells: tuple[str, ...]
    deltas: tuple[Delta | None, ...]
    bold: bool = False


def _value(output: Output, result: SolveResult) -> Any:
    return output.derive(result) if result.probe is not None else None


@dataclass(frozen=True)
class AccurateComparison:
    current: SolveResult
    accurate: SolveResult
    accurate_at_current_n: SolveResult | None
    current_settings: dict
    accurate_settings: dict

    def columns(self) -> list[tuple[str, SolveResult]]:
        cols = [("Current", self.current), ("Accurate", self.accurate)]
        if self.accurate_at_current_n is not None:
            cols.append((f"Accurate @ N={self.current.n_stages}", self.accurate_at_current_n))
        return cols

    def pairs(self) -> list[tuple[str, str, int]]:
        """Each delta pair: its JSON name, its header and the column it compares."""
        pairs = [("accurate", "Δ", 1)]
        if self.accurate_at_current_n is not None:
            pairs.append(("accurate_at_current_n", f"Δ @ N={self.current.n_stages}", 2))
        return pairs

    def _row(self, group: str | None, output: Output, label: str) -> Row:
        results = [r for _, r in self.columns()]
        values = tuple(_value(output, r) for r in results)
        cells = tuple(outputs.format_output(output, v) for v in values)
        deltas = tuple(delta_for(output, values[0], values[i]) for _, _, i in self.pairs())
        bold = any(d is not None and d.rel_pct is not None and abs(d.rel_pct) > BOLD_REL_PCT
                   for d in deltas)
        return Row(group, output.name, label, output, values, cells, deltas, bold)

    def rows(self) -> list[Row]:
        results = [r for _, r in self.columns()]
        none = tuple(None for _ in self.pairs())
        statuses = tuple(r.status for r in results)
        rows = [Row(None, "status", "Status", None, statuses, statuses, none)]
        stages = outputs.by_name("n_stages")
        rows.append(self._row(None, stages, outputs.label(stages, self.current)))
        for group in outputs.groups():
            shown = []
            for output in outputs.in_group(group):
                if output.name == "n_stages":
                    continue
                showing = [r for r in results
                           if r.probe is not None and outputs.shown(output, r)]
                if showing:
                    shown.append(self._row(group, output, outputs.label(output, showing[0])))
            if shown:
                title = outputs.group_title(group)
                rows.append(Row(group, "", title, None, (), (), ()))
                rows.extend(shown)
        return rows

    def to_json(self) -> dict:
        names = [name for name, _, _ in self.pairs()]
        rows = []
        for row in self.rows():
            if not row.name:
                continue
            rows.append({
                "group": row.group, "name": row.name, "label": row.label,
                "values": list(row.values), "display": list(row.cells),
                "deltas": [{"vs": vs, "delta_abs": d.abs_value, "delta_rel_pct": d.rel_pct}
                           for vs, d in zip(names, row.deltas) if d is not None],
            })
        return {
            "current": self.current.to_json(),
            "accurate": self.accurate.to_json(),
            "accurate_at_current_n": (self.accurate_at_current_n.to_json()
                                      if self.accurate_at_current_n is not None else None),
            "settings": {"current": self.current_settings, "accurate": self.accurate_settings},
            "rows": rows,
        }

    def text(self) -> str:
        """The settings line and a fixed-width table; `*` marks a change over 1%."""
        header = ["Metric", *(title for title, _ in self.columns())]
        for _, title, _ in self.pairs():
            header += [f"{title} abs", f"{title} rel"]
        table: list[list[str] | str] = [header]
        for row in self.rows():
            if not row.name:
                table.append(f"{row.label}:")
                continue
            line = [("  " if row.group else "") + row.label, *row.cells]
            for d in row.deltas:
                line += ["", ""] if d is None else [d.abs_text, d.rel_text]
            line[-1] += " *" if row.bold else ""
            table.append(line)
        widths = [max(len(r[i]) for r in table if isinstance(r, list))
                  for i in range(len(header))]
        out = [settings_line(self), ""]
        for r in table:
            if isinstance(r, str):
                out.append(r)
                continue
            first = r[0].ljust(widths[0])
            rest = [cell.rjust(widths[i + 1]) for i, cell in enumerate(r[1:])]
            out.append("  ".join([first, *rest]).rstrip())
        out.append("")
        out.append(f"* |Δ rel| over {BOLD_REL_PCT:g}%")
        return "\n".join(out)


def _mesh_label(settings: dict) -> str:
    mesh = settings["mesh"]
    text = "mesh auto" if mesh == "auto" else f"mesh {mesh:g} um"
    minimum = settings.get("min_mesh_pieces", 0)
    if minimum:
        text += f" (>= {minimum} pieces/stage)"
    return text


def settings_line(cmp: AccurateComparison) -> str:
    cur, acc = cmp.current_settings, cmp.accurate_settings
    return (f"Current: {cur['algorithm']}, {_mesh_label(cur)} · "
            f"Accurate: {acc['algorithm']}, {_mesh_label(acc)}")


def _checked(result: SolveResult, cancel: CancelToken | None) -> SolveResult:
    if result.status == "cancelled":
        raise Cancelled("cancelled")
    raise_if_cancelled(cancel)
    return result


def _same_n(acc, route: RouteInputs, max_tran_ns: float, current: SolveResult,
            accurate: SolveResult, cancel: CancelToken | None, simulate_fn,
            executor: ProbeExecutor | None = None) -> SolveResult:
    """The current answer's N and end arrangement, simulated with the accurate tech."""
    assert current.n_stages is not None
    end = end_spec(acc.cfg, acc.catalog, route,
                   "restorer" if current.polarity_fix == "restorer" else None)
    extra = {"executor": executor} if executor is not None else {}
    probe = simulate_fn(acc, route, current.n_stages, cancel, end=end,
                        max_tran_ns=max_tran_ns, **extra)
    raise_if_cancelled(cancel)
    feasible = probe.infeasible is None
    met = feasible and probe.worst_tran_s() <= current.max_tran_s
    # The unreduced solve already measured this driver. Its stage count and
    # end cell may differ, so rebuild the wire and load facts for this probe.
    facts = None
    if feasible and accurate.facts is not None:
        wire = acc.wire(route, end_cell=end.cell, cancel=cancel)
        facts = route_facts(acc.cfg, acc.pvt, acc.catalog, route, wire, end,
                            probe.n_stages, accurate.facts.drive_ohms)
    return replace(
        current, status="met" if met else "cannot_meet", probe=probe,
        best_n=probe.n_stages if feasible else None,
        best_worst_tran_s=probe.worst_tran_s() if feasible else None,
        settings=accurate.settings, facts=facts,
        probe_keys=({"n": probe.n_stages, "key": probe.key, "cached": probe.cached},),
        simulated=int(not probe.cached), cached=int(probe.cached),
        ngspice_runs=probe.ngspice_runs if not probe.cached else 0,
        seconds=probe.seconds, error=None, error_logs=(),
        warnings=(), failed=(), start_n=1, fast_seed=None,
        polarity_delay_even_s=None, polarity_delay_restorer_s=None)


def accurate_solve(tech, route: RouteInputs, max_tran_ns: float, *,
                   cancel: CancelToken | None = None,
                   progress: Callable[[str], None] | None = None,
                   sigma: float | None = None,
                   solve_fn: Callable[..., SolveResult] = solve, simulate_fn=simulate,
                   executor: ProbeExecutor | None = None) -> AccurateComparison:
    """Solve `route` as configured and with the accurate variant, and compare.

    The current solve is normally a cache hit (the Solve tab just ran it). A
    failed or unmet side still compares; a cancel anywhere raises Cancelled.
    The accurate solve keeps the tech's seed: a seed only picks where the
    search starts, and every count it reports comes from accurate decks.
    All three phases share one executor when one is selected (owned here when
    not supplied), so the same-N probe runs where the study's probes run.
    """
    say = progress or (lambda _msg: None)

    def tagged(tag: str) -> Callable[[str], None]:
        return lambda message: say(f"{tag}: {message}")

    acc = accurate_tech(tech)
    owned = executor is None
    selected = run_executor(tech) if owned else executor
    try:
        extra = {"executor": selected} if selected is not None else {}
        say("current settings: solving")
        current = _checked(solve_fn(tech, route, max_tran_ns, cancel=cancel,
                                    progress=tagged("current"), sigma=sigma, **extra), cancel)
        say("accurate settings: solving")
        accurate = _checked(solve_fn(acc, route, max_tran_ns, cancel=cancel,
                                     progress=tagged("accurate"), sigma=sigma, **extra), cancel)
        same_n = None
        if (current.n_stages is not None and accurate.n_stages is not None
                and current.n_stages != accurate.n_stages):
            say(f"accurate settings: simulating the current N={current.n_stages}")
            same_n = _same_n(acc, route, max_tran_ns, current, accurate, cancel,
                             simulate_fn, executor=selected)
        return AccurateComparison(current, accurate, same_n,
                                  _settings(tech.cfg), _settings(acc.cfg))
    finally:
        if owned and selected is not None:
            try:
                selected.close()
            except Exception as error:  # noqa: BLE001 - cleanup must not hide result
                logger("accurate").warning("closing the executor failed: %s", error)

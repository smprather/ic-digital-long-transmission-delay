"""An optimizer run's directory: its problem, candidates CSV, best design and Pareto front."""

import csv
import json
import os
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, fields, replace
from importlib.util import find_spec
from pathlib import Path

import longhaul
from longhaul.model import ROUTE_SCALAR_FIELDS, RouteInputs
from longhaul.optimize import CandidateRow, ScoredCandidate, display, score_text
from longhaul.optimize_spec import Problem, Provenance, dump_problem
from longhaul.sweep_io import new_sweep_dir, provenance_settings

ACCENT = "#257de0"
GREY = "#9aa4b2"

ROUTE_COLUMNS = ROUTE_SCALAR_FIELDS
# Base delay first, then the variation-aware measurements the objectives read.
MEASURE_COLUMNS = ("delay_worst_s", "delay_base_s", "delay_late_s", "window_s",
                   "sigma_early_s", "sigma_late_s", "worst_tran_s",
                   "energy_cycle_j", "area_um2", "ir_drop_pct")
RAW_COLUMNS = (ROUTE_COLUMNS + ("max_tran_ns", "sigma_multiplier", "status", "reason", "n_stages",
                                "space_um", "track_pitch_um", "um_per_bit", "tracks_per_bit")
               + MEASURE_COLUMNS
               + ("wave", "seconds", "simulated", "cached", "finish_order"))
CSV_COLUMNS = (ROUTE_COLUMNS + ("max_tran_ns", "sigma_multiplier", "status", "reason", "n_stages",
                                "space_um", "track_pitch_um", "um_per_bit", "tracks_per_bit")
               + MEASURE_COLUMNS
               + ("objective", "transition_met", "feasible", "eligible", "pareto",
                  "rejections", "wave", "seconds", "simulated", "cached",
                  "finish_order"))
PARETO_COLUMNS = (ROUTE_COLUMNS + ("max_tran_ns", "sigma_multiplier", "n_stages",
                                   "space_um", "track_pitch_um", "um_per_bit", "tracks_per_bit",
                                   "delay_worst_s", "delay_base_s", "delay_late_s",
                                   "window_s", "sigma_early_s", "sigma_late_s", "worst_tran_s",
                                   "energy_cycle_j", "area_um2", "ir_drop_pct",
                                   "objective", "finish_order"))


def new_optimization_dir(root: Path, name: str) -> Path:
    return new_sweep_dir(root, name)


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def write_problem(directory: Path, problem: Problem, tech, candidates: int = 0,
                  *, sigma: float | None = None) -> Path:
    if sigma is None:
        sigma = problem.sigma
    prov = Provenance(
        config=str(Path(tech.cfg.path).resolve()), version=longhaul.__version__,
        settings=provenance_settings(tech, sigma=sigma), candidates=candidates)
    path = Path(directory) / "optimize.toml"
    path.write_text(dump_problem(replace(problem, provenance=prov)))
    return path


def _raw_document(row: CandidateRow) -> dict:
    doc = {f.name: getattr(row.route, f.name) for f in fields(RouteInputs)}
    doc.update(max_tran_ns=row.max_tran_ns, sigma_multiplier=row.sigma_multiplier,
               status=row.status, reason=row.reason,
               n_stages=row.n_stages, space_um=row.space_um,
               track_pitch_um=row.track_pitch_um, um_per_bit=row.um_per_bit,
               tracks_per_bit=row.tracks_per_bit,
               delay_worst_s=row.delay_worst_s,
               delay_base_s=row.delay_base_s, delay_late_s=row.delay_late_s,
               window_s=row.window_s,
               sigma_early_s=row.sigma_early_s, sigma_late_s=row.sigma_late_s,
               worst_tran_s=row.worst_tran_s, energy_cycle_j=row.energy_cycle_j,
               area_um2=row.area_um2, ir_drop_pct=row.ir_drop_pct,
               wave=row.wave, seconds=row.seconds,
               simulated=row.simulated, cached=row.cached,
               finish_order=row.finish_order)
    return doc


def _scored_document(view: ScoredCandidate) -> dict:
    doc = _raw_document(view.row)
    doc.update(objective=view.score, transition_met=view.transition_met,
               feasible=view.feasible, eligible=view.eligible, pareto=view.pareto,
               rejections="; ".join(view.rejections))
    return doc


class CandidatesCsv:
    """The raw journal: one row per evaluated candidate, flushed as it arrives so an
    interrupted run keeps what it finished. The scored export replaces it."""

    def __init__(self, path: Path, problem: Problem):
        self.path = Path(path)
        self.problem = problem
        self.rows: list[CandidateRow] = []
        self._file = open(self.path, "w", newline="")  # noqa: SIM115  kept open between writes
        self._writer = csv.writer(self._file)
        self._writer.writerow(RAW_COLUMNS)
        self._file.flush()

    def write(self, row: CandidateRow) -> None:
        if row.finish_order <= 0:
            row = replace(row, finish_order=len(self.rows) + 1)
        self.rows.append(row)
        doc = _raw_document(row)
        self._writer.writerow(_cell(doc[c]) for c in RAW_COLUMNS)
        self._file.flush()

    def write_rows(self, rows: Sequence[CandidateRow]) -> None:
        for row in rows:
            self.write(row)

    def close(self) -> None:
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def publish_candidates(path: Path, views: Sequence[ScoredCandidate]) -> Path:
    """Replace `path` with the scored candidates, atomically: the staging file is
    written beside it and renamed over it, so a reader never sees a partial export
    and a crash never leaves one."""
    path = Path(path)
    handle = tempfile.NamedTemporaryFile("w", newline="", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp",
                                         delete=False)
    published = False
    try:
        with handle:
            writer = csv.writer(handle)
            writer.writerow(CSV_COLUMNS)
            for order, view in enumerate(views, start=1):
                doc = _scored_document(view)
                if not doc.get("finish_order"):
                    doc["finish_order"] = order
                writer.writerow(_cell(doc[c]) for c in CSV_COLUMNS)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
        published = True
    finally:
        if not published:
            os.unlink(handle.name)
    return path


def best_document(candidate, problem: Problem, stopped: str | None = None) -> dict:
    """The best design as JSON. Raw SI values only; the score is null when it could
    not be computed, which a valid zero never is."""
    doc = {
        "route": asdict(candidate.route),
        "max_tran_ns": candidate.max_tran_ns,
        "sigma_multiplier": getattr(candidate, "sigma_multiplier", None),
        "status": candidate.status,
        "n_stages": candidate.n_stages,
        "um_per_bit": getattr(candidate, "um_per_bit", None),
        "tracks_per_bit": getattr(candidate, "tracks_per_bit", None),
        "delay_worst_s": candidate.delay_worst_s,
        "delay_base_s": getattr(candidate, "delay_base_s", None),
        "delay_late_s": getattr(candidate, "delay_late_s", None),
        "window_s": getattr(candidate, "window_s", None),
        "sigma_early_s": getattr(candidate, "sigma_early_s", None),
        "sigma_late_s": getattr(candidate, "sigma_late_s", None),
        "worst_tran_s": candidate.worst_tran_s,
        "energy_cycle_j": candidate.energy_cycle_j,
        "area_um2": candidate.area_um2,
        "ir_drop_pct": getattr(candidate, "ir_drop_pct", None),
        "polarity_fix": candidate.polarity_fix,
        "objective": getattr(candidate, "score", None),
    }
    if stopped is not None:
        doc["stopped"] = stopped
    if problem.expression is not None:
        doc["expression"] = problem.expression
    if problem.weight_changes:
        doc["weights"] = dict(problem.final_weights)
        if problem.final_expression is not None:
            doc["expression"] = problem.final_expression
        doc["weight_changes"] = [
            ({"after_points": change.after_points, "expression": change.expression}
             if change.expression is not None
             else {"after_points": change.after_points, "weights": dict(change.weights)})
            for change in problem.weight_changes
        ]
    return doc


def write_best(directory: Path, best, problem: Problem,
               stopped: str | None = None) -> Path:
    path = Path(directory) / "best.json"
    path.write_text(json.dumps(best_document(best, problem, stopped=stopped),
                               indent=2) + "\n")
    return path


def write_pareto(directory: Path, views: Sequence[ScoredCandidate]) -> int:
    """Write pareto.csv and, when Matplotlib is installed, pareto.png.

    Return the number of non-dominated candidates."""
    front = [v for v in views if v.pareto]
    path = Path(directory) / "pareto.csv"
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(PARETO_COLUMNS)
        for order, view in enumerate(front, start=1):
            doc = _raw_document(view.row)
            doc["objective"] = view.score
            if not doc.get("finish_order"):
                doc["finish_order"] = order
            writer.writerow(_cell(doc[c]) for c in PARETO_COLUMNS)
    if find_spec("matplotlib") is not None:
        _plot(Path(directory) / "pareto.png", views)
    return len(front)


def pareto_figure(views: Sequence[ScoredCandidate]):
    """The delay/energy scatter of the scored view, in the units every export uses."""
    from matplotlib.figure import Figure

    fig = Figure(figsize=(6.4, 4.2), tight_layout=True)
    ax = fig.add_subplot()
    plotted = [v for v in views if v.plottable()]
    if plotted:
        for name, subset, colour, size, ring in (
                ("evaluated", [v for v in plotted if not v.pareto], GREY, 18, False),
                ("Pareto", [v for v in plotted if v.pareto], ACCENT, 32, True)):
            if not subset:
                continue
            ax.scatter([display("delay", v.metric("delay"))[0] for v in subset],
                       [display("energy", v.energy_cycle_j)[0] for v in subset],
                       s=size, c=colour, label=name, zorder=3 if ring else 2,
                       **({"edgecolors": "black", "linewidths": 0.5} if ring else {}))
        ax.legend(loc="best", frameon=False)
    else:
        ax.text(0.5, 0.5, "no feasible pair of delay and energy",
                ha="center", va="center", transform=ax.transAxes)
    ax.set_xlabel(f"late variation delay ({display('delay', None)[1]})")
    ax.set_ylabel(f"energy per cycle ({display('energy', None)[1]})")
    ax.set_title("Optimizer candidates")
    ax.grid(alpha=0.25)
    return fig


def _plot(path: Path, views: Sequence[ScoredCandidate]) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    FigureCanvasAgg(pareto_figure(views)).print_png(path)


def _hover_text(view: ScoredCandidate) -> str:
    r = view.route
    shield = " shield" if r.shielded else ""
    return (f"{r.layer} {r.family}_{r.drive} w={r.width_factor:g} "
            f"s={r.spacing_factor:g}{shield} N={view.n_stages} "
            f"limit={view.max_tran_ns:g} ns obj={score_text(view.score)}")


def write_html(path: Path, views: Sequence[ScoredCandidate],
               title: str = "Optimizer candidates") -> None:
    import plotly.graph_objects as go

    plotted = [v for v in views if v.plottable()]
    fig = go.Figure()
    for name, subset, colour in (
            ("evaluated", [v for v in plotted if not v.pareto], GREY),
            ("Pareto", [v for v in plotted if v.pareto], ACCENT)):
        fig.add_trace(go.Scatter(
            x=[display("delay", v.metric("delay"))[0] for v in subset],
            y=[display("energy", v.energy_cycle_j)[0] for v in subset],
            mode="markers", name=name,
            marker={"size": 9 if name == "Pareto" else 6, "color": colour},
            text=[_hover_text(v) for v in subset],
            hoverinfo="text+x+y"))
    fig.update_layout(title=title, xaxis_title=f"late variation delay ({display('delay', None)[1]})",
                      yaxis_title=f"energy per cycle ({display('energy', None)[1]})",
                      template="plotly_white")
    fig.write_html(path, include_plotlyjs="cdn")

"""An optimizer run's directory: its problem, candidates CSV, best design and Pareto front."""

import csv
import json
from dataclasses import asdict, fields, replace
from pathlib import Path

import longhaul
from longhaul.cache import run_settings
from longhaul.model import RouteInputs
from longhaul.optimize import CandidateRow, feasible, objective, pareto
from longhaul.optimize_spec import METRICS, Problem, Provenance, dump_problem
from longhaul.sweep_io import new_sweep_dir, settings_digests

METRIC_OUTPUT = {"delay": "delay_worst_s", "energy": "energy_cycle_j", "area": "area_um2"}

CSV_COLUMNS = (
    tuple(f.name for f in fields(RouteInputs))
    + ("max_tran_ns", "status", "reason", "n_stages")
    + tuple(METRIC_OUTPUT[m] for m in METRICS)
    + ("objective", "feasible", "wave", "seconds", "simulated", "cached"))


def new_optimization_dir(root: Path, name: str) -> Path:
    return new_sweep_dir(root, name)


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def write_problem(directory: Path, problem: Problem, tech, candidates: int = 0) -> Path:
    prov = Provenance(
        config=str(Path(tech.cfg.path).resolve()), version=longhaul.__version__,
        settings=settings_digests(run_settings(tech)), candidates=candidates)
    path = Path(directory) / "optimize.toml"
    path.write_text(dump_problem(replace(problem, provenance=prov)))
    return path


class CandidatesCsv:
    """candidates.csv, flushed row by row so a Ctrl-C keeps what was evaluated."""

    def __init__(self, path: Path, problem: Problem, refs: dict[str, float],
                 base: RouteInputs | None = None):
        self._file = open(path, "w", newline="")  # noqa: SIM115  kept open between writes
        self._writer = csv.writer(self._file)
        self._writer.writerow(CSV_COLUMNS)
        self._file.flush()
        self.problem = problem
        self.refs = refs  # the same dict the search fills, so objective() follows it
        self.base = base

    def write(self, row: CandidateRow) -> None:
        score = objective(self.problem, row, self.refs)
        if score is None and self.base is not None and row.route == self.base:
            weighted = [m for m in METRICS if self.problem.weights.get(m, 0) > 0]
            if feasible(row, self.problem.caps) and all(
                    row.metric(m) is not None for m in weighted):
                score = 1.0
        doc = {f.name: getattr(row.route, f.name) for f in fields(RouteInputs)}
        doc.update(max_tran_ns=self.problem.max_tran_ns, status=row.status,
                   reason=row.reason, n_stages=row.n_stages,
                   delay_worst_s=row.delay_worst_s, worst_tran_s=row.worst_tran_s,
                   energy_cycle_j=row.energy_cycle_j, area_um2=row.area_um2,
                   objective=score, feasible=feasible(row, self.problem.caps),
                   wave=row.wave, seconds=row.seconds, simulated=row.simulated,
                   cached=row.cached)
        self._writer.writerow(_cell(doc.get(c)) for c in CSV_COLUMNS)
        self._file.flush()

    def close(self) -> None:
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def best_document(best: CandidateRow, problem: Problem) -> dict:
    doc = {
        "route": asdict(best.route),
        "max_tran_ns": problem.max_tran_ns,
        "status": best.status,
        "n_stages": best.n_stages,
        "delay_worst_s": best.delay_worst_s,
        "worst_tran_s": best.worst_tran_s,
        "energy_cycle_j": best.energy_cycle_j,
        "area_um2": best.area_um2,
        "polarity_fix": best.polarity_fix,
    }
    return doc


def write_best(directory: Path, best: CandidateRow, problem: Problem) -> Path:
    path = Path(directory) / "best.json"
    path.write_text(json.dumps(best_document(best, problem), indent=2) + "\n")
    return path


def _points(rows, problem, refs, flags):
    out = []
    for row, front in zip(rows, flags):
        if not row.feasible:
            continue
        out.append({
            "route": asdict(row.route),
            "n_stages": row.n_stages,
            "delay_worst_s": row.delay_worst_s,
            "energy_cycle_j": row.energy_cycle_j,
            "area_um2": row.area_um2,
            "objective": objective(problem, row, refs),
            "pareto": front,
        })
    return out


def write_pareto(directory: Path, rows, problem: Problem,
                 refs: dict[str, float]) -> int:
    """Write pareto.csv and pareto.png. Returns the number of non-dominated rows."""
    flags = pareto(rows)
    points = _points(rows, problem, refs, flags)
    front = [p for p in points if p["pareto"]]
    path = Path(directory) / "pareto.csv"
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(tuple(f.name for f in fields(RouteInputs))
                        + ("n_stages", "delay_worst_s", "energy_cycle_j", "area_um2",
                           "objective"))
        for p in front:
            writer.writerow([_cell(p["route"][f.name]) for f in fields(RouteInputs)]
                            + [_cell(p["n_stages"]), _cell(p["delay_worst_s"]),
                               _cell(p["energy_cycle_j"]), _cell(p["area_um2"]),
                               _cell(p["objective"])])
    _plot(directory / "pareto.png", points)
    return len(front)


def _plot(path: Path, points: list[dict]) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(6.4, 4.2), tight_layout=True)
    ax = fig.add_subplot()
    plotted = [p for p in points
               if p["delay_worst_s"] is not None and p["energy_cycle_j"] is not None]
    if plotted:
        other = [p for p in plotted if not p["pareto"]]
        front = [p for p in plotted if p["pareto"]]
        if other:
            ax.scatter([p["delay_worst_s"] * 1e12 for p in other],
                       [p["energy_cycle_j"] * 1e12 for p in other],
                       s=18, c="#9aa4b2", label="evaluated", zorder=2)
        if front:
            ax.scatter([p["delay_worst_s"] * 1e12 for p in front],
                       [p["energy_cycle_j"] * 1e12 for p in front],
                       s=32, c="#257de0", edgecolors="black", linewidths=0.5,
                       label="Pareto", zorder=3)
        ax.legend(loc="best", frameon=False)
    else:
        ax.text(0.5, 0.5, "no feasible pair of delay and energy",
                ha="center", va="center", transform=ax.transAxes)
    ax.set_xlabel("worst delay (ps)")
    ax.set_ylabel("energy per cycle (fJ)")
    ax.set_title("Optimizer candidates")
    ax.grid(alpha=0.25)
    FigureCanvasAgg(fig).print_png(path)


def write_html(path: Path, rows, problem: Problem, refs: dict[str, float],
               title: str = "Optimizer candidates") -> None:
    import plotly.graph_objects as go

    flags = pareto(rows)
    points = _points(rows, problem, refs, flags)
    plotted = [p for p in points
               if p["delay_worst_s"] is not None and p["energy_cycle_j"] is not None]
    fig = go.Figure()
    for name, subset, colour in (
            ("evaluated", [p for p in plotted if not p["pareto"]], "#9aa4b2"),
            ("Pareto", [p for p in plotted if p["pareto"]], "#257de0")):
        fig.add_trace(go.Scatter(
            x=[p["delay_worst_s"] * 1e12 for p in subset],
            y=[p["energy_cycle_j"] * 1e12 for p in subset],
            mode="markers", name=name,
            marker={"size": 9 if name == "Pareto" else 6, "color": colour},
            text=[f"{p['route']['layer']} {p['route']['family']}_{p['route']['drive']} "
                  f"w={p['route']['width_factor']:g} s={p['route']['spacing_factor']:g} "
                  f"N={p['n_stages']} obj={p['objective']:.4g}"
                  for p in subset],
            hoverinfo="text+x+y"))
    fig.update_layout(title=title, xaxis_title="worst delay (ps)",
                      yaxis_title="energy per cycle (fJ)", template="plotly_white")
    fig.write_html(path, include_plotlyjs="cdn")

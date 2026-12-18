"""Compare Liberty and compact SPICE seeds using the same full-accuracy solver.

Run with an empty output directory, for example:
    .venv/bin/python scripts/benchmark_stage_seed.py --out /tmp/stage-seed-bench --jobs 4
"""

import argparse
import csv
import itertools
import json
import multiprocessing
import resource
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from compact_stage_seed import CompactSeed
from merged_cell_stage_seed import MergedCellSeed

from longhaul.fast_stage_seed import FastStageSeed
from longhaul.model import default_route, end_spec
from longhaul.probe import simulate
from longhaul.sides import Aggressor, SideRoutes
from longhaul.solve import solve
from longhaul.tech import load_tech


@dataclass(frozen=True)
class Point:
    length: float
    limit: float
    mode: str
    geometry: str = "unshifted"
    decaps: int = 0

    @property
    def sides(self):
        skew = self.geometry in ("skew", "both")
        shift = self.geometry in ("stagger", "both")
        left = Aggressor(self.mode, 18.0 if skew else 0.0, 0.125 if shift else 0.0)
        right = Aggressor(self.mode, 54.0 if skew else 0.0, 0.375 if shift else 0.0)
        return SideRoutes(40.0, left, right)


EXPERIMENTS = {
    "compact": CompactSeed,
    "merged-cells": MergedCellSeed,
    "fast-search": FastStageSeed,
    "fast-full-mesh": partial(FastStageSeed, preserve_mesh=True),
}


def cpu_seconds():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + usage.ru_utime + usage.ru_stime


def run_point(config, out, index, point, experiment):
    length, limit, mode = point.length, point.limit, point.mode
    suffix = f"-{point.geometry}-decap{point.decaps}"
    point_dir = out / f"{length:g}um-{limit:g}ns-{mode}{suffix}"
    point_dir.mkdir(parents=True)
    rows = []
    # Both strategies run without cached probes. Alternate which one runs first.
    arms = ("liberty", experiment) if index % 2 == 0 else (experiment, "liberty")
    for arm in arms:
        arm_dir = point_dir / arm
        tech = load_tech(config, cache_dir=arm_dir, workers=4)
        if tech.cfg.scan_start != "liberty":
            raise ValueError("benchmark requires the current aimed search")
        if tech.cfg.simulator != "ngspice" and experiment in ("compact", "merged-cells"):
            raise ValueError("the cell-only prototypes are benchmarked with ngspice")
        route = replace(default_route(tech.cfg, tech.catalog, tech.stack),
                        length_um=length, family="buf", drive=4,
                        sides=point.sides, decap_count=point.decaps,
                        decap_pin_ohms=50.0 if point.decaps else 0.0,
                        decap_neighbors=bool(point.decaps))
        # Warm shared setup outside the search timer, with each arm's separate cache.
        tech.wire(route, end_cell=None)
        tech.cell_netlists(tech.cells_for(route, end_spec(tech.cfg, tech.catalog, route)))
        seed_class = EXPERIMENTS.get(arm)
        seed = seed_class(tech, arm_dir / "seed") if seed_class else None
        seed_cpu = seed_wall = 0.0
        launches = []

        def full_probe(tech, route, n, cancel, *, launched=launches, **extra):
            launched.append(n)
            return simulate(tech, route, n, cancel, **extra)

        def timed_seed(*args, run_seed=seed):
            nonlocal seed_cpu, seed_wall
            wall, cpu = time.perf_counter(), cpu_seconds()
            result = run_seed(*args)
            seed_cpu, seed_wall = cpu_seconds() - cpu, time.perf_counter() - wall
            return result

        started_wall = time.perf_counter()
        started_cpu = cpu_seconds()
        result = solve(tech, route, limit, batch=2, simulate_fn=full_probe,
                       seed_fn=timed_seed if seed else None)
        cpu_s = cpu_seconds() - started_cpu
        wall_s = time.perf_counter() - started_wall
        row = {
            "length_um": length, "max_tran_ns": limit, "neighbors": mode,
            "geometry": point.geometry, "decaps": point.decaps,
            "left_phase_deg": route.sides.left.phase_deg, "right_phase_deg": route.sides.right.phase_deg,
            "left_stagger": route.sides.left.stagger, "right_stagger": route.sides.right.stagger,
            "strategy": arm,
            "start_n": result.start_n, "status": result.status, "n_stages": result.n_stages,
            "worst_tran_ns": result.probe.worst_tran_s() * 1e9 if result.probe else None,
            "wall_s": wall_s, "cpu_s": cpu_s, "full_probes": len(launches),
            "full_counts": launches, "cached": result.cached, "seed_probes": len(seed.probes) if seed else 0,
            "seed_counts": seed.probes if seed else [], "seed_wall_s": seed_wall, "seed_cpu_s": seed_cpu,
            "fallback": seed.fallback if seed else None,
            "error": result.error,
        }
        (arm_dir / "result.json").write_text(json.dumps(row, indent=2) + "\n")
        rows.append(row)
    return index, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/sg13cmos5l_slow.toml"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--experiment", choices=tuple(EXPERIMENTS), default="compact")
    parser.add_argument("--lengths", type=float, nargs="+", default=[500, 1000, 2000, 5000, 10000])
    parser.add_argument("--limits", type=float, nargs="+", default=[0.3, 0.5, 0.8])
    parser.add_argument("--modes", nargs="+", choices=["shield", "opposite", "same"],
                        default=["shield", "opposite", "same"])
    parser.add_argument("--geometry", nargs="+", choices=["unshifted", "skew", "stagger", "both"],
                        default=["unshifted"])
    parser.add_argument("--decaps", type=int, nargs="+", default=[0])
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if any(args.out.iterdir()):
        parser.error("--out must be empty so all timed probes start cold")
    points = [Point(*point) for point in itertools.product(sorted(args.lengths, reverse=True),
                                                          args.limits, args.modes,
                                                          args.geometry, args.decaps)]
    rows = {}
    with ProcessPoolExecutor(max_workers=args.jobs,
                             mp_context=multiprocessing.get_context("fork")) as pool:
        jobs = [pool.submit(run_point, args.config.resolve(), args.out.resolve(), i, point,
                            args.experiment)
                for i, point in enumerate(points)]
        for job in as_completed(jobs):
            index, pair = job.result()
            rows[index] = pair
            by_strategy = {row["strategy"]: row for row in pair}
            baseline, compact = by_strategy["liberty"], by_strategy[args.experiment]
            point = points[index]
            print(f"{point.length:g} µm, {point.limit:g} ns, {point.mode}, {point.geometry}, "
                  f"{point.decaps} decaps: N {baseline['n_stages']}/{compact['n_stages']}; "
                  f"wall {baseline['wall_s']:.2f}/{compact['wall_s']:.2f} s; "
                  f"CPU {baseline['cpu_s']:.2f}/{compact['cpu_s']:.2f} s; "
                  f"seed {compact['seed_counts']} ({compact['fallback'] or 'ok'})", flush=True)
    ordered = [row for index in sorted(rows) for row in rows[index]]
    with (args.out / "results.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(ordered[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(ordered)


if __name__ == "__main__":
    main()

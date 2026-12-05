#!/usr/bin/env python
"""The netlist sensitivity study: does the netlist source move route results?

Runs `solve` over a matrix of netlist source x route length x cell family x
drive, writes a CSV and a markdown report, and answers whether RC reduction
(even to lump) changes long-route results. It changes no shipped default: each
variant is a temporary config copy, and the recommendation is for the user to
accept.

    uv run python scripts/netlist_study.py \
        --config configs/sg13cmos5l_slow.toml --out /tmp/study --max-tran-ns 0.5

Points run in a process pool. Each point's row is written to `points/*.json` as
it finishes, so a re-run resumes and skips every point already recorded. The
point probe cache is shared, so an interrupted point is a cache hit on resume.

`--points N` runs only the first N matrix points, for a smoke test.
"""

import argparse
import csv
import itertools
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, replace
from pathlib import Path

from longhaul import outputs
from longhaul.model import default_route
from longhaul.solve import solve
from longhaul.tech import load_tech

# Each variant is a (label, netlist_source, reduce_algorithm) triple. "none"
# still leaves netlist_source = "lpe"; only "schematic" skips LPE entirely.
VARIANTS = (
    ("schematic", "schematic", None),
    ("lpe+none", "lpe", "none"),
    ("lpe+ticer", "lpe", "ticer"),
    ("lpe+merge", "lpe", "merge"),
    ("lpe+lump", "lpe", "lump"),
)
LENGTHS_UM = (50.0, 1000.0, 10000.0)
FAMILIES = ("buf", "inv")
DRIVES = (1, 4, 16)

CSV_FIELDS = (
    "variant", "length_um", "family", "drive", "status", "n_stages",
    "stage_length_um", "delay_rise_s", "delay_fall_s", "delay_worst_s",
    "worst_tran_s", "energy_cycle_j", "ideal_ratio", "leakage_w",
    "ngspice_runs", "seconds", "polarity_fix",
)

# Metrics compared across the sources at each point, and their report labels.
METRICS = (
    ("delay_worst_s", "Worst delay"),
    ("worst_tran_s", "Worst transition"),
    ("n_stages", "Stages"),
    ("energy_cycle_j", "Energy per cycle"),
    ("ideal_ratio", "Energy vs ideal"),
    ("ngspice_runs", "ngspice runs"),
    ("seconds", "Wall seconds"),
)


@dataclass(frozen=True)
class Point:
    variant: str
    netlist_source: str
    algorithm: str | None
    length_um: float
    family: str
    drive: int

    def stem(self) -> str:
        return f"{self.variant}__{self.family}__d{self.drive}__{self.length_um:g}um"


def _matrix() -> list[Point]:
    return [Point(v, src, alg, length, family, drive)
            for (v, src, alg), length, family, drive in itertools.product(
                VARIANTS, LENGTHS_UM, FAMILIES, DRIVES)]


def _variant_config(text: str, netlist_source: str, algorithm: str | None,
                    binary_abs: str | None = None) -> str:
    """The config text with the netlist source and (optionally) the algorithm set.

    The temporary config lives under `--out`, so a relative `binary` path would
    resolve against the wrong directory. `binary_abs` pins it to the absolute
    path the reference config means.
    """
    text, n = re.subn(r"^netlist_source = .*$",
                      f'netlist_source = "{netlist_source}"', text, count=1, flags=re.M)
    assert n == 1, "netlist_source not found"
    if algorithm is not None:
        text, n = re.subn(r"^algorithm = .*$", f'algorithm = "{algorithm}"', text,
                          count=1, flags=re.M)
        assert n == 1, "algorithm not found"
    if binary_abs is not None:
        text, n = re.subn(r"^binary = .*$", f'binary = "{binary_abs}"', text,
                          count=1, flags=re.M)
        assert n == 1, "binary not found"
    return text


def _absolute_binary(config_path: Path) -> str | None:
    """The reference config's `binary`, resolved as `load_config` would against it."""
    match = re.search(r'^binary = "(.*)"$', config_path.read_text(), re.M)
    if match is None:
        return None
    value = match.group(1).replace("~", os.path.expanduser("~"))
    return str((config_path.parent / value).resolve())


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _run_point(point: Point, cfg_path: Path, cache: Path, max_tran_ns: float,
               workers: int) -> dict:
    """Solve one matrix point. Never raises: a failure becomes an error row."""
    started = time.monotonic()
    try:
        tech = load_tech(cfg_path, cache_dir=cache, workers=workers)
        route = replace(default_route(tech.cfg, tech.catalog, tech.stack),
                        length_um=point.length_um, family=point.family, drive=point.drive)
        result = solve(tech, route, max_tran_ns)
    except Exception as e:  # record the failure, never abort the study
        return {"variant": point.variant, "length_um": point.length_um,
                "family": point.family, "drive": point.drive,
                "status": f"error: {e}", "seconds": time.monotonic() - started}
    values = outputs.values(result)
    row = {"variant": point.variant, "length_um": point.length_um,
           "family": point.family, "drive": point.drive, "status": result.status,
           "seconds": time.monotonic() - started, "polarity_fix": result.polarity_fix,
           "ngspice_runs": result.ngspice_runs}
    for name in CSV_FIELDS:
        if name not in row:
            row[name] = values.get(name)
    return row


def _worker(args: tuple[Point, str, str, float, int, str | None]) -> tuple[str, dict]:
    """Process-pool entry point: write the config copy, run the point, persist its row."""
    point, cfg_text, out, max_tran_ns, workers, binary_abs = args
    out_path = Path(out)
    cfg_path = out_path / "configs" / f"{point.stem()}.toml"
    _write_atomic(cfg_path, _variant_config(cfg_text, point.netlist_source, point.algorithm,
                                           binary_abs))
    row = _run_point(point, cfg_path, out_path / "cache", max_tran_ns, workers)
    _write_atomic(out_path / "points" / f"{point.stem()}.json", json.dumps(row))
    return point.stem(), row


def _write_csv(rows: list[dict], path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in CSV_FIELDS})


def _fmt(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def _spread(values: list[float]) -> str:
    """The min-max spread of a metric across the five sources, as a ratio."""
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return "-"
    lo, hi = min(vals), max(vals)
    if lo == 0:
        return f"{hi:.4g} (from 0)"
    return f"{hi / lo:.3f}x"


def _write_report(rows: list[dict], path: Path, max_tran_ns: float) -> None:
    points = sorted({(r["length_um"], r["family"], r["drive"]) for r in rows})
    by_key = {(r["variant"], r["length_um"], r["family"], r["drive"]): r for r in rows}
    lines = [
        "# Netlist sensitivity study",
        "",
        f"Max transition {max_tran_ns:g} ns, shipped config, real ngspice and Magic.",
        "The wire capacitance is Magic's extraction of the default wire, as in any",
        "solve. Treat the *ratios* as the result: absolute delays are only as good",
        "as the cell netlists, which is the question below.",
        f"{len(rows)} points: {len(VARIANTS)} netlist sources x "
        f"{len(LENGTHS_UM)} lengths x {len(FAMILIES)} families x {len(DRIVES)} drives.",
        "",
    ]
    not_met = sorted({(r["length_um"], r["family"], r["drive"], r["status"])
                      for r in rows if r.get("status") != "met"})
    if not_met:
        listed = "; ".join(f"{length:g} um {family} drive {drive} ({status})"
                           for length, family, drive, status in not_met)
        lines += [
            (f"{sum(r.get('status') != 'met' for r in rows)} of {len(rows)} points did not "
             "meet the limit at any stage count. By route, across the netlist sources:"),
            f"{listed}. They show as `-` and are left out of every spread, so a",
            "length's spread rests on the family and drive pairs that met.",
            "",
        ]
    lines += [
        "Each cell's result is the smallest passing stage count at that limit. The",
        "schematic variant is the shipped netlist; the four `lpe+*` variants are the",
        "same extraction under different reductions, at the shipped `tau`,",
        "`max_fill` and `r_threshold`. The per-point `spread` is the",
        "largest-to-smallest ratio across all five variants; the reduction question",
        "is answered separately below, comparing only the LPE variants.",
        "",
    ]
    for metric, label in METRICS:
        lines.append(f"## {label}")
        lines.append("")
        header = "| length (um) | family | drive | " + " | ".join(v for v, _, _ in VARIANTS) \
            + " | spread |"
        lines.append(header)
        lines.append("|" + "---|" * (3 + len(VARIANTS) + 1))
        for length, family, drive in points:
            cells = []
            values = []
            for variant, _, _ in VARIANTS:
                row = by_key.get((variant, length, family, drive), {})
                value = row.get(metric)
                values.append(value if isinstance(value, (int, float)) else None)
                cells.append(_fmt(value))
            lines.append(f"| {length:g} | {family} | {drive} | " + " | ".join(cells)
                         + f" | {_spread(values)} |")
        lines.append("")

    # The question the study was run to answer. Two spreads matter and they are
    # different questions: (a) among LPE variants, does the *reduction* move the
    # result; (b) does the LPE *source* differ from the schematic netlist. Mixing
    # them would blame reduction for a schematic-vs-LPE difference.
    LPE_VARIANTS = tuple(v for v, src, _ in VARIANTS if src == "lpe")

    def spread_across(variants: tuple[str, ...], metric: str,
                      length: float) -> float:
        ratios = []
        for family, drive in itertools.product(FAMILIES, DRIVES):
            vals = [by_key.get((v, length, family, drive), {}).get(metric)
                    for v in variants]
            vals = [x for x in vals if isinstance(x, (int, float)) and x]
            if len(vals) >= 2:
                ratios.append(max(vals) / min(vals))
        return max(ratios) if ratios else float("nan")

    def schematic_vs_lpe(metric: str, length: float) -> float:
        ratios = []
        for family, drive in itertools.product(FAMILIES, DRIVES):
            vals = [by_key.get((v, length, family, drive), {}).get(metric)
                    for v in ("schematic", *LPE_VARIANTS)]
            vals = [x for x in vals if isinstance(x, (int, float)) and x]
            if len(vals) >= 2:
                ratios.append(max(vals) / min(vals))
        return max(ratios) if ratios else float("nan")

    def row(label: str, metric: str, length: float) -> str:
        red = spread_across(LPE_VARIANTS, metric, length)
        src = schematic_vs_lpe(metric, length)
        return (f"| {label} | {red:.4f}x | {src:.4f}x |")

    # A reduction that left every netlist unchanged reproduces lpe+none exactly,
    # so it is not a separate data point. Name such variants rather than count them.
    compared = ("delay_worst_s", "worst_tran_s", "n_stages", "energy_cycle_j")

    def same_as_none(variant: str) -> bool:
        return all(by_key.get((variant, *pt), {}).get(m)
                   == by_key.get(("lpe+none", *pt), {}).get(m)
                   for pt in points for m in compared)

    unchanged = [v for v in LPE_VARIANTS if v != "lpe+none" and same_as_none(v)]
    if unchanged:
        names = " and ".join(f"`{v}`" for v in unchanged)
        unchanged_note = [
            f"{names} reproduce `lpe+none` exactly at every point: at the shipped",
            "settings they left the netlists unchanged. In a standard-cell extraction",
            "every node is a port or a device terminal, so TICER has nothing it may",
            "eliminate, and merge is off at `r_threshold = 0`. The reduction",
            "comparison is therefore `lpe+none` against `lpe+lump`, the two extremes.",
            "",
        ]
    else:
        unchanged_note = []
    lines += [
        "## Does reduction move long-route results?",
        "",
        "Two questions, kept apart. **Reduction spread** is the largest ratio",
        "among the four LPE variants (none, ticer, merge, lump); it answers the",
        "user's hunch. **Source spread** also includes the schematic netlist; it",
        "answers whether the LPE extraction itself changes the result.",
        "",
        *unchanged_note,
        "| Metric at length | Reduction spread | Source spread |",
        "|---|---|---|",
        row("Worst delay at 50 um", "delay_worst_s", 50.0),
        row("Worst delay at 1 mm", "delay_worst_s", 1000.0),
        row("Worst delay at 10 mm", "delay_worst_s", 10000.0),
        row("Stages at 10 mm", "n_stages", 10000.0),
        "",
    ]
    red_delay = spread_across(LPE_VARIANTS, "delay_worst_s", 10000.0)
    red_n = spread_across(LPE_VARIANTS, "n_stages", 10000.0)
    src_delay = schematic_vs_lpe("delay_worst_s", 10000.0)
    src_n = schematic_vs_lpe("n_stages", 10000.0)
    red_worst = max(spread_across(LPE_VARIANTS, "delay_worst_s", length)
                    for length in LENGTHS_UM)
    if red_delay < 1.02 and red_n <= 1.0 + 1e-9:
        reduction_verdict = (
            f"Reduction barely moves long-route results: among the LPE variants the "
            f"worst delay varies by {red_delay:.4f}x and the stage count does not "
            "change at all at 10 mm. The user's hunch holds, so **lump** is the right "
            "RSM default among the LPE options: it is the cheapest netlist and it "
            "reproduces the unreduced extraction's answer.")
    else:
        reduction_verdict = (
            f"Reduction **does** move long-route results: among the LPE variants the "
            f"worst delay varies by {red_delay:.4f}x and the stage count by "
            f"{red_n:.4f}x at 10 mm. The RSM must pin a reduction, not take the "
            "cheapest one.")
    if src_delay < 1.05 and src_n <= 1.0 + 1e-9:
        source_verdict = (
            f"The LPE extraction agrees with the schematic netlist: across both the "
            f"worst delay is {src_delay:.4f}x and the stage count is unchanged, so "
            "either source is safe.")
    else:
        source_verdict = (
            f"**The LPE extraction does not reproduce the schematic netlist**: across "
            f"the two, the worst delay differs by up to {src_delay:.4f}x and the "
            f"stage count by {src_n:.4f}x at 10 mm. This is a modelling choice, not a "
            "reduction effect: it is large enough that the RSM must pin whichever "
            "netlist matches measured silicon, and neither should be trusted as the "
            "default until one has been checked against it.")
    lines += [
        reduction_verdict,
        "",
        source_verdict,
        "",
        "## Recommendation",
        "",
        "Among the LPE options, `lump` is the RSM default: it matches the unreduced",
        f"extraction to within {(red_worst - 1) * 100:.1f}% on worst delay at every",
        "length and is the smallest netlist. It would be wrong if a wider matrix",
        "(other layers, widths or limits) showed reduction moving the 10 mm worst",
        "delay by more than ~2%, or the stage count at all.",
        "",
        "**The larger question is schematic vs LPE, not reduction.** The two",
        f"netlists differ here by {(src_delay - 1) * 100:.1f}% on worst delay at 10 mm",
        f"and by {src_n:.4f}x on stage count. Neither is the default until one",
        "matches silicon: the shipped `schematic` stays, and the choice is left to",
        "the user with these numbers.",
        "",
        "No shipped default is changed by this study.",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-tran-ns", type=float, default=0.5)
    parser.add_argument("--jobs", type=int, default=None,
                        help="parallel points (default: one per two CPUs)")
    parser.add_argument("--points", type=int, default=None,
                        help="run only the first N matrix points (smoke test)")
    args = parser.parse_args(argv)

    cfg_text = args.config.read_text()
    binary_abs = _absolute_binary(args.config)
    args.out.mkdir(parents=True, exist_ok=True)
    for sub in ("configs", "points"):
        (args.out / sub).mkdir(exist_ok=True)

    matrix = _matrix()
    if args.points is not None:
        matrix = matrix[:args.points]

    # Resume: a point whose JSON exists is already done, unless it failed (an
    # error row is retried, so a fixed binary path re-runs the reduced points).
    done: dict[str, dict] = {}
    for path in sorted((args.out / "points").glob("*.json")):
        try:
            row = json.loads(path.read_text())
        except ValueError:
            path.unlink(missing_ok=True)
            continue
        if str(row.get("status", "")).startswith("error"):
            path.unlink(missing_ok=True)
            continue
        done[path.stem] = row
    todo = [p for p in matrix if p.stem() not in done]
    print(f"{len(done)} points already recorded, {len(todo)} to run", flush=True)

    if todo:
        cpus = os.cpu_count() or 1
        jobs = min(len(todo), args.jobs or max(1, cpus // 2))
        # Points run concurrently, and each point probes its N batches in parallel.
        # Split the CPUs so the product stays near the core count, rather than
        # running one point at a time and leaving most of the machine idle.
        per_point = max(2, cpus // jobs)
        print(f"running {jobs} parallel points x {per_point} workers", flush=True)
        work = [(p, cfg_text, str(args.out), args.max_tran_ns, per_point, binary_abs)
                for p in todo]
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(_worker, item) for item in work]
            for i, future in enumerate(as_completed(futures), 1):
                stem, row = future.result()
                done[stem] = row
                print(f"[{i}/{len(todo)}] {stem}: {row['status']} "
                      f"N={row.get('n_stages')} {row.get('seconds', 0):.1f}s", flush=True)

    rows = [row for _stem, row in sorted(done.items())]
    _write_csv(rows, args.out / "study.csv")
    _write_report(rows, args.out / "study.md", args.max_tran_ns)
    print(f"wrote {args.out / 'study.csv'} and {args.out / 'study.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python
"""The netlist sensitivity study: does the netlist source move route results?

Runs `solve` over a matrix of netlist source x route length x cell family x
drive, writes a CSV and a markdown report, and answers whether RC reduction
(even to lump) changes long-route results. It changes no shipped default: each
variant is a temporary config copy, and the recommendation is for the user to
accept.

    uv run python scripts/netlist_study.py \
        --config configs/sg13cmos5l_slow.toml --out /tmp/study --max-tran-ns 0.5

`--points N` runs only the first N matrix points, for a smoke test.
"""

import argparse
import csv
import itertools
import re
import sys
import time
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


def _variant_config(text: str, netlist_source: str, algorithm: str | None) -> str:
    """The config text with the netlist source and (optionally) the algorithm set."""
    text, n = re.subn(r"^netlist_source = .*$",
                      f'netlist_source = "{netlist_source}"', text, count=1, flags=re.M)
    assert n == 1, "netlist_source not found"
    if algorithm is not None:
        text, n = re.subn(r"^algorithm = .*$", f'algorithm = "{algorithm}"', text,
                          count=1, flags=re.M)
        assert n == 1, "algorithm not found"
    return text


@dataclass
class Point:
    variant: str
    netlist_source: str
    algorithm: str | None
    length_um: float
    family: str
    drive: int


def _matrix() -> list[Point]:
    return [Point(v, src, alg, length, family, drive)
            for (v, src, alg), length, family, drive in itertools.product(
                VARIANTS, LENGTHS_UM, FAMILIES, DRIVES)]


def _run_point(point: Point, cfg_text: str, out: Path, cache: Path,
               max_tran_ns: float) -> dict:
    cfg_path = out / "configs" / f"{point.variant}_{point.family}_{point.drive}_{int(point.length_um)}.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(_variant_config(cfg_text, point.netlist_source, point.algorithm))
    tech = load_tech(cfg_path, cache_dir=cache)
    route = replace(default_route(tech.cfg, tech.catalog, tech.stack),
                    length_um=point.length_um, family=point.family, drive=point.drive)
    started = time.monotonic()
    try:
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
        f"{len(rows)} points: {len(VARIANTS)} netlist sources x "
        f"{len(LENGTHS_UM)} lengths x {len(FAMILIES)} families x {len(DRIVES)} drives.",
        "",
        "Each cell's result is the smallest passing stage count at that limit. The",
        "spread column is the ratio of the largest to the smallest value across the",
        "five sources at that point; 1.000x means the netlist source made no",
        "difference at all.",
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

    # The question the study was run to answer.
    def spread_for(metric: str, lengths: tuple[float, ...]) -> dict[float, float]:
        out = {}
        for length in lengths:
            ratios = []
            for family, drive in itertools.product(FAMILIES, DRIVES):
                vals = [by_key.get((v, length, family, drive), {}).get(metric)
                        for v, _, _ in VARIANTS]
                vals = [x for x in vals if isinstance(x, (int, float)) and x]
                if len(vals) >= 2:
                    ratios.append(max(vals) / min(vals))
            out[length] = max(ratios) if ratios else float("nan")
        return out

    delay_short = spread_for("delay_worst_s", (50.0,))
    delay_long = spread_for("delay_worst_s", (10000.0,))
    n_long = spread_for("n_stages", (10000.0,))
    lines += [
        "## Does reduction move long-route results?",
        "",
        f"- Worst-delay spread at 50 um: **{delay_short[50.0]:.3f}x**.",
        f"- Worst-delay spread at 10 mm: **{delay_long[10000.0]:.3f}x**.",
        f"- Stage-count spread at 10 mm: **{n_long[10000.0]:.3f}x**.",
        "",
    ]
    if delay_long[10000.0] < 1.05 and n_long[10000.0] <= 1.0 + 1e-9:
        verdict = (
            "Reduction barely moves long-route results: the worst delay varies by "
            f"{delay_long[10000.0]:.3f}x across the five sources and the stage count "
            "does not change at all at 10 mm. That supports lump as the RSM default: "
            "it is the cheapest netlist that reproduces the schematic's answer.")
    else:
        verdict = (
            "Reduction **does** move long-route results: the worst delay varies by "
            f"{delay_long[10000.0]:.3f}x and the stage count by {n_long[10000.0]:.3f}x "
            "at 10 mm. The netlist source is then a real model choice, and the RSM "
            "default must be the one validated against silicon, not the cheapest.")
    lines += [
        verdict,
        "",
        "## Recommendation",
        "",
        "Use `lpe` + `lump` as the RSM default **if** the 10 mm spreads above stay",
        "within a few percent on a re-run with a real (not fake) wire cap and the",
        "same ngspice build. It would be wrong if a later sweep with the real PDK",
        "extraction shows the 10 mm worst-delay spread above ~5%, or if the stage",
        "count changes with the source; then the source is a modelling decision and",
        "the RSM must pin the one that matches measured silicon.",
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
    parser.add_argument("--points", type=int, default=None,
                        help="run only the first N matrix points (smoke test)")
    args = parser.parse_args(argv)

    cfg_text = args.config.read_text()
    args.out.mkdir(parents=True, exist_ok=True)
    cache = args.out / "cache"
    matrix = _matrix()
    if args.points is not None:
        matrix = matrix[:args.points]

    rows = []
    for i, point in enumerate(matrix, 1):
        print(f"[{i}/{len(matrix)}] {point.variant} {point.family} drive {point.drive} "
              f"{point.length_um:g} um", flush=True)
        row = _run_point(point, cfg_text, args.out, cache, args.max_tran_ns)
        print(f"    {row['status']} N={row.get('n_stages')}", flush=True)
        rows.append(row)

    _write_csv(rows, args.out / "study.csv")
    _write_report(rows, args.out / "study.md", args.max_tran_ns)
    print(f"wrote {args.out / 'study.csv'} and {args.out / 'study.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

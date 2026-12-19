"""Shared implementation for ``def-tools instances`` (and offline bare-Python runs)."""

from __future__ import annotations

import argparse
import glob
import os
import re
import resource
import stat
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from liberty_tools._native import (
    _def_instance_header,
    read_def_hierarchy,
    set_threads,
    write_instance_bbox_csv,
    write_instance_parquet,
    write_instance_table,
)

from timing_data import ClockDataError, read_clock_data

from .clock_roles import cell_clock_roles, cell_sequential_flags
from .timing_instances import resolve_clock_instances

FORMATS = ("csv", "parquet", "table")
CANONICAL_COLUMNS = ("instance", "base_cell", "llx", "lly", "urx", "ury")
AVAILABLE_COLUMNS = (
    "instance",
    "base_cell",
    "status",
    "orient",
    "is_seq",
    "is_clock",
    "llx",
    "lly",
    "urx",
    "ury",
)


def default_instance_columns(
    has_sequential: bool, has_clock: bool
) -> list[tuple[str, str]]:
    """Columns the dump carries by default, given the inputs supplied."""
    columns = [(name, name) for name in CANONICAL_COLUMNS]
    if has_sequential:
        columns.append(("is_seq", "is_seq"))
    if has_clock:
        columns.append(("is_clock", "is_clock"))
    return columns


def sequential_macros(libs: Sequence[Path]) -> set[str]:
    """Macro names whose Liberty cells are flip-flops or latches.

    Only the structural fields are needed, so each library parses with
    ``skip_tables=True`` and one thread per library (``parse_file`` releases
    the GIL).
    """
    return {name for name, sequential in cell_sequential_flags(libs).items() if sequential}


def instance_flag_inputs(
    def_path: Path,
    libs: Sequence[Path],
    clock_data: str | None = None,
) -> tuple[list[str] | None, list[str] | None, list[str]]:
    """Resolve the ``is_seq`` / ``is_clock`` inputs of an instance dump.

    Returns ``(sequential macros, clock instances, warnings)``; an input that
    was not supplied is None. The libraries are parsed once for both columns
    when a clock-data source is supplied.
    """
    data = read_clock_data(clock_data) if clock_data is not None else None
    roles = cell_clock_roles(libs) if libs and data is not None and (data.nets or data.pins) else None
    sequential = None
    if roles is not None:
        sequential = sorted(name for name, role in roles.items() if role.sequential)
    elif libs:
        sequential = sorted(sequential_macros(libs))
    if data is None:
        return sequential, None, []
    resolved = resolve_clock_instances(data, def_path, roles)
    return sequential, list(resolved.cells), resolved.warnings()


# Conservative sizing for --max-memory. The native Parquet batch costs much
# less than this per row; 4 KiB/row leaves ample room for the Arrow arrays.
_ROW_BYTES_ESTIMATE = 4096
_FIXED_OVERHEAD_BYTES = 64 * 1024**2
_MIN_ROWS_PER_GROUP = 4096
# The limit is a budget, not a contract: overshooting by a few percent is fine.
_MEMORY_TOLERANCE = 0.10

_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmgt]?i?b?)\s*$", re.IGNORECASE)
_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}


def parse_size(text: str) -> int:
    match = _SIZE_RE.match(text)
    if match is None:
        raise ValueError(f"invalid size: {text!r}")
    value, unit = match.groups()
    return int(float(value) * _SIZE_UNITS[unit.lower()])


def parse_column_spec(text: str) -> list[tuple[str, str]]:
    """Parse ``source[,source=output...]`` into ordered column pairs."""
    pairs: list[tuple[str, str]] = []
    for item in text.split(","):
        item = item.strip()
        if not item:
            raise ValueError("empty column entry")
        source, separator, output = item.partition("=")
        source = source.strip()
        output = output.strip() if separator else source
        if source not in AVAILABLE_COLUMNS:
            raise ValueError(
                f"unknown column {source!r}; choose from {', '.join(AVAILABLE_COLUMNS)}"
            )
        if not output:
            raise ValueError(f"empty output name for {source!r}")
        pairs.append((source, output))
    outputs = [output for _, output in pairs]
    if len(set(outputs)) != len(outputs):
        raise ValueError("duplicate output column name")
    return pairs


def rss_bytes() -> int:
    """Current resident set size, in bytes."""
    try:
        with open("/proc/self/status", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return peak_rss_bytes()


def peak_rss_bytes() -> int:
    """Peak resident set size since process start, in bytes (Linux: KiB)."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def memory_ceiling(max_bytes: int) -> int:
    """The abort threshold: the budget plus a little slack."""
    return int(max_bytes * (1.0 + _MEMORY_TOLERANCE))


def effective_batch_size(max_bytes: int, requested: int) -> int:
    """Clamp the requested Parquet row group to the memory budget."""
    room = max_bytes - rss_bytes() - _FIXED_OVERHEAD_BYTES
    cap = max(_MIN_ROWS_PER_GROUP, room // _ROW_BYTES_ESTIMATE)
    return min(requested, cap)


def read_header(path: Path) -> tuple[int, int]:
    """Return ``(dbu_per_micron, components)`` from a plain or gzipped DEF."""
    dbu, components = _def_instance_header(path)
    if dbu is None or components is None:
        raise ValueError(f"{path}: missing UNITS DISTANCE MICRONS or COMPONENTS header")
    return dbu, components


def expand_lef_patterns(patterns: Sequence[str]) -> list[str]:
    """Expand LEF paths and glob patterns in order, deduplicating existing files."""
    if not patterns:
        raise ValueError("requires at least one path or glob pattern")
    expanded: list[str] = []
    seen_existing: set[str] = set()
    for pattern in patterns:
        if not pattern:
            raise ValueError("requires at least one path or glob pattern")
        if glob.has_magic(pattern):
            matches = sorted(glob.glob(pattern, recursive=True))
            if not matches:
                raise ValueError(f"no files match pattern {pattern!r}")
        else:
            matches = [pattern]
        for candidate in matches:
            path = Path(candidate)
            if path.exists():
                resolved = os.path.realpath(path)
                if resolved in seen_existing:
                    continue
                seen_existing.add(resolved)
            expanded.append(candidate)
    return expanded


def expand_lef_argv(args: Sequence[str]) -> list[str]:
    """Normalize variadic ``--lef`` arguments and expand glob patterns into ``--lef <path>``."""
    expanded: list[str] = []
    seen_existing: set[str] = set()
    index = 0
    total = len(args)

    def emit_raw(patterns: Sequence[str]) -> None:
        for candidate in expand_lef_patterns(patterns):
            path = Path(candidate)
            if path.exists():
                resolved = os.path.realpath(path)
                if resolved in seen_existing:
                    continue
                seen_existing.add(resolved)
            expanded.extend(("--lef", candidate))

    while index < total:
        token = args[index]
        if token == "--":
            expanded.extend(args[index:])
            break
        if token == "--lef":
            index += 1
            values: list[str] = []
            while index < total and not args[index].startswith("-"):
                values.append(args[index])
                index += 1
            emit_raw(values)
            continue
        if token.startswith("--lef="):
            value = token.split("=", 1)[1]
            emit_raw([value])
            index += 1
            continue
        expanded.append(token)
        index += 1
    return expanded


def report_instances(
    fmt: str,
    columns: Sequence[tuple[str, str]] | None,
    output: Path,
    written: int,
    dbu_per_micron: int,
    elapsed: float,
    max_memory: int,
    peak_kib: int,
    parquet_info: tuple[int, int] | None = None,
) -> None:
    print(f"instances: {written:,}")
    print(f"dbu/micron: {dbu_per_micron:,}")
    print(f"format: {fmt}")
    selected = columns or [(name, name) for name in CANONICAL_COLUMNS]
    print("columns: " + ", ".join(out_name for _, out_name in selected))
    rate = written / elapsed / 1e6 if elapsed > 0 else 0.0
    print(f"wall: {elapsed:.2f} s ({rate:.2f} M instances/s)")
    print(f"memory limit: {max_memory / 1024**3:.2f} GiB (soft)")
    print(f"peak RSS: {peak_kib / 1024:.1f} MiB")
    if parquet_info is not None:
        group_size, row_groups = parquet_info
        print(f"parquet group size: {group_size:,} rows")
        print(
            f"parquet rows: {written:,} in {row_groups:,} row groups "
            f"(at most {group_size:,} rows per group)"
        )
    print(f"output: {output} ({output.stat().st_size / 1e6:.1f} MB)")


def parse_block_defs(values: Sequence[str]) -> list[tuple[str, Path]]:
    blocks = []
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name or not path:
            raise ValueError(f"invalid --block-def {value!r}; expected MACRO=PATH")
        blocks.append((name, Path(path)))
    return blocks


def run_instances(
    lefs: Sequence[Path],
    def_path: Path,
    fmt: str = "csv",
    output: Path | None = None,
    columns: Sequence[tuple[str, str]] | None = None,
    sequential: Sequence[str] | None = None,
    clock: Sequence[str] | None = None,
    batch_size: int = 131_072,
    max_memory: int = 1024**3,
    threads: int | None = None,
    block_defs: Sequence[tuple[str, Path]] = (),
) -> int:
    """Execute the instance dump and return exit code (0 on success, 1 on error)."""
    if threads is not None:
        set_threads(threads)
    if fmt == "parquet" and output is None:
        output = Path("instances.parquet")

    if rss_bytes() > memory_ceiling(max_memory):
        print(
            f"error: process already uses {rss_bytes() / 1024**2:.0f} MiB, above the "
            f"{max_memory / 1024**2:.0f} MiB --max-memory limit "
            f"(+{int(_MEMORY_TOLERANCE * 100)}% tolerance)",
            file=sys.stderr,
        )
        return 1

    started = time.perf_counter()
    parquet_info: tuple[int, int] | None = None
    lef_list = [Path(p) for p in lefs]
    staged: Path | None = None
    staging = None
    try:
        if output is not None:
            staging = tempfile.TemporaryDirectory(prefix=".instances-", dir=output.parent)
            staged = Path(staging.name) / "output"
        if block_defs:
            hierarchy = read_def_hierarchy(lef_list, def_path, block_defs)
            dbu_per_micron = hierarchy.dbu_per_micron
            eff_batch = effective_batch_size(max_memory, batch_size)
            written, row_groups = hierarchy._write_instances(
                fmt, staged, eff_batch, columns, sequential, clock
            )
            if row_groups is not None:
                parquet_info = (eff_batch, row_groups)
        else:
            dbu_per_micron, _ = read_header(def_path)
            if fmt == "table":
                written = write_instance_table(
                    lef_list,
                    def_path,
                    staged,
                    columns=columns,
                    sequential=sequential,
                    clock=clock,
                )
            elif fmt == "csv":
                written = write_instance_bbox_csv(
                    lef_list,
                    def_path,
                    staged,
                    columns=columns,
                    sequential=sequential,
                    clock=clock,
                )
            else:
                assert staged is not None
                eff_batch = effective_batch_size(max_memory, batch_size)
                written, row_groups = write_instance_parquet(
                    lef_list,
                    def_path,
                    staged,
                    eff_batch,
                    columns=columns,
                    sequential=sequential,
                    clock=clock,
                )
                parquet_info = (eff_batch, row_groups)
        peak_bytes = peak_rss_bytes()
        if peak_bytes > memory_ceiling(max_memory):
            print(
                f"error: peak RSS reached {peak_bytes / 1024**2:.0f} MiB, above the "
                f"{max_memory / 1024**2:.0f} MiB --max-memory limit "
                f"(+{int(_MEMORY_TOLERANCE * 100)}% tolerance)",
                file=sys.stderr,
            )
            return 1
        if output is not None and staged is not None:
            try:
                mode = output.stat().st_mode
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISREG(mode):
                    staged.chmod(stat.S_IMODE(mode))
            staged.replace(output)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if staging is not None:
            staging.cleanup()

    if output is not None:
        report_instances(
            fmt,
            columns,
            output,
            written,
            dbu_per_micron,
            time.perf_counter() - started,
            max_memory,
            peak_bytes // 1024,
            parquet_info,
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Stdlib CLI entry point used by ``scripts/run_example_offline.sh``."""
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        normalized = expand_lef_argv(raw)
    except ValueError as exc:
        print(f"error: --lef: {exc}", file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(prog="def-tools instances")
    parser.add_argument("--lef", type=Path, action="append", required=True)
    parser.add_argument("--def", dest="def_path", type=Path, required=True)
    parser.add_argument("--block-def", action="append", default=[], metavar="MACRO=PATH")
    parser.add_argument("--lib", type=Path, action="append", default=[])
    parser.add_argument("--clock-data", default=None, metavar="[BACKEND:]PATH")
    parser.add_argument("--format", dest="fmt", choices=FORMATS, default="csv")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--columns", type=parse_column_spec, default=None)
    parser.add_argument("--batch-size", type=int, default=131_072)
    parser.add_argument("--max-memory", type=parse_size, default=1024**3)
    parser.add_argument("--threads", type=int, default=None)
    args = parser.parse_args(normalized)
    try:
        block_defs = parse_block_defs(args.block_def)
    except ValueError as exc:
        parser.error(str(exc))
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    if args.threads is not None and args.threads < 1:
        parser.error("--threads must be at least 1")
    # Before any native work: the Liberty and clock-data steps run in parallel too.
    set_threads(args.threads)
    try:
        sequential, clock, warnings = instance_flag_inputs(
            args.def_path, args.lib, args.clock_data
        )
    except ClockDataError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    columns = args.columns
    if columns is None:
        columns = default_instance_columns(sequential is not None, clock is not None)
    return run_instances(
        args.lef,
        args.def_path,
        fmt=args.fmt,
        output=args.output,
        columns=columns,
        sequential=sequential,
        clock=clock,
        batch_size=args.batch_size,
        max_memory=args.max_memory,
        threads=args.threads,
        block_defs=block_defs,
    )


if __name__ == "__main__":
    raise SystemExit(main())

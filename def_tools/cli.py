from __future__ import annotations

from pathlib import Path
from typing import Any

import rich_click as click

from liberty_tools._native import (
    set_threads,
    write_clock_instances_csv,
    write_clock_instances_csv_from_cache,
    write_def_cache,
    write_net_shapes_csv,
    write_net_shapes_csv_from_cache,
)

from timing_data import ClockDataError, read_clock_data

from .instances import (
    AVAILABLE_COLUMNS,
    CANONICAL_COLUMNS,
    FORMATS,
    default_instance_columns,
    effective_batch_size,
    expand_lef_argv,
    memory_ceiling,
    parse_block_defs,
    parse_column_spec,
    parse_size,
    peak_rss_bytes,
    instance_flag_inputs,
    read_header,
    rss_bytes,
    run_instances,
)
from .clock_roles import cell_clock_roles
from .io_config import DEFAULT_PROBE_MIB, write_io_config
from .sdc import clock_roots_from_sdc
from .timing_instances import resolve_clock_instances
from .version import get_version

__all__ = [
    "AVAILABLE_COLUMNS",
    "CANONICAL_COLUMNS",
    "FORMATS",
    "effective_batch_size",
    "expand_lef_argv",
    "main",
    "memory_ceiling",
    "parse_column_spec",
    "parse_size",
    "peak_rss_bytes",
    "read_header",
    "rss_bytes",
]


class _SizeParam(click.ParamType):
    name = "size"

    def convert(
        self,
        value: Any,
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> int:
        if isinstance(value, int):
            return value
        try:
            return parse_size(str(value))
        except ValueError as exc:
            self.fail(str(exc), param, ctx)


class _ColumnSpecParam(click.ParamType):
    name = "spec"

    def convert(
        self,
        value: Any,
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> list[tuple[str, str]]:
        if isinstance(value, list):
            return value
        try:
            return parse_column_spec(str(value))
        except ValueError as exc:
            self.fail(str(exc), param, ctx)


class _VariadicLefCommand(click.RichCommand):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        try:
            args[:] = expand_lef_argv(args)
        except ValueError as exc:
            raise click.BadParameter(str(exc), ctx=ctx, param_hint="'--lef'") from exc
        return super().parse_args(ctx, args)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=get_version(), prog_name="def-tools")
def main() -> None:
    """Fast DEF query tools."""


@main.command(cls=_VariadicLefCommand)
@click.option(
    "--lef",
    "lefs",
    type=click.Path(dir_okay=False, path_type=Path),
    multiple=True,
    required=True,
    help="Cell LEF file(s) or glob pattern(s). Accepts multiple arguments after --lef.",
)
@click.option(
    "--def",
    "def_path",
    type=click.Path(dir_okay=False, path_type=Path),
    required=True,
    help="DEF design file (.def or .def.gz).",
)
@click.option(
    "--block-def",
    "block_def_args",
    multiple=True,
    metavar="MACRO=PATH",
    help="Expand a macro from a child .def or .def.gz. Repeat for nested block definitions.",
)
@click.option(
    "--lib",
    "libs",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    multiple=True,
    help="Liberty library. Supply it to make the is_seq column available.",
)
@click.option(
    "--clock-data",
    metavar="[BACKEND:]PATH",
    help=(
        "Clock/data classification source for is_clock, e.g. design.otd.gz or "
        "otd:design.otd.gz. Backends: otd (open timing data), names, and any "
        "installed plug-in. Net/pin sources need --lib. Exit code 3 means the "
        "backend is not installed, 4 that the source is malformed."
    ),
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(FORMATS),
    default="csv",
    show_default=True,
    help="Output format (coordinates in microns).",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Output path (defaults to stdout for csv/table, or instances.parquet for parquet).",
)
@click.option(
    "--columns",
    type=_ColumnSpecParam(),
    default=None,
    metavar="SPEC",
    help=(
        "Comma-separated columns in output order; rename with source=output, "
        "for example instance=instance_name,base_cell,llx=llx_um. "
        f"Sources: {','.join(AVAILABLE_COLUMNS)}. "
        "Defaults to the canonical six, plus is_seq with --lib and is_clock "
        "with --clock-data."
    ),
)
@click.option(
    "--batch-size",
    type=click.IntRange(min=1),
    default=131_072,
    show_default=True,
    help="Maximum rows buffered per Parquet row group.",
)
@click.option(
    "--max-memory",
    type=_SizeParam(),
    default=1024**3,
    show_default="1GiB",
    metavar="SIZE",
    help=(
        "Soft upper bound on process peak RSS, in binary units (1GB = 1 GiB); "
        "clamps the Parquet row group and aborts only after a 10% overshoot."
    ),
)
@click.option(
    "--threads",
    type=click.IntRange(min=1),
    help="Use at most N CPUs. Defaults to all logical CPUs.",
)
def instances(
    lefs: tuple[Path, ...],
    def_path: Path,
    block_def_args: tuple[str, ...],
    libs: tuple[Path, ...],
    clock_data: str | None,
    fmt: str,
    output: Path | None,
    columns: list[tuple[str, str]] | None,
    batch_size: int,
    max_memory: int,
    threads: int | None,
) -> None:
    """Dump placed instance bounding boxes (in microns) as CSV, Parquet, or table."""
    try:
        block_defs = parse_block_defs(block_def_args)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    # Before any native work: the Liberty and clock-data steps run in parallel too.
    set_threads(threads)
    try:
        sequential, clock, warnings = instance_flag_inputs(
            def_path, list(libs), clock_data
        )
    except ClockDataError as exc:
        raise _clock_data_failure(exc) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    for warning in warnings:
        click.echo(f"warning: {warning}", err=True)
    if columns is None:
        columns = default_instance_columns(sequential is not None, clock is not None)
    rc = run_instances(
        lefs,
        def_path,
        fmt=fmt,
        output=output,
        columns=columns,
        sequential=sequential,
        clock=clock,
        batch_size=batch_size,
        max_memory=max_memory,
        threads=threads,
        block_defs=block_defs,
    )
    if rc != 0:
        raise SystemExit(rc)


def _clock_data_failure(exc: ClockDataError) -> click.ClickException:
    """A click error carrying the clock-data exit code (3 backend, 4 format)."""
    failure = click.ClickException(str(exc))
    failure.exit_code = exc.exit_code
    return failure


@main.command(name="timing-instances")
@click.option(
    "--source",
    required=True,
    metavar="[BACKEND:]PATH",
    help="Clock/data source, e.g. design.otd.gz, names:PATH or a plug-in backend.",
)
@click.option(
    "--def",
    "def_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="DEF design.",
)
@click.option(
    "--lib",
    "libs",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    multiple=True,
    help="Liberty library, required for clock nets and pins.",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write here instead of stdout.",
)
@click.option(
    "--threads",
    type=click.IntRange(min=1),
    help="Use at most N CPUs. Defaults to all logical CPUs.",
)
def timing_instances(
    source: str,
    def_path: Path,
    libs: tuple[Path, ...],
    output: Path | None,
    threads: int | None,
) -> None:
    """Report clock-tree instance names from timing data and DEF connectivity."""
    set_threads(threads)
    try:
        data = read_clock_data(source)
        roles = cell_clock_roles(libs) if libs and (data.nets or data.pins) else None
        resolved = resolve_clock_instances(data, def_path, roles)
        for warning in resolved.warnings():
            click.echo(f"warning: {warning}", err=True)
        rendered = "".join(f"{name}\n" for name in resolved.cells)
        if output is None:
            click.echo(rendered, nl=False)
        else:
            output.write_text(rendered, encoding="utf-8")
    except ClockDataError as exc:
        raise _clock_data_failure(exc) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc


@main.command(name="net-shapes")
@click.option(
    "--def",
    "def_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="DEF design file. Plain .def and .def.gz are supported.",
)
@click.option(
    "--cache-dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Binary DEF cache directory from `cache create`.",
)
@click.option("--net", required=True, help="Net name to query, for example VDD.")
@click.option("--layer", required=True, help="DEF layer name to query, for example met1.")
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="CSV output path. Defaults to stdout.",
)
@click.option(
    "--threads",
    type=click.IntRange(min=1),
    help="Use at most N CPUs. Defaults to all logical CPUs.",
)
def net_shapes(
    def_path: Path | None,
    cache_dir: Path | None,
    net: str,
    layer: str,
    output: Path | None,
    threads: int | None,
) -> None:
    """Write routed shape bboxes for one net/layer as CSV."""
    if (def_path is None) == (cache_dir is None):
        raise click.UsageError("provide exactly one of --def or --cache-dir")
    set_threads(threads)
    if cache_dir is not None:
        skipped = write_net_shapes_csv_from_cache(cache_dir, net, layer, output)
    elif def_path is not None:
        skipped = write_net_shapes_csv(def_path, net, layer, output)
    if any(skipped.values()):
        click.echo(
            "warning: net-shapes skipped route pieces: "
            f"after_via={skipped['after_via']} "
            f"polygon={skipped['polygon']} "
            f"subnet={skipped['subnet']}",
            err=True,
        )


@main.group(name="cache")
def def_cache() -> None:
    """Create and use binary DEF cache directories."""


@def_cache.command(name="create")
@click.option(
    "--def",
    "def_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="DEF design file. Plain .def and .def.gz are supported.",
)
@click.option(
    "-o",
    "--output",
    "cache_dir",
    type=click.Path(file_okay=False, path_type=Path),
    required=True,
    help="Output cache directory.",
)
@click.option(
    "--threads",
    type=click.IntRange(min=1),
    help="Use at most N CPUs. Defaults to all logical CPUs.",
)
def def_cache_create(def_path: Path, cache_dir: Path, threads: int | None) -> None:
    """Convert a DEF into indexed binary cache files."""
    set_threads(threads)
    write_def_cache(def_path, cache_dir)


@main.command(name="clock-instances")
@click.option(
    "--sdc",
    "sdc_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="SDC file with create_clock/create_generated_clock commands.",
)
@click.option(
    "--def",
    "def_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="DEF design file. Plain .def and .def.gz are supported.",
)
@click.option(
    "--cache-dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Binary DEF cache directory from `cache create`.",
)
@click.option(
    "--clock-cell-pattern",
    multiple=True,
    help="Substring identifying clock tree cells. Defaults to `clk`.",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="CSV output path. Defaults to stdout.",
)
@click.option(
    "--threads",
    type=click.IntRange(min=1),
    help="Use at most N CPUs. Defaults to all logical CPUs.",
)
def clock_instances(
    sdc_path: Path,
    def_path: Path | None,
    cache_dir: Path | None,
    clock_cell_pattern: tuple[str, ...],
    output: Path | None,
    threads: int | None,
) -> None:
    """Write instances reached from SDC clock roots."""
    if (def_path is None) == (cache_dir is None):
        raise click.UsageError("provide exactly one of --def or --cache-dir")
    set_threads(threads)
    roots = clock_roots_from_sdc(sdc_path)
    if not roots:
        raise click.ClickException(f"no create_clock roots found in {sdc_path}")
    patterns = list(clock_cell_pattern)
    if cache_dir is not None:
        write_clock_instances_csv_from_cache(cache_dir, roots, patterns, output)
    elif def_path is not None:
        write_clock_instances_csv(def_path, roots, patterns, output)


@main.command(name="configure-io")
@click.option(
    "--target",
    "targets",
    type=click.Path(file_okay=False, path_type=Path),
    multiple=True,
    required=True,
    help="Writable directory to benchmark. May be provided more than once.",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("def-tools-io-config.toml"),
    show_default=True,
    help="Output TOML config path.",
)
@click.option(
    "--probe-mib",
    type=click.IntRange(min=1),
    default=DEFAULT_PROBE_MIB,
    show_default=True,
    help="Maximum benchmark file size per target.",
)
@click.option(
    "--engine",
    type=click.Choice(["auto", "internal", "fio"]),
    default="auto",
    show_default=True,
    help="Benchmark engine. Auto uses fio when available, otherwise internal.",
)
def configure_io(
    targets: tuple[Path, ...],
    output: Path,
    probe_mib: int,
    engine: str,
) -> None:
    """Benchmark storage targets and write optimized IO config."""
    results = write_io_config(list(targets), output, probe_mib=probe_mib, engine=engine)
    click.echo(f"wrote {output}")
    for result in results:
        status = "ok" if result.writable and not result.error else "skip"
        click.echo(
            f"{status} {result.path} kind={result.kind} fs={result.fs_type} "
            f"write={result.seq_write_mib_s:.1f}MiB/s read={result.seq_read_mib_s:.1f}MiB/s"
        )


if __name__ == "__main__":
    main()

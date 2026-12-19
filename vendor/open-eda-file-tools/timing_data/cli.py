"""Report on a timing-data source."""

import sys
from pathlib import Path

import rich_click as click

from liberty_tools._native import _write_otd_windows_report, set_threads

from .clock_data import ClockDataError, ClockDataFormatError, parse_source, read_clock_data
from .report import write_clock_roles_csv


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="open-eda-file-tools", prog_name="sta-tools")
@click.option(
    "--source",
    required=True,
    metavar="[BACKEND:]PATH",
    help="Clock/data source, e.g. design.otd.gz, names:PATH or a plug-in backend.",
)
@click.option(
    "--report",
    type=click.Choice(["roles", "windows"]),
    default="roles",
    show_default=True,
    help="Clock roles and domains, or individual OTD timing windows.",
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
def main(source: str, report: str, output: Path | None, threads: int | None) -> None:
    """Inspect clock roles, domains, and timing windows."""
    set_threads(threads)
    try:
        if report == "windows":
            backend, path = parse_source(source)
            if backend != "otd":
                raise click.UsageError("--report windows needs an OTD source")
            try:
                _write_otd_windows_report(path, output)
            except ValueError as exc:
                raise ClockDataFormatError(str(exc)) from exc
            return
        data = read_clock_data(source)
        if output is None:
            write_clock_roles_csv(data, sys.stdout)
        else:
            with output.open("w", encoding="utf-8", newline="") as stream:
                write_clock_roles_csv(data, stream)
    except ClockDataError as exc:
        failure = click.ClickException(str(exc))
        failure.exit_code = exc.exit_code
        raise failure from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

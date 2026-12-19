"""``waveform-tools`` command line: waveform file queries."""

from __future__ import annotations

from pathlib import Path

import rich_click as click

from . import NoEventError, NutmegFile, NutmegPlot, NutmegSeries, parse
from .version import get_version

DIRECTION = click.Choice(
    ["rise", "fall", "cross"], case_sensitive=False
)


def _parse_or_fail(path: Path) -> NutmegFile:
    try:
        return parse(path)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


def _select_plot(waveform: NutmegFile, selector: str | None) -> NutmegPlot:
    plots = waveform.plots()
    if selector is None:
        if len(plots) == 1:
            return plots[0]
        raise click.ClickException(
            f"file has {len(plots)} plots; use --plot to select one"
        )
    try:
        index = int(selector)
    except ValueError:
        try:
            return waveform.plot(selector)
        except KeyError as exc:
            raise click.ClickException(
                f"no such plot: {selector}"
            ) from exc
    try:
        return waveform.plot(index)
    except IndexError as exc:
        raise click.ClickException(str(exc)) from exc


def _variable_or_fail(plot: NutmegPlot, name: str) -> NutmegSeries:
    try:
        return plot.variable(name)
    except KeyError as exc:
        raise click.ClickException(f"no such variable: {name}") from exc


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=get_version(), prog_name="waveform-tools")
def main() -> None:
    """Waveform file tools (nutmeg reader)."""


@main.command(name="summary")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
def summary(file: Path) -> None:
    """Print file title and per-plot variable and point counts."""
    waveform = _parse_or_fail(file)
    plots = waveform.plots()
    click.echo(f"file: {file}")
    click.echo(f"title: {waveform.title or ''}")
    click.echo(f"plots: {len(plots)}")
    for index, plot in enumerate(plots):
        flags = "complex" if plot.complex else "real"
        click.echo(
            f"plot[{index}]: {plot.name} flags={flags} "
            f"variables={len(plot.variables())} points={plot.points}"
        )


@main.command(name="variables")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--plot",
    "selector",
    help="Plot index or name. Required when the file has several plots.",
)
def variables(file: Path, selector: str | None) -> None:
    """Print one TSV row per variable in the selected plot."""
    waveform = _parse_or_fail(file)
    plot = _select_plot(waveform, selector)
    click.echo("index\tname\ttype")
    for index, variable in enumerate(plot.variables()):
        click.echo(f"{index}\t{variable.name}\t{variable.kind}")


@main.command(name="measure")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.argument("variable")
@click.option(
    "--plot",
    "selector",
    help="Plot index or name. Required when the file has several plots.",
)
@click.option("--at", "at", type=float, help="value_at this axis position.")
@click.option(
    "--event",
    "event",
    type=float,
    help="first event: crossing of this threshold value.",
)
@click.option(
    "--direction",
    type=DIRECTION,
    default="cross",
    show_default=True,
    help="crossing direction for --event.",
)
@click.option("--from", "start", type=float, help="window start on the axis.")
@click.option("--to", "stop", type=float, help="window stop on the axis.")
@click.option("--min", "want_min", is_flag=True, help="minimum value.")
@click.option("--max", "want_max", is_flag=True, help="maximum value.")
def measure(
    file: Path,
    variable: str,
    selector: str | None,
    at: float | None,
    event: float | None,
    direction: str,
    start: float | None,
    stop: float | None,
    want_min: bool,
    want_max: bool,
) -> None:
    """Measure one variable: value at a position, a threshold
    crossing, or an extremum. Exactly one measure option is required."""
    chosen = (
        (at is not None)
        + (event is not None)
        + bool(want_min)
        + bool(want_max)
    )
    if chosen != 1:
        raise click.ClickException(
            "exactly one of --at, --event, --min, --max is required"
        )
    waveform = _parse_or_fail(file)
    plot = _select_plot(waveform, selector)
    series = _variable_or_fail(plot, variable)
    click.echo(f"file: {file}")
    click.echo(f"plot: {plot.name}")
    click.echo(f"variable: {series.name}")
    click.echo(f"axis: {series.axis_name}")
    try:
        if at is not None:
            click.echo(f"at: {at}")
            click.echo(f"value: {series.value_at(at)}")
        elif event is not None:
            click.echo(f"threshold: {event}")
            if start is not None:
                click.echo(f"from: {start}")
            if stop is not None:
                click.echo(f"to: {stop}")
            found = series.event(
                event, direction=direction, start=start, stop=stop
            )
            click.echo(f"direction: {direction}")
            click.echo(f"crossing: {found}")
        elif want_min:
            click.echo(f"minimum: {series.minimum()}")
        else:
            click.echo(f"maximum: {series.maximum()}")
    except NoEventError as exc:
        raise click.ClickException(str(exc)) from exc
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

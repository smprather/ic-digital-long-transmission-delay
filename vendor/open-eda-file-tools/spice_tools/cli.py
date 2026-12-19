"""``spice-tools`` command line: structural SPICE netlist queries."""

from __future__ import annotations

from pathlib import Path

import rich_click as click

from . import Instance, Param, SpiceFile, parse
from .version import get_version

DIALECT = click.Choice(
    [
        "auto",
        "hspice",
        "hsp",
        "ngspice",
        "ng",
        "spectre",
        "specter",
        "ltspice",
        "lt",
    ],
    case_sensitive=False,
)


def _params_text(params: list[Param]) -> str:
    return ",".join(f"{param.name}={param.value}" for param in params)


def _emit(rendered: str, output: Path | None) -> None:
    if output is None:
        click.echo(rendered, nl=False)
    else:
        try:
            output.write_text(rendered, encoding="utf-8")
        except OSError as exc:
            raise click.ClickException(str(exc)) from exc


def _parse_or_fail(path: Path, dialect: str) -> SpiceFile:
    try:
        return parse(path, dialect=dialect)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=get_version(), prog_name="spice-tools")
def main() -> None:
    """Structural SPICE netlist tools (placeholder scope)."""


@main.command(name="summary")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--dialect",
    type=DIALECT,
    default="auto",
    show_default=True,
    help="SPICE dialect; auto detects from the file.",
)
def summary(file: Path, dialect: str) -> None:
    """Print dialect, title, and statement counts for one file."""
    netlist = _parse_or_fail(file, dialect)
    click.echo(f"file: {file}")
    click.echo(f"dialect: {netlist.dialect}")
    click.echo(f"title: {netlist.title or ''}")
    click.echo(f"subckts: {len(netlist.subckts())}")
    click.echo(f"instances: {len(netlist.instances())}")
    click.echo(f"directives: {len(netlist.directives())}")


@main.command(name="subckts")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--dialect",
    type=DIALECT,
    default="auto",
    show_default=True,
    help="SPICE dialect; auto detects from the file.",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write TSV here instead of stdout.",
)
def subckts(file: Path, dialect: str, output: Path | None) -> None:
    """Print one TSV row per subcircuit declaration."""
    netlist = _parse_or_fail(file, dialect)
    lines = ["name\tports\tparams\tinstances\tdirectives\tline"]
    for sub in netlist.subckts():
        lines.append(
            "\t".join(
                [
                    sub.name,
                    ",".join(sub.ports),
                    _params_text(sub.params),
                    str(len(sub.instances())),
                    str(len(sub.directives())),
                    str(sub.line),
                ]
            )
        )
    _emit("\n".join(lines) + "\n", output)


@main.command(name="instances")
@click.argument(
    "file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--dialect",
    type=DIALECT,
    default="auto",
    show_default=True,
    help="SPICE dialect; auto detects from the file.",
)
@click.option(
    "--subckt",
    "subckt_name",
    help="List this subcircuit's instances instead of top-level ones.",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write TSV here instead of stdout.",
)
def instances(
    file: Path, dialect: str, subckt_name: str | None, output: Path | None
) -> None:
    """Print instances as TSV (top level, or one subcircuit's body)."""
    netlist = _parse_or_fail(file, dialect)
    if subckt_name is None:
        owner = ""
        rows: list[Instance] = netlist.instances()
    else:
        try:
            sub = netlist.subckt(subckt_name)
        except KeyError as exc:
            raise click.ClickException(f"no such subckt: {subckt_name}") from exc
        owner = sub.name
        rows = sub.instances()
    lines = ["subckt\tname\ttype\tnodes\tmodel_or_value\tparams\tline"]
    for inst in rows:
        lines.append(
            "\t".join(
                [
                    owner,
                    inst.name,
                    inst.kind,
                    ",".join(inst.nodes),
                    inst.model_or_value or "",
                    _params_text(inst.params),
                    str(inst.line),
                ]
            )
        )
    _emit("\n".join(lines) + "\n", output)

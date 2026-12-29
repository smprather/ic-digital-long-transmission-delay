"""``spice-tools`` command line: structural SPICE netlist queries."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
import sqlite3
from pathlib import Path

import rich_click as click

from . import Instance, Param, SpiceFile, fingerprint_manifest, parse, parse_command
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
    """Structural SPICE netlist and simulator argument tools."""


@main.command(name="command", context_settings={"ignore_unknown_options": True})
@click.argument("argv", nargs=-1, type=click.UNPROCESSED, required=True)
def command(argv: tuple[str, ...]) -> None:
    """Inspect a simulator argv as JSON. Put -- before the executable."""
    try:
        parsed = parse_command(argv)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(asdict(parsed), indent=2))


@main.command(name="fingerprint")
@click.argument("file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--dialect", type=DIALECT, default="auto", show_default=True)
@click.option(
    "--mode",
    type=click.Choice(["checksum", "metadata"]),
    default="checksum",
    show_default=True,
)
@click.option(
    "--cache",
    type=click.Path(dir_okay=False, path_type=Path),
    help="SQLite reference cache for repeated runs.",
)
@click.option(
    "-I", "--search-path", multiple=True, help="Append a search directory, in order."
)
@click.option(
    "--env", "variables", multiple=True, help="Track NAME or override NAME=VALUE."
)
@click.option(
    "--cwd",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Simulator working directory.",
)
@click.option(
    "--simulator-version", help="Simulator build identifier to include in the run key."
)
@click.option("--command", "invocation", help="Quoted simulator command line.")
@click.option(
    "--path-alias",
    "path_aliases",
    multiple=True,
    help="Map a path prefix to a logical token (PREFIX=TOKEN) before hashing.",
)
@click.option(
    "--manifest", is_flag=True, help="Print JSON with file identities and references."
)
def fingerprint(
    file: Path,
    dialect: str,
    mode: str,
    cache: Path | None,
    search_path: tuple[str, ...],
    variables: tuple[str, ...],
    cwd: Path | None,
    simulator_version: str | None,
    invocation: str | None,
    path_aliases: tuple[str, ...],
    manifest: bool,
) -> None:
    """Fingerprint a top deck and its resolved inputs."""
    environment = dict(os.environ)
    names = []
    for entry in variables:
        name, sep, value = entry.partition("=")
        if not name:
            raise click.BadParameter("expected NAME or NAME=VALUE", param_hint="--env")
        names.append(name)
        if sep:
            environment[name] = value
    aliases: dict[str, str] = {}
    for entry in path_aliases:
        prefix, sep, token = entry.partition("=")
        if not sep or not prefix or not token:
            raise click.BadParameter(
                "expected PREFIX=TOKEN", param_hint="--path-alias"
            )
        aliases[prefix] = token
    try:
        data = fingerprint_manifest(
            file,
            dialect=dialect,
            mode=mode,
            cache=cache,
            command=invocation,
            cwd=cwd,
            simulator_version=simulator_version,
            search_paths=search_path,
            env=environment,
            env_vars=names,
            path_aliases=aliases or None,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(data, indent=2) if manifest else data["fingerprint"])


@main.command(name="references")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--dialect", type=DIALECT, default="auto", show_default=True)
def references(file: Path, dialect: str) -> None:
    """Print direct file references and search paths as JSON."""
    netlist = _parse_or_fail(file, dialect)
    click.echo(json.dumps([ref._asdict() for ref in netlist.references()], indent=2))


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

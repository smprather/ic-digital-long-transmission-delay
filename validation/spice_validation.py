"""Passives-only ngspice test benches for flat standard-cell extractions."""

import argparse
import math
import re
import subprocess
import sys
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

DEFAULT_BINARY = "target/release/spice-subckt-rc-reduce"
TIMEOUT_SECONDS = 120
SCOPE_DIRECTIVES = {".include", ".inc", ".model", ".param", ".func", ".global"}
FET_MODELS = {"nmos", "pmos", "nfet", "pfet", "nch_mac", "pch_mac"}
SKY130_FET_PREFIXES = ("sky130_fd_pr__nfet_", "sky130_fd_pr__pfet_")


class ValidationError(Exception):
    pass


@dataclass
class Cell:
    name: str
    pins: tuple[str, ...]
    params: tuple[str, ...]
    directives: list[str] = field(default_factory=list)
    passives: list[str] = field(default_factory=list)
    devices: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass
class Extraction:
    source: Path
    directives: list[str]
    cells: dict[str, Cell]

    @property
    def passives(self):
        return sum(len(cell.passives) for cell in self.cells.values())


@dataclass
class Response:
    dc: tuple[tuple[float, ...], ...]
    frequencies: tuple[float, ...]
    ac: tuple[tuple[tuple[complex, ...], ...], ...]


def logical_lines(path):
    previous = None
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = re.split(r"[\$;]", raw, maxsplit=1)[0].strip()
        if not line or line.startswith("*"):
            continue
        if line.startswith("+"):
            if previous is None:
                raise ValidationError(
                    f"{path}:{number}: continuation without a preceding line"
                )
            previous += " " + line[1:].lstrip()
        else:
            if previous is not None:
                yield previous
            previous = line
    if previous is not None:
        yield previous


def split_parameters(tokens):
    for index, token in enumerate(tokens):
        if "=" in token or token.lower() == "params:":
            return tokens[:index], tokens[index:]
    return tokens, []


def parse_extraction(path, fet_models=()):
    path = path.resolve()
    extraction = Extraction(path, [], {})
    allowed_fets = FET_MODELS.union(model.lower() for model in fet_models)
    current = None
    element_names = set()
    for line in logical_lines(path):
        name, *tokens = line.split()
        key = name.lower()
        if key == ".subckt":
            pins, params = split_parameters(tokens)
            if current is not None or len(pins) < 2:
                raise ValidationError(
                    f"{path}: expected a flat subcircuit with at least one pin"
                )
            name, *pins = pins
            key = name.lower()
            if key in extraction.cells:
                raise ValidationError(
                    f"{path}: duplicate subcircuit {name} in different scopes; select one library section"
                )
            if len({pin.lower() for pin in pins}) != len(pins) or "0" in pins:
                raise ValidationError(
                    f"{path}: {name} has duplicate pins or an explicit pin named 0"
                )
            current = Cell(name, tuple(pins), tuple(params))
            extraction.cells[key] = current
            element_names.clear()
        elif key == ".ends":
            if current is None:
                raise ValidationError(f"{path}: .ENDS outside a subcircuit")
            current = None
        elif key in {".if", ".elseif", ".else", ".endif", ".endl"} or (
            key == ".lib" and len(tokens) == 1
        ):
            raise ValidationError(
                f"{path}: select one library section and resolve conditionals first"
            )
        elif key in SCOPE_DIRECTIVES or (key == ".lib" and len(tokens) > 1):
            (
                current.directives if current is not None else extraction.directives
            ).append(line)
        elif current is not None:
            if not key.startswith("."):
                if key in element_names:
                    raise ValidationError(
                        f"{path}: duplicate instance {name} in {current.name}"
                    )
                element_names.add(key)
            if key[0] in "rc" or (
                key[0] == "v" and len(tokens) == 3 and tokens[2] == "0"
            ):
                current.passives.append(line)
            elif key[0] == "m" and len(tokens) >= 5:
                current.devices[key] = tuple(tokens[:5])
            elif key[0] == "x":
                nodes_and_model, _ = split_parameters(tokens)
                if len(nodes_and_model) != 5:
                    raise ValidationError(
                        f"{path}: {name} is not a four-terminal MOS wrapper"
                    )
                model = nodes_and_model[-1].lower()
                if model not in allowed_fets and not model.startswith(
                    SKY130_FET_PREFIXES
                ):
                    raise ValidationError(
                        f"{path}: {name} uses unknown MOS wrapper {model}; declare it with --fet-model"
                    )
                current.devices[key] = tuple(nodes_and_model)
            elif key not in {".ic", ".nodeset"}:
                raise ValidationError(
                    f"{path}: unsupported device or directive in {current.name}: {name}"
                )
    if current is not None:
        raise ValidationError(f"{path}: missing .ENDS for {current.name}")
    if not extraction.cells:
        raise ValidationError(f"{path}: no subcircuits found")
    for cell in extraction.cells.values():
        for device, terminals in cell.devices.items():
            if device.startswith("x") and terminals[-1].lower() in extraction.cells:
                raise ValidationError(
                    f"{path}: {device} is a hierarchical instance; flatten the extraction first"
                )
    return extraction


def boundaries(original, candidate, device_terminals=False):
    if original.cells.keys() != candidate.cells.keys():
        raise ValidationError(
            f"{candidate.source}: subcircuit names differ from the original"
        )
    for key, before in original.cells.items():
        after = candidate.cells[key]
        if tuple(pin.lower() for pin in before.pins) != tuple(
            pin.lower() for pin in after.pins
        ):
            raise ValidationError(
                f"{candidate.source}: pin names or order changed in {before.name}"
            )
        if before.devices.keys() != after.devices.keys():
            raise ValidationError(
                f"{candidate.source}: device instances changed in {before.name}"
            )
        for device, first in before.devices.items():
            second = after.devices[device]
            if first[-1].lower() != second[-1].lower():
                raise ValidationError(f"{candidate.source}: model changed for {device}")
            if device_terminals and [node.lower() for node in first[:3]] != [
                node.lower() for node in second[:3]
            ]:
                raise ValidationError(
                    f"{candidate.source}: signal terminal changed for {device}; compare declared pins"
                )
        nodes = {pin.lower(): pin for pin in before.pins}
        if device_terminals:
            # Body aliases can be tied together by the transformation and
            # therefore cannot be excited as independent terminals afterward.
            # The declared body rail pins still participate in every sweep.
            for terminals in before.devices.values():
                for node in terminals[:3]:
                    if node != "0":
                        nodes.setdefault(node.lower(), node)
        yield key, tuple(nodes.values())


def testbench(extraction, cell, ports, driven, analysis):
    # Replace the cell's original pins with the common measurement interface,
    # which can expose internal drain, gate and source taps as additional pins.
    # Ground stays SPICE's node 0. Top-level aliases avoid collisions with
    # otherwise legal punctuation in production node and subcircuit names.
    pins = [f"probe_{index}" for index in range(len(ports))]
    deck = [
        "* extracted RC port test",
        # A teraohm-scale physical circuit still has a numerically useful DC
        # reference. This shunt only regularizes otherwise floating DC nodes.
        ".option rshunt=1e21 reltol=1e-9 abstol=1e-18",
        *extraction.directives,
        " ".join((".subckt", "rcreduce_dut", *ports, *cell.params)),
        *cell.directives,
        *cell.passives,
        ".ends rcreduce_dut",
        " ".join(("Xdut", *pins, "rcreduce_dut")),
    ]
    for index, pin in enumerate(pins):
        level = int(index == driven)
        deck.append(f"Vprobe_{index} {pin} 0 dc {level} ac {level}")
    deck.extend((".control", "set wr_singlescale", "set wr_vecnames", "set numdgt=16"))
    deck.extend(analysis)
    deck.extend(("quit", ".endc", ".end", ""))
    return "\n".join(deck)


def run_simulation(deck, source, workdir):
    deck_path = workdir / "testbench.spice"
    deck_path.write_text(deck, encoding="utf-8")
    try:
        result = subprocess.run(
            ["ngspice", "-b", str(deck_path)],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            cwd=source.resolve().parent,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError(f"{source}: ngspice timed out") from exc
    # ngspice's .control quit can return 0 even when an analysis command fails.
    errors = result.stderr.strip()
    if result.returncode or re.search(r"(?im)^\s*(?:fatal|error)", errors):
        raise ValidationError(
            f"{source}: ngspice failed\n{errors or result.stdout.strip()}"
        )


def read_rows(path, width, source):
    try:
        text = path.read_text(encoding="utf-8")
        rows = [
            tuple(map(float, row.split()))
            for row in text.splitlines()[1:]
            if row.strip()
        ]
    except (OSError, ValueError) as exc:
        raise ValidationError(
            f"{source}: invalid or missing ngspice data in {path.name}: {exc}"
        ) from exc
    if not rows or any(
        len(row) != width or not all(map(math.isfinite, row)) for row in rows
    ):
        raise ValidationError(f"{source}: unexpected ngspice data in {path.name}")
    return rows


def measure_response(
    extraction, cell, ports, start_hz, stop_hz, points_per_decade, workdir
):
    workdir.mkdir(parents=True, exist_ok=True)
    op_path = workdir / "op.dat"
    ac_path = workdir / "ac.dat"
    endpoint_path = workdir / "endpoint.dat"
    vectors = " ".join(f"i(vprobe_{index})" for index in range(len(ports)))
    if start_hz == stop_hz:
        sweep = f"ac lin 1 {start_hz:.17g} {stop_hz:.17g}"
        add_endpoint = False
    else:
        sweep = f"ac dec {points_per_decade} {start_hz:.17g} {stop_hz:.17g}"
        steps = points_per_decade * (math.log10(stop_hz) - math.log10(start_hz))
        add_endpoint = not math.isclose(steps, round(steps), abs_tol=1e-9, rel_tol=0)
    dc_columns = []
    ac_columns = []
    frequencies = ()
    for drive in range(len(ports)):
        op_path.unlink(missing_ok=True)
        ac_path.unlink(missing_ok=True)
        endpoint_path.unlink(missing_ok=True)
        commands = [
            "op",
            f"wrdata {op_path} {vectors}",
            sweep,
            f"wrdata {ac_path} {vectors}",
        ]
        if add_endpoint:
            commands.extend(
                (
                    f"ac lin 1 {stop_hz:.17g} {stop_hz:.17g}",
                    f"wrdata {endpoint_path} {vectors}",
                )
            )
        deck = testbench(extraction, cell, ports, drive, commands)
        try:
            run_simulation(deck, extraction.source, workdir)
            op_rows = read_rows(op_path, 1 + len(ports), extraction.source)
            ac_rows = read_rows(ac_path, 1 + 2 * len(ports), extraction.source)
            if len(op_rows) != 1:
                raise ValidationError(
                    f"{extraction.source}: expected one DC operating point"
                )
            if add_endpoint:
                endpoint = read_rows(
                    endpoint_path, 1 + 2 * len(ports), extraction.source
                )
                if len(endpoint) != 1:
                    raise ValidationError(
                        f"{extraction.source}: expected one upper-band result"
                    )
                ac_rows = [row for row in ac_rows if row[0] < stop_hz] + endpoint
        except ValidationError as exc:
            raise ValidationError(f"{cell.name}, drive {ports[drive]}: {exc}") from exc
        dc_columns.append(tuple(-value for value in op_rows[0][1:]))
        drive_frequencies = tuple(row[0] for row in ac_rows)
        if not (
            math.isclose(drive_frequencies[0], start_hz)
            and math.isclose(drive_frequencies[-1], stop_hz)
            and all(a < b for a, b in pairwise(drive_frequencies))
        ):
            raise ValidationError(
                f"{cell.name}: ngspice did not cover the requested frequency band"
            )
        if frequencies and drive_frequencies != frequencies:
            raise ValidationError(f"{cell.name}: inconsistent ngspice frequency grids")
        frequencies = drive_frequencies
        ac_columns.append(
            tuple(
                tuple(-complex(row[i], row[i + 1]) for i in range(1, len(row), 2))
                for row in ac_rows
            )
        )
    return Response(tuple(dc_columns), frequencies, tuple(ac_columns))


def reduce_extraction(binary, source, destination, flags, fet_models=()):
    if fet_models:
        if any(flag.split("=", 1)[0] == "--fet-models" for flag in flags):
            raise ValidationError(
                "use --fet-model to name additional wrappers for both tools"
            )
        flags = [*flags, "--fet-models", ",".join(fet_models)]
    try:
        result = subprocess.run(
            [str(binary), str(source), "-o", str(destination), *flags],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError(f"{source}: reducer timed out") from exc
    if result.returncode:
        raise ValidationError(f"{source}: reduction failed\n{result.stderr.strip()}")
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)
    reduced = parse_extraction(destination, fet_models)
    # Resolve relative model includes from the input file's directory.
    reduced.source = source
    return reduced


def add_common_arguments(parser, absolute_tolerance):
    parser.add_argument("cells", nargs="+", type=Path)
    parser.add_argument("--binary", type=Path, default=Path(DEFAULT_BINARY))
    parser.add_argument(
        "--tolerance", type=positive, default=1e-3, help="relative error budget"
    )
    parser.add_argument(
        "--absolute-tolerance",
        type=positive,
        default=absolute_tolerance,
        help="absolute error budget for near-zero values",
    )
    parser.add_argument(
        "--flag",
        action="append",
        default=[],
        dest="flags",
        help="reducer flag, repeatable",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        help="compare with an existing reduced deck for one input",
    )
    parser.add_argument(
        "--device-terminals",
        action="store_true",
        help="also excite the drain, gate and source nodes of stripped MOS devices",
    )
    parser.add_argument(
        "--fet-model",
        action="append",
        default=[],
        help="declare an additional four-terminal MOS wrapper to both tools, repeatable",
    )


def positive(value):
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive finite number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number")
    return parsed

#!/usr/bin/env python3
"""Check full extracted RC port admittance and select a measured tau."""

import argparse
import math
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from spice_validation import (
    ValidationError,
    add_common_arguments,
    boundaries,
    measure_response,
    parse_extraction,
    positive,
    reduce_extraction,
)


@dataclass
class Difference:
    ratio: float
    source: Path
    cell: str
    kind: str
    frequency: float
    driven: str
    observed: str
    before: complex
    after: complex


@dataclass
class Candidate:
    tau: float | None
    directory: Path
    elements: int = 0
    worst: Difference | None = None


def worst_response(before, after, source, cell, ports, relative, absolute):
    if before.frequencies != after.frequencies:
        raise ValidationError(f"{source}: frequency grids differ for {cell}")
    worst = None
    for drive, driven in enumerate(ports):
        for sense, observed in enumerate(ports):
            dc_original, dc_reduced = before.dc[drive][sense], after.dc[drive][sense]
            pairs = [("DC", 0.0, dc_original, dc_reduced)]
            for index, frequency in enumerate(before.frequencies):
                ac_original = before.ac[drive][index][sense]
                ac_reduced = after.ac[drive][index][sense]
                pairs.append(("AC", frequency, ac_original, ac_reduced))
                # A large DC path could otherwise mask the AC change on the
                # same matrix element, including the 2-port charge regression.
                pairs.append(
                    (
                        "AC minus DC",
                        frequency,
                        ac_original - dc_original,
                        ac_reduced - dc_reduced,
                    )
                )
            for kind, frequency, reference, candidate in pairs:
                ratio = abs(candidate - reference) / max(
                    absolute, relative * abs(reference)
                )
                if worst is None or ratio > worst.ratio:
                    worst = Difference(
                        ratio,
                        source,
                        cell,
                        kind,
                        frequency,
                        driven,
                        observed,
                        reference,
                        candidate,
                    )
    return worst


def compare_responses(args, original, reduced, cached, workdir):
    differences = []
    for key, ports in boundaries(original, reduced, args.device_terminals):
        settings = (
            ports,
            args.start_hz,
            args.stop_hz,
            args.points_per_decade,
            workdir / "simulation",
        )
        if key not in cached:
            cached[key] = measure_response(original, original.cells[key], *settings)
        candidate = measure_response(reduced, reduced.cells[key], *settings)
        differences.append(
            worst_response(
                cached[key],
                candidate,
                original.source,
                original.cells[key].name,
                ports,
                args.tolerance,
                args.absolute_tolerance,
            )
        )
    return max(differences, key=lambda difference: difference.ratio)


def print_difference(label, worst):
    print(
        f"{label} error/budget={worst.ratio:.4g} "
        f"({worst.source.name}:{worst.cell}, {worst.kind} at {worst.frequency:.6g} Hz, "
        f"{worst.observed} <- {worst.driven}, {worst.before:.6g} -> {worst.after:.6g} S)"
    )


def evaluate_candidates(args, workdir):
    binary = args.binary.resolve()
    candidates = [
        Candidate(tau, workdir / str(index))
        for index, tau in enumerate(args.tau_candidates or [None])
    ]
    for candidate in candidates:
        candidate.directory.mkdir()

    # Reuse this input's original matrix across all candidate reductions,
    # then release it before starting the next file in a library sweep.
    for number, source in enumerate(args.cells):
        original = parse_extraction(source, args.fet_model)
        cached = {}
        for candidate in candidates:
            if args.compare:
                reduced = parse_extraction(args.compare, args.fet_model)
            else:
                flags = [*args.flags]
                if candidate.tau is not None:
                    flags.extend(("--tau", f"{candidate.tau:.17g}"))
                reduced = reduce_extraction(
                    binary,
                    original.source,
                    candidate.directory / f"{number}.spice",
                    flags,
                    args.fet_model,
                )
            candidate.elements += reduced.passives
            difference = compare_responses(args, original, reduced, cached, workdir)
            if candidate.worst is None or difference.ratio > candidate.worst.ratio:
                candidate.worst = difference

    passing = []
    for candidate in candidates:
        qualifier = f"tau={candidate.tau:.6g} " if candidate.tau is not None else ""
        print_difference(f"{qualifier}elements={candidate.elements}", candidate.worst)
        if candidate.worst.ratio <= 1:
            passing.append(candidate)
    if not passing:
        print("FAIL: no candidate met the error budget")
        return 1
    selected = min(passing, key=lambda candidate: candidate.elements)
    if selected.tau is not None:
        print(f"selected tau={selected.tau:.6g} with {selected.elements} elements")
    if args.output_dir:
        install_outputs(args.output_dir, args.cells, selected.directory)
    print("PASS: all measured port entries meet the error budget")
    return 0


def install_outputs(directory, sources, candidate_dir):
    directory.mkdir(parents=True, exist_ok=True)
    directory = directory.resolve(strict=True)
    outputs = [directory / source.name for source in sources]
    if len(set(outputs)) != len(outputs):
        raise ValidationError(
            "selected outputs would collide because input basenames repeat"
        )
    inputs = {source.resolve(strict=True) for source in sources}
    source_ids = {
        (metadata.st_dev, metadata.st_ino)
        for source in inputs
        if (metadata := source.stat()).st_ino
    }

    def destination_mode(output):
        if output in inputs:
            raise ValidationError(f"{output}: selected output would overwrite an input")
        try:
            metadata = output.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(metadata.st_mode):
            raise ValidationError(f"{output}: destination is not a regular file")
        if (metadata.st_dev, metadata.st_ino) in source_ids:
            raise ValidationError(f"{output}: selected output would overwrite an input")
        return stat.S_IMODE(metadata.st_mode)

    # Reject all unsafe destinations before replacing any selected output.
    for output in outputs:
        destination_mode(output)

    for number, output in enumerate(outputs):
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
                temp_path = Path(temporary.name)
                with (candidate_dir / f"{number}.spice").open("rb") as selected:
                    shutil.copyfileobj(selected, temporary)
            mode = destination_mode(output)
            if mode is not None:
                temp_path.chmod(mode)
            os.replace(temp_path, output)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


def tau_list(value):
    try:
        candidates = sorted(set(map(float, value.split(","))))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated tau values") from exc
    if not candidates or any(not math.isfinite(tau) or tau < 0 for tau in candidates):
        raise argparse.ArgumentTypeError("tau values must be finite and nonnegative")
    return candidates


def positive_integer(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected an integer of at least 1")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_common_arguments(parser, absolute_tolerance=1e-12)
    parser.add_argument("--start-hz", type=positive, default=1e5)
    parser.add_argument("--stop-hz", type=positive, default=1e10)
    parser.add_argument("--points-per-decade", type=positive_integer, default=5)
    parser.add_argument(
        "--tau-candidates", type=tau_list, help="comma-separated thresholds in seconds"
    )
    parser.add_argument(
        "--output-dir", type=Path, help="write passing selected netlists here"
    )
    args = parser.parse_args()
    if args.start_hz > args.stop_hz:
        parser.error("--start-hz must not exceed --stop-hz")
    if args.compare and (
        len(args.cells) != 1 or args.flags or args.tau_candidates or args.output_dir
    ):
        parser.error(
            "--compare requires exactly one input and no reducer or output options"
        )
    if args.tau_candidates and any(
        flag.split("=", 1)[0] in {"--tau", "--algorithm", "-a"} for flag in args.flags
    ):
        parser.error(
            "--tau-candidates supplies its own --tau values and requires the default algorithm"
        )
    try:
        with tempfile.TemporaryDirectory(prefix="rcreduce-response-") as directory:
            return evaluate_candidates(args, Path(directory))
    except (OSError, ValidationError) as exc:
        print(f"validation error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

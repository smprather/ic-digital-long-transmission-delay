#!/usr/bin/env python3
"""Compare the settled small-signal switched charge of each driven pin.

For a linear RC circuit the DC-subtracted step charge is the switching voltage
times the low-frequency limit of Im(Y)/omega. Extracting it from AC avoids
integrating the much larger steady current on resistively connected pins.
"""

import argparse
import math
import sys
import tempfile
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


def settled_charge(response, index, voltage, tolerance, absolute_tolerance):
    measurements = [
        voltage * values[index].imag / (math.tau * frequency)
        for frequency, values in zip(
            response.frequencies, response.ac[index], strict=True
        )
    ]
    first, last = measurements[0], measurements[-1]
    if abs(first - last) > max(abs(first) * tolerance, absolute_tolerance):
        raise ValidationError(
            "charge varies over the two probe frequencies; lower --frequency-hz"
        )
    return first


def check_charge(args, workdir):
    worst = None
    checked = 0
    binary = args.binary.resolve()
    for source in args.cells:
        original = parse_extraction(source, args.fet_model)
        if args.compare:
            reduced = parse_extraction(args.compare, args.fet_model)
        else:
            reduced = reduce_extraction(
                binary,
                original.source,
                workdir / "reduced.spice",
                args.flags,
                args.fet_model,
            )
        for key, ports in boundaries(original, reduced, args.device_terminals):
            options = (
                args.frequency_hz / 10,
                args.frequency_hz,
                1,
                workdir / "simulation",
            )
            before = measure_response(original, original.cells[key], ports, *options)
            after = measure_response(reduced, reduced.cells[key], ports, *options)
            for index, pin in enumerate(ports):
                charge_options = (
                    index,
                    args.voltage,
                    args.tolerance,
                    args.absolute_tolerance,
                )
                try:
                    reference = settled_charge(before, *charge_options)
                    candidate = settled_charge(after, *charge_options)
                except ValidationError as exc:
                    raise ValidationError(f"{source}:{key}:{pin}: {exc}") from exc
                difference = abs(reference - candidate)
                scale = max(abs(reference), args.absolute_tolerance / args.tolerance)
                error = difference / scale
                if worst is None or error > worst[0]:
                    worst = (error, source.name, key, pin, reference, candidate)
                checked += 1
    return checked, worst


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_common_arguments(parser, absolute_tolerance=1e-21)
    parser.add_argument(
        "--voltage", type=positive, default=1.8, help="switching voltage in V"
    )
    parser.add_argument(
        "--frequency-hz",
        type=positive,
        default=1e3,
        help="upper low-frequency probe in Hz",
    )
    args = parser.parse_args()
    if args.compare and (len(args.cells) != 1 or args.flags):
        parser.error("--compare requires exactly one input and takes no reducer flags")
    if args.frequency_hz / 10 == 0:
        parser.error("--frequency-hz is too small")

    try:
        with tempfile.TemporaryDirectory(prefix="rcreduce-charge-") as directory:
            checked, worst = check_charge(args, Path(directory))
    except (OSError, ValidationError) as exc:
        print(f"validation error: {exc}", file=sys.stderr)
        return 1

    error, filename, name, pin, before, after = worst
    print(f"{checked} pin measurements across {len(args.cells)} input files")
    print(
        f"worst switched-charge error: {error:.2e} ({filename}:{name}:{pin}, {before:.6g} -> {after:.6g} C)"
    )
    if error > args.tolerance:
        print(f"FAIL: exceeds tolerance {args.tolerance:.0e}")
        return 1
    print(f"PASS: within tolerance {args.tolerance:.0e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Benchmark a port-preserving, PRIMA-style RC projection on a coupled mesh.

Reference: A. Odabasioglu, M. Celik, and L. Pileggi, IEEE TCAD 17(8), 1998.
This experiment uses dense matrices and a single expansion point at DC.
A congruence projects both nodal matrices, preserving passivity. Each
projected matrix is realized with positive components and ideal transformer
equivalents, so the benchmark runs the models through the same AC analyses.
"""

import argparse
import math
import statistics
import sys
import tempfile
import time
from pathlib import Path

from spice_validation import (
    DEFAULT_BINARY,
    Cell,
    Extraction,
    ValidationError,
    measure_response,
    parse_extraction,
    positive,
    reduce_extraction,
)


def coupled_mesh(rows, columns):
    ports = ("a", "b", "c", "d")
    terminals = {
        (0, 0, 0): "a",
        (0, rows - 1, columns - 1): "b",
        (1, 0, 0): "c",
        (1, rows - 1, columns - 1): "d",
    }
    nodes = [
        (layer, row, column)
        for layer in range(2)
        for row in range(rows)
        for column in range(columns)
    ]
    names = {
        node: terminals.get(node, f"n_{node[0]}_{node[1]}_{node[2]}") for node in nodes
    }
    resistors = []
    capacitors = []
    for layer, row, column in nodes:
        node = names[layer, row, column]
        if row + 1 < rows:
            resistors.append(
                (node, names[layer, row + 1, column], 115 + 6 * column + 9 * layer)
            )
        if column + 1 < columns:
            resistors.append(
                (node, names[layer, row, column + 1], 90 + 5 * row + 3 * layer)
            )
        capacitors.append(
            (node, "0", (0.32 + 0.02 * ((row + 2 * column + layer) % 9)) * 1e-12)
        )
        if layer == 0:
            capacitors.append(
                (
                    node,
                    names[1, row, column],
                    (0.21 + 0.01 * ((2 * row + column) % 7)) * 1e-12,
                )
            )
            if column + 1 < columns:
                capacitors.append((node, names[1, row, column + 1], 5e-14))
    return (
        ports,
        list(ports) + [names[node] for node in nodes if node not in terminals],
        resistors,
        capacitors,
    )


def stamp_matrix(indices, branches, conductance):
    size = len(indices)
    matrix = [[0.0] * size for _ in indices]
    for first, second, value in branches:
        weight = 1 / value if conductance else value
        for here, there in ((first, second), (second, first)):
            if here == "0":
                continue
            i = indices[here]
            matrix[i][i] += weight
            if there != "0":
                matrix[i][indices[there]] -= weight
    return matrix


def dot(left, right):
    return sum(a * b for a, b in zip(left, right, strict=True))


def multiply(matrix, columns):
    return [[dot(row, vector) for row in matrix] for vector in columns]


def cholesky(matrix):
    """Factor a symmetric positive semidefinite matrix in fixed node order."""
    scale = max(row[i] for i, row in enumerate(matrix))
    threshold = scale * 1e-13
    lower = [[0.0] * len(matrix) for _ in matrix]
    for i, row in enumerate(matrix):
        for j in range(i + 1):
            value = row[j] - dot(lower[i][:j], lower[j][:j])
            if i == j:
                if value < -threshold:
                    raise ValidationError(
                        "projected matrix has a negative Cholesky pivot"
                    )
                lower[i][i] = math.sqrt(value) if value > threshold else 0.0
            elif lower[j][j]:
                lower[i][j] = value / lower[j][j]
            elif abs(value) > threshold:
                raise ValidationError("projected zero pivot has a nonzero residual")
    return lower


def solve_spd(lower, right):
    intermediate = []
    for i, row in enumerate(lower):
        if row[i] == 0:
            raise ValidationError("mesh interior conductance is singular")
        intermediate.append((right[i] - dot(row[:i], intermediate)) / row[i])
    result = [0.0] * len(right)
    for i in range(len(right) - 1, -1, -1):
        result[i] = (
            intermediate[i]
            - sum(lower[j][i] * result[j] for j in range(i + 1, len(right)))
        ) / lower[i][i]
    return result


def project_at_dc(conductance, capacitance, port_count, order):
    interior_size = len(conductance) - port_count
    interior_g = [row[port_count:] for row in conductance[port_count:]]
    interior_c = [row[port_count:] for row in capacitance[port_count:]]
    lower = cholesky(interior_g)

    # Preserve each port voltage and extend its vector into the interior using
    # the DC harmonic solution. The remaining basis vectors have zero port
    # entries, so their generated state coordinates cannot constrain a port.
    extensions = [
        solve_spd(lower, [-row[pin] for row in conductance[port_count:]])
        for pin in range(port_count)
    ]
    seeds = [
        [value + capacitance[i + port_count][pin] for i, value in enumerate(column)]
        for pin, column in enumerate(multiply(interior_c, extensions))
    ]
    block = [solve_spd(lower, column) for column in seeds]
    basis = []
    while block and len(basis) < min(order, interior_size):
        accepted = []
        for seed in block:
            if len(basis) >= min(order, interior_size):
                break
            vector = seed
            original_norm = math.sqrt(dot(seed, seed))
            # Two passes reduce loss of orthogonality between block moments.
            for _ in range(2):
                for previous in basis:
                    factor = dot(vector, previous)
                    vector = [
                        value - factor * component
                        for value, component in zip(vector, previous, strict=True)
                    ]
            norm = math.sqrt(dot(vector, vector))
            if norm > 1e-10 * original_norm:
                unit = [value / norm for value in vector]
                basis.append(unit)
                accepted.append(unit)
        block = [solve_spd(lower, column) for column in multiply(interior_c, accepted)]

    columns = [
        [float(pin == other) for other in range(port_count)] + interior
        for pin, interior in enumerate(extensions)
    ]
    columns.extend([0.0] * port_count + interior for interior in basis)
    projected_columns = (
        multiply(matrix, columns) for matrix in (conductance, capacitance)
    )
    return tuple(
        [[dot(vector, product) for product in products] for vector in columns]
        for products in projected_columns
    )


def realize_matrix(matrix, nodes, prefix, conductance):
    lines = []
    for index, column in enumerate(zip(*cholesky(matrix), strict=True)):
        peak = max(map(abs, column))
        if not peak:
            continue
        weight = peak * peak
        ratios = [
            (node, value / peak)
            for node, value in zip(nodes, column, strict=True)
            if abs(value) > peak * 1e-14
        ]
        label = f"{prefix}_{index}"
        source = f"v_{label}"
        load = f"load_{label}"
        expression = " + ".join(f"({ratio:.17g})*v({node})" for node, ratio in ratios)
        lines.append(f"B_{label} sense_{label} 0 V={expression}")
        lines.append(f"{source} sense_{label} {load} 0")
        if conductance:
            lines.append(f"R_{label} {load} 0 {1 / weight:.17g}")
        else:
            lines.append(f"C_{label} {load} 0 {weight:.17g}")
        for output, (node, ratio) in enumerate(ratios):
            lines.append(f"F_{label}_{output} {node} 0 {source} {ratio:.17g}")
    return lines


def build_prototype(path, ports, nodes, resistors, capacitors, order):
    indices = {node: index for index, node in enumerate(nodes)}
    conductance = stamp_matrix(indices, resistors, conductance=True)
    capacitance = stamp_matrix(indices, capacitors, conductance=False)
    g, c = project_at_dc(conductance, capacitance, len(ports), order)
    states = len(g) - len(ports)
    reduced_nodes = (*ports, *(f"q_{index}" for index in range(states)))
    elements = realize_matrix(g, reduced_nodes, "g", conductance=True)
    elements.extend(realize_matrix(c, reduced_nodes, "c", conductance=False))
    cell = Cell("mesh", ports, (), passives=elements)
    return Extraction(path, [], {"mesh": cell}), states


def count_interior(cell):
    port_names = {pin.lower() for pin in cell.pins}
    nodes = {
        node.lower()
        for line in cell.passives
        for node in line.split()[1:3]
        if node != "0" and node.lower() not in port_names
    }
    return len(nodes)


def worst_error(reference, candidate):
    if reference.frequencies != candidate.frequencies:
        raise ValidationError("benchmark ran on different frequency grids")
    worst = 0.0
    for i, dc in enumerate(reference.dc):
        for j, before_g in enumerate(dc):
            after_g = candidate.dc[i][j]
            worst = max(worst, abs(after_g - before_g) / max(abs(before_g), 1e-12))
            for a, b in zip(reference.ac[i], candidate.ac[i], strict=True):
                before, after = a[j] - before_g, b[j] - after_g
                worst = max(worst, abs(after - before) / max(abs(before), 1e-12))
    return worst


def timed_measure(args, extraction, directory):
    sample = None
    times = []
    cell = extraction.cells["mesh"]
    for _ in range(args.repeats):
        start = time.perf_counter()
        sample = measure_response(
            extraction, cell, cell.pins, args.start_hz, args.stop_hz, 5, directory
        )
        times.append(time.perf_counter() - start)
    return sample, statistics.median(times)


def run_benchmark(args, directory):
    ports, nodes, resistors, capacitors = coupled_mesh(args.rows, args.columns)
    path = directory / "mesh.spice"
    lines = [".subckt mesh " + " ".join(ports)]
    for label, branches in (("R", resistors), ("C", capacitors)):
        lines.extend(
            f"{label}{i} {a} {b} {value:.17g}"
            for i, (a, b, value) in enumerate(branches)
        )
    lines.append(".ends mesh")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    original = parse_extraction(path)
    ticer = reduce_extraction(
        args.binary.resolve(),
        path,
        directory / "ticer.spice",
        ["--tau", str(args.tau), *args.flags],
    )
    prima, states = build_prototype(
        path, ports, nodes, resistors, capacitors, args.order
    )
    response, original_time = timed_measure(args, original, directory)
    ticer_response, ticer_time = timed_measure(args, ticer, directory)
    prima_response, prima_time = timed_measure(args, prima, directory)
    ticer_error = worst_error(response, ticer_response)
    prima_error = worst_error(response, prima_response)
    print(
        f"Coupled {args.rows}x{args.columns} two-layer RC mesh, four ports, {args.start_hz:.6g}–{args.stop_hz:.6g} Hz"
    )
    print(
        f"{'model':<16} {'states':>8} {'elements':>10} {'AC wall s':>11} {'max rel error':>15}"
    )
    for model, size, elements, elapsed, error in (
        ("Original", len(nodes) - len(ports), original.passives, original_time, 0.0),
        (
            "TICER",
            count_interior(ticer.cells["mesh"]),
            ticer.passives,
            ticer_time,
            ticer_error,
        ),
        ("PRIMA-style", states, prima.passives, prima_time, prima_error),
    ):
        print(f"{model:<16} {size:>8} {elements:>10} {elapsed:>11.4f} {error:>15.3e}")
    print(
        "Wall time includes ngspice startup. PRIMA element count includes transformer-equivalent sources."
    )
    if (
        args.relative_error_limit is not None
        and prima_error > args.relative_error_limit
    ):
        print(f"FAIL: projection error exceeds {args.relative_error_limit:.3g}")
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path(DEFAULT_BINARY))
    parser.add_argument("--rows", type=int, default=8)
    parser.add_argument("--columns", type=int, default=8)
    parser.add_argument(
        "--order", type=int, default=12, help="maximum interior projection states"
    )
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--tau", type=positive, default=5e-11)
    parser.add_argument("--start-hz", type=positive, default=1e5)
    parser.add_argument("--stop-hz", type=positive, default=5e8)
    parser.add_argument(
        "--relative-error-limit",
        type=positive,
        help="fail if projected error exceeds this threshold",
    )
    parser.add_argument(
        "--flag",
        action="append",
        dest="flags",
        default=[],
        help="extra TICER flag, repeatable",
    )
    args = parser.parse_args()
    if args.rows < 2 or args.columns < 2 or args.order < 1 or args.repeats < 1:
        parser.error(
            "mesh dimensions must be at least 2 and order and repeats must be positive"
        )
    if args.start_hz > args.stop_hz:
        parser.error("--start-hz must not exceed --stop-hz")
    try:
        with tempfile.TemporaryDirectory(prefix="rcreduce-macromodel-") as directory:
            return run_benchmark(args, Path(directory))
    except (OSError, ValidationError) as exc:
        print(f"benchmark error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

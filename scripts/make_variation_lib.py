"""Add synthetic early/late LVF tables to a copy of a Liberty library.

The IHP libraries carry no variation data. This inserts one
`ocv_sigma_cell_rise` / `ocv_sigma_cell_fall` lookup for each nominal
`cell_rise` / `cell_fall` group, with every sigma at a fixed percentage of the
nominal value at that grid point. The result is representative Liberty that
exercises both sigma types; it is development data, not silicon data.

Run from the repository root:

    python scripts/make_variation_lib.py
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

EARLY = 0.02
LATE = 0.03
_NOMINAL = re.compile(r"\b(cell_rise|cell_fall)\s*\(([^)]*)\)\s*\{")
_SIGMA = re.compile(r"ocv_sigma_cell_(rise|fall)")
_AXIS = {"index_1": re.compile(r"index_1\s*\(([^)]*)\)"),
         "index_2": re.compile(r"index_2\s*\(([^)]*)\)")}
_VALUES = re.compile(r"values\s*\(([^)]*)\)")
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _numbers(text: str) -> list[float]:
    return [float(token) for token in _NUMBER.findall(text)]


def _matching_brace(text: str, start: int) -> int:
    """The index of the `}` matching the `{` at `start`, skipping strings/comments."""
    depth = 0
    i = start
    quote = None
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated block comment")
            i = end + 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unterminated group")


def _table(body: str, what: str) -> tuple[str, str, str]:
    axes = {}
    for name, pattern in _AXIS.items():
        match = pattern.search(body)
        if match is None:
            raise ValueError(f"a nominal delay group has no {name}")
        axes[name] = match.group(1)
    values = _VALUES.search(body)
    if values is None:
        raise ValueError("a nominal delay group has no values")
    rise, load = _numbers(axes["index_1"]), _numbers(axes["index_2"])
    if len(rise) * len(load) != len(_numbers(values.group(1))):
        raise ValueError(f"{what}: values do not fill {len(rise)}x{len(load)}")
    return axes["index_1"], axes["index_2"], values.group(1)


def _mask_non_code(text: str) -> str:
    """Replace comments and string literals with spaces so regex scans keep offsets."""
    out = list(text)
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'":
            quote = ch
            out[i] = " "
            i += 1
            while i < n:
                c = text[i]
                out[i] = "\n" if c == "\n" else " "
                if c == "\\" and i + 1 < n:
                    i += 1
                    out[i] = "\n" if text[i] == "\n" else " "
                    i += 1
                    continue
                i += 1
                if c == quote:
                    break
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated block comment")
            for j in range(i, end + 2):
                out[j] = "\n" if text[j] == "\n" else " "
            i = end + 2
        elif text.startswith("//", i):
            end = text.find("\n", i)
            stop = n if end < 0 else end
            for j in range(i, stop):
                out[j] = " "
            i = stop
        else:
            i += 1
    return "".join(out)


def _rows(nominal: list[float], columns: int, factor: float) -> str:
    rows = []
    for start in range(0, len(nominal), columns):
        row = ", ".join(f"{abs(value) * factor:.9g}"
                        for value in nominal[start:start + columns])
        rows.append(f'            "{row}"')
    return ", \\\n".join(rows)


def _group(kind: str, sigma_type: str, template: str, index_1: str,
           index_2: str, values: str) -> str:
    return (
        f"        ocv_sigma_{kind} ({template}) {{\n"
        f"          sigma_type : {sigma_type};\n"
        f"          index_1 ({index_1});\n"
        f"          index_2 ({index_2});\n"
        f"          values ( \\\n{values} \\\n          );\n"
        f"        }}\n")


def add_variation(text: str, early: float = EARLY, late: float = LATE) -> str:
    """`text` with early/late sigma groups after every nominal delay group.

    Idempotent: a library that already carries sigma groups is returned as is.
    """
    masked = _mask_non_code(text)
    if _SIGMA.search(masked):
        return text
    insertions = []
    for match in _NOMINAL.finditer(masked):
        kind = match.group(1)
        open_brace = match.end() - 1
        header = text[match.start():open_brace]
        header_match = _NOMINAL.match(header + "{")
        template = header_match.group(2).strip() if header_match else ""
        close_brace = _matching_brace(text, open_brace)
        body = text[open_brace + 1:close_brace]
        index_1, index_2, raw = _table(body, kind)
        nominal = _numbers(raw)
        columns = len(_numbers(index_2))
        block = "".join(
            _group(kind, sigma_type, template, index_1, index_2,
                   _rows(nominal, columns, factor))
            for sigma_type, factor in (("early", early), ("late", late)))
        insertions.append((close_brace + 1, block))
    for position, block in reversed(insertions):
        text = text[:position] + "\n" + block + text[position:]
    return text


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    demo = root / "src/longhaul/demo/ihp-sg13cmos5l"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path,
                        default=demo / "liberty/sg13cmos5l_stdcell_slow_1p08V_125C.lib")
    parser.add_argument("--target", type=Path,
                        default=demo / "liberty-variation/"
                                          "sg13cmos5l_stdcell_slow_1p08V_125C.lib")
    parser.add_argument("--early", type=float, default=EARLY)
    parser.add_argument("--late", type=float, default=LATE)
    args = parser.parse_args(argv)
    args.target.parent.mkdir(parents=True, exist_ok=True)
    args.target.write_text(add_variation(args.source.read_text(), args.early, args.late))
    print(f"wrote {args.target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

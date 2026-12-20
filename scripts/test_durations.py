#!/usr/bin/env python3
"""Generate tests/durations.json from a pytest --junitxml report.

The output maps pytest nodeids to seconds (rounded to 2 decimals) for every
test that took at least 0.5 s. `tests/conftest.py` uses it to schedule long
tests first; it is only a packing hint, so a stale file never changes results.
"""

import argparse
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _collected_nodeids() -> set[str]:
    """Ask pytest for the current item nodeids (the names the hook sees)."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n0"],
        check=False, cwd=ROOT, capture_output=True, text=True)
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(f"pytest --collect-only failed with {result.returncode}")
    return {
        line.strip()
        for line in result.stdout.splitlines()
        if "::" in line and not line.lstrip().startswith(("=", "-"))
    }


def _candidates(classname: str, name: str) -> list[str]:
    """Nodeid candidates for one JUnit classname/name pair.

    Pytest's JUnit format joins module path (and class path) with dots in
    `classname`; the plain test-module case is the first candidate, and a
    class-based case tries the possible module/class splits.
    """
    parts = [part for part in classname.split(".") if part]
    if not parts:
        return [f"::{name}"]
    candidates: list[str] = []
    # Try module paths from longest to shortest (class names follow the module).
    for module_len in range(len(parts), 0, -1):
        module = "/".join(parts[:module_len]) + ".py"
        classes = parts[module_len:]
        suffix = "::".join([*classes, name])
        candidates.append(f"{module}::{suffix}")
    return candidates


def convert_junit(junit: Path) -> tuple[dict[str, float], list[str]]:
    """Return ({nodeid: rounded seconds}, unmapped candidate nodeids)."""
    root = ET.parse(junit).getroot()
    collected = _collected_nodeids()
    durations: dict[str, float] = {}
    unmapped: list[str] = []
    for case in root.iter("testcase"):
        try:
            seconds = float(case.attrib.get("time", "0") or 0.0)
        except ValueError:
            continue
        if seconds < 0.5:
            continue
        classname = case.attrib.get("classname", "")
        name = case.attrib.get("name", "")
        candidates = _candidates(classname, name)
        matched = next((nodeid for nodeid in candidates if nodeid in collected), None)
        if matched is None:
            unmapped.append(candidates[0])
            matched = candidates[0]
        durations[matched] = round(seconds, 2)
    return dict(sorted(durations.items())), unmapped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("junit", type=Path, help="pytest --junitxml file")
    parser.add_argument(
        "-o", "--out", type=Path, default=ROOT / "tests" / "durations.json",
        help="output JSON path (default: tests/durations.json)")
    args = parser.parse_args(argv)
    durations, unmapped = convert_junit(args.junit)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(durations, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {len(durations)} entries (>= 0.5 s) to {args.out}; "
          f"{len(unmapped)} did not map to a collected item")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

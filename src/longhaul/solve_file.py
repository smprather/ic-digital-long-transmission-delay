"""The Solve file: one route, its transition limit and its neighbor settings.

A Solve file states any subset of Sweep's `PARAMS` (every route scalar field,
`max_tran_ns` and `sigma`) under `[solve]`, typed and printed exactly as a
Sweep file types and prints them, plus the shared `[sides]` table. The GUI's
Save/Load and `longhaul solve --solve` / `longhaul gui --solve` read it.
"""

import dataclasses
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from longhaul.errors import PlanError
from longhaul.logging_setup import logger
from longhaul.model import RouteInputs
from longhaul.sides import (
    SideRoutes,
    dump_sides_table,
    legacy_sides_warning,
    parse_sides,
)
from longhaul.study_update import study_remedy, warn_obsolete_study_keys
from longhaul.sweep_spec import PARAMS, _coerce, _scalar, _table

SOLVE_PARAMS = PARAMS


def _coerce_solve(key: str, value: Any, where: str) -> Any:
    if key == "predriver":
        if not isinstance(value, str):
            raise PlanError(f"{where}: must be text")
        return value
    return _coerce(key, value, where)


@dataclass(frozen=True)
class SolveFile:
    """A typed subset of the Solve tab's settings, as entered."""

    values: dict[str, Any] = field(default_factory=dict)
    sides: SideRoutes = field(default_factory=SideRoutes)

    def route(self, base: RouteInputs, **overrides: Any) -> RouteInputs:
        """`base` with every route field the file names replaced.

        `max_tran_ns` and `sigma` are not route fields and stay in `values`.
        Apply CLI overrides before RouteInputs discards settings that are
        inactive on the final route, such as switching on a shielded bus.
        """
        route_fields = {f.name for f in dataclasses.fields(RouteInputs)}
        named = {k: v for k, v in self.values.items() if k in route_fields}
        return replace(base, **(named | overrides), sides=self.sides)


def parse_solve(doc: dict, path: Path | None = None) -> SolveFile:
    """A parsed TOML document as a SolveFile; errors name `solve.<key>`/`sides.<key>`."""
    doc = _table(doc, "<file>", ("solve", "sides"))
    if "solve" not in doc:
        raise PlanError("solve: the file needs a [solve] table")
    warn_obsolete_study_keys("solve", doc, path)
    raw_solve = doc["solve"]
    if isinstance(raw_solve, dict):
        if "cap_multiplier" in raw_solve:
            raise PlanError(
                "solve.cap_multiplier was removed in 0.10.0: coupling is never "
                "scaled; use below_scale and above_scale for the layers below and above")
        if "ground_plane" in raw_solve:
            raise PlanError("solve.ground_plane was renamed solve.below_layer")
        if "over_layer" in raw_solve:
            raise PlanError("solve.over_layer was renamed solve.above_layer")
        raw_solve = {
            k: v for k, v in raw_solve.items()
            if k not in ("end_load", "decap_neighbors")
        }
    raw = _table(raw_solve, "solve", SOLVE_PARAMS)
    values = {k: _coerce_solve(k, v, f"solve.{k}") for k, v in raw.items()}
    if "max_tran_ns" in values and values["max_tran_ns"] <= 0:
        raise PlanError("solve.max_tran_ns must be positive")
    parsed = parse_sides(doc.get("sides"))
    warning = legacy_sides_warning(
        parsed, remedy=study_remedy("solve", path, "rewrite it"))
    if warning is not None:
        logger("sides").warning("%s", warning)
    if parsed.shielded:
        if values.get("shielded") is False:
            raise PlanError(
                "solve.shielded = false conflicts with old [sides] left/right "
                "both mode = \"shield\" (shielded = true)")
        values["shielded"] = True
    return SolveFile(values, sides=parsed.sides)


def load_solve(path: Path) -> SolveFile:
    """Read a Solve file; an unreadable or non-TOML path names the path."""
    path = Path(path)
    try:
        doc = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise PlanError(f"{path}: not valid TOML: {exc}") from None
    except OSError as exc:
        raise PlanError(f"{path}: cannot be read: {exc}") from None
    except ValueError as exc:  # not UTF-8 text
        raise PlanError(f"{path}: cannot be decoded: {exc}") from None
    return parse_solve(doc, path)


def dump_solve(f: SolveFile) -> str:
    """The file text: `[solve]` (the keys it holds, in SOLVE_PARAMS order), then `[sides]`."""
    lines = ["[solve]"]
    lines += [f"{k} = {_scalar(f.values[k])}" for k in SOLVE_PARAMS if k in f.values]
    lines += ["", *dump_sides_table(f.sides).splitlines()]
    return "\n".join(lines) + "\n"

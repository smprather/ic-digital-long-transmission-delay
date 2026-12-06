"""The optimizer's problem: objective, constraints, locks, free knobs and grids."""

import itertools
import math
import tomllib
from dataclasses import dataclass, fields, replace
from pathlib import Path

from longhaul.config import Range
from longhaul.errors import PlanError
from longhaul.model import RouteInputs, default_route, validate_route

# The fields a search may *move*. The rest are anchored: they can be set in [lock]
# but not freed, because their effect on delay is monotone or they are geometry the
# route length already fixes:
#   length_um        the route is the question, not a knob
#   via_cuts         fewer cuts is always more resistance, so one more is always better
#   supply_pin_ohms  more pin resistance is always more delay
#   cap_multiplier   more capacitance is always more delay and more energy
#   end_load         the endpoint is part of the problem statement
#   ground_plane     process geometry, not a design choice: it is chosen once for the
#   over_layer       stack, and may be relative to a live layer (see resolve_rules)
FIXED_FIELDS = ("length_um", "via_cuts", "supply_pin_ohms", "cap_multiplier", "end_load",
                "ground_plane", "over_layer")
KNOBS = tuple(f.name for f in fields(RouteInputs) if f.name not in FIXED_FIELDS) \
    + ("max_tran_ns",)
# Every field a [lock] may name: the searched knobs plus the anchored geometry.
LOCKABLE = KNOBS + FIXED_FIELDS
NUMERIC = ("width_factor", "spacing_factor")
CATEGORICAL = ("vth", "family", "drive", "layer")
METRICS = ("delay", "energy", "area")
_CAP_KEYS = ("max_energy_j", "max_area_um2")
_SEARCH_KEYS = ("tol", "restarts", "seed_max")


@dataclass(frozen=True)
class KnobRange:
    min: float
    max: float
    step: float

    def values(self) -> tuple[float, ...]:
        if self.step <= 0 or self.max < self.min:
            return ()
        n = math.floor((self.max - self.min) / self.step + 1e-9)
        return tuple(round(self.min + i * self.step, 10) for i in range(n + 1))


@dataclass(frozen=True)
class Grid:
    """A knob's ordered candidate values. `rule` means plane/over rules that
    resolve against the layer."""

    values: tuple
    quantum: float = 0.0
    rule: bool = False


@dataclass(frozen=True)
class Provenance:
    config: str
    version: str
    settings: dict[str, str]
    candidates: int = 0


@dataclass(frozen=True)
class Problem:
    name: str
    locked: dict
    free: dict
    weights: dict[str, float]
    caps: dict[str, float]
    max_tran_ns: float  # the locked limit, or the grid's starting value when free
    jobs: int | None = None
    budget_sims: int = 400
    tol: float = 0.001
    restarts: int = 1
    seed_max: int = 64
    provenance: Provenance | None = None

    @property
    def free_knobs(self) -> tuple[str, ...]:
        return tuple(k for k in KNOBS if k in self.free)

    @property
    def limit_is_free(self) -> bool:
        return "max_tran_ns" in self.free

    def base_route(self, cfg, catalog, stack) -> RouteInputs:
        route = default_route(cfg, catalog, stack)
        route = replace(route, **{k: v for k, v in self.locked.items()
                                  if k != "max_tran_ns"})
        return resolve_rules(route, stack)

    @property
    def fixed(self) -> dict:
        """The anchored geometry, which a search never moves."""
        return {k: v for k, v in self.locked.items() if k in FIXED_FIELDS}

    def grid(self, tech, knob: str) -> Grid:
        """`knob`'s ordered candidate values. Raises PlanError when the knob is
        not free or its grid is empty."""
        if knob not in self.free:
            raise PlanError(f"{knob} is not free")
        spec = self.free[knob]
        grid = _grid(tech, knob, spec)
        if not grid.values:
            raise PlanError(f"free.{knob}: the grid is empty")
        return grid


PLANE_RULES = ("one_below", "two_below", "fox")


def resolve_rules(route: RouteInputs, stack) -> RouteInputs:
    """Resolve the plane/over rule values against the route's layer.

    The rules are relative so that a *fixed* plane or over layer keeps its meaning
    when the layer is the thing being varied: "one_below" is the adjacent lower
    metal for every candidate, whereas a concrete layer name would be below some
    candidates and above others. `N_below` / `N_above` generalise this to N steps,
    and clamp at the bottom of the stack ("FOX") or the top ("none").

      ground_plane  one_below (default), two_below, ... , fox, or a layer name
      over_layer    one_above, two_above, ... , top, none, or a layer name
    """
    names = stack.names()
    index = stack.index(route.layer)
    plane, over = route.ground_plane, route.over_layer
    below = _steps(plane, "below")
    if below is not None:
        plane = names[index - below] if index - below >= 0 else "FOX"
    elif plane == "fox":
        plane = "FOX"
    if over == "top":
        # The topmost routing layer, not the next one up: Metal1 sees TopMetal1.
        top = names[-1]
        over = "none" if route.layer == top else top
    else:
        above = _steps(over, "above")
        if above is not None:
            over = names[index + above] if index + above < len(names) else "none"
    return replace(route, ground_plane=plane, over_layer=over)


_STEP_WORDS = {1: "one", 2: "two", 3: "three", 4: "four"}


def _steps(rule: str, direction: str) -> int | None:
    """`two_below` -> 2, in `direction`; None when the rule is not a step rule."""
    for n, word in _STEP_WORDS.items():
        if rule == f"{word}_{direction}":
            return n
    return None


def rule_names() -> tuple[str, ...]:
    """Every relative rule the plane and the over layer accept, both directions."""
    return tuple(f"{word}_{d}" for d in ("below", "above") for word in _STEP_WORDS.values())


def _range_values(rng: Range) -> tuple[float, ...]:
    return KnobRange(rng.min, rng.max, rng.step).values()


def _values_quantum(values: tuple) -> float:
    nums = sorted(set(values))
    gaps = [b - a for a, b in itertools.pairwise(nums) if b > a]
    return min(gaps) if gaps else 0.0


def _limit_values(spec) -> tuple[float, ...]:
    """The limit grid's values. Its spec needs no Tech, so this works before a load."""
    if isinstance(spec, KnobRange):
        return spec.values()
    if spec == "all":
        raise PlanError('free.max_tran_ns: give a range or a list, not "all"')
    return tuple(spec)


def reference_limit(locked: dict, free: dict) -> float:
    """The single reference limit: a locked one, or the loosest in a free grid.

    The loosest limit is the reference because it is the one most likely to be
    feasible, and it costs the fewest stage-count probes. Every entry point that
    builds a Problem uses this rule, so a file and the GUI agree on what the
    reference row of a search is."""
    if "max_tran_ns" in locked:
        return locked["max_tran_ns"]
    return max(_limit_values(free["max_tran_ns"]))


def _grid(tech, knob: str, spec) -> Grid:
    cfg, catalog, stack = tech.cfg, tech.catalog, tech.stack
    if knob in CATEGORICAL:
        if knob == "layer":
            return Grid(tuple(stack.names())) if spec == "all" else Grid(tuple(spec))
        if knob == "ground_plane":
            return Grid(("FOX", "one_below"), rule=True) if spec == "all" \
                else Grid(tuple(spec), rule=True)
        if knob == "over_layer":
            return Grid(("none", "top", "one_above"), rule=True) if spec == "all" \
                else Grid(tuple(spec), rule=True)
        if knob == "vth":
            return Grid(tuple(catalog.vths())) if spec == "all" else Grid(tuple(spec))
        if knob == "family":
            return Grid(tuple(sorted({f for v in catalog.vths()
                                      for f in catalog.families(v)}))) if spec == "all" \
                else Grid(tuple(spec))
        if knob == "drive":
            if spec == "all":
                return Grid(tuple(sorted({d for v in catalog.vths()
                                          for f in catalog.families(v)
                                          for d in catalog.drives(v, f)})))
            return Grid(tuple(spec))
        if knob == "via_cuts":
            return Grid(tuple(cfg.via_cut_choices)) if spec == "all" else Grid(tuple(spec))
        if knob == "end_load":
            return Grid((False, True)) if spec == "all" else Grid(tuple(spec))
        raise PlanError(f"{knob} is not a knob")
    # numeric
    if spec == "all":
        if knob == "length_um":
            raise PlanError("free.length_um: give a range or a list, not \"all\"")
        if knob == "max_tran_ns":
            # The transition limit has no config range: it is derived from the cell.
            raise PlanError("free.max_tran_ns: give a range or a list, not \"all\"")
        rng = getattr(cfg, knob)
        return Grid(_range_values(rng), rng.step)
    if isinstance(spec, KnobRange):
        if knob == "max_tran_ns" and spec.min <= 0:
            raise PlanError("free.max_tran_ns: the range must start above 0")
        return Grid(spec.values(), spec.step)
    values = tuple(spec)
    if knob == "max_tran_ns" and any(v <= 0 for v in values):
        raise PlanError("free.max_tran_ns: every value must be above 0")
    return Grid(values, _values_quantum(values))


# -- typed values from text ------------------------------------------------------

_BOOL_WORDS = {"true": True, "false": False, "1": True, "0": False, "yes": True, "no": False}
_FIELD_KINDS = {f.name: f.type for f in fields(RouteInputs)}


def parse_number(text: str, where: str, number=float) -> float:
    """One finite number from `text`, named by `where` in any complaint.

    `number` is the caller's reader, so the GUI can pass a locale-aware one while
    the command line keeps the built-in `float`."""
    try:
        value = float(number(text.strip()))
    except (TypeError, ValueError):
        raise PlanError(f"{where}: {text!r} is not a number") from None
    if not math.isfinite(value):
        raise PlanError(f"{where}: {text!r} is not a finite number")
    return value


def parse_value(name: str, text: str, *, where: str | None = None, number=float):
    """One typed value for a knob or an anchored field, from the text a user typed."""
    where = where or name
    text = text.strip()
    if not text:
        raise PlanError(f"{where}: a value is required")
    if name == "max_tran_ns":
        value = parse_number(text, where, number)
        if value <= 0:
            raise PlanError(f"{where}: must be above 0, got {value}")
        return value
    kind = _FIELD_KINDS.get(name)
    if kind is None:
        raise PlanError(f"{where}: unknown field")
    if kind in (bool, "bool"):
        try:
            return _BOOL_WORDS[text.lower()]
        except KeyError:
            raise PlanError(f"{where}: {text!r} is not true or false") from None
    if kind in (int, "int"):
        try:
            return int(text)
        except ValueError:
            raise PlanError(f"{where}: {text!r} is not an integer") from None
    if kind in (float, "float"):
        return parse_number(text, where, number)
    return text


def parse_free_spec(name: str, text: str, *, where: str | None = None, number=float):
    """A knob's free grid from text: "all", a comma list, or `min:max:step`.

    A range is written with colons, so a list of exactly three values stays a
    list instead of being read back as a range."""
    where = where or name
    text = text.strip()
    if text.lower() == "all":
        return "all"
    if name in CATEGORICAL:
        pieces = [p.strip() for p in text.split(",")]
        if not all(pieces):
            raise PlanError(f"{where}: empty entry in {text!r}")
        return tuple(parse_value(name, p, where=where, number=number) for p in pieces)
    if ":" in text:
        pieces = [p.strip() for p in text.split(":")]
        if len(pieces) != 3:
            raise PlanError(f"{where}: a range is min:max:step, got {text!r}")
        low, high, step = (parse_number(p, where, number) for p in pieces)
        if not (low < high) or step <= 0:
            raise PlanError(f"{where}: need min < max and step > 0")
        return KnobRange(low, high, step)
    parts = text.replace(",", " ").split()
    if not parts:
        raise PlanError(f"{where}: give a range, a list, or all")
    return tuple(parse_number(p, where, number) for p in parts)


def format_value(value) -> str:
    """The text for a typed value, keeping every digit a float carries."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def format_spec(spec) -> str:
    """The text for a free grid, in the shape `parse_free_spec` reads back."""
    if spec == "all":
        return "all"
    if isinstance(spec, KnobRange):
        return ":".join(format_value(v) for v in (spec.min, spec.max, spec.step))
    return ", ".join(format_value(v) for v in spec)


# -- reading and writing ----------------------------------------------------------

def _table(doc: dict, name: str) -> dict:
    value = doc.get(name, {})
    if not isinstance(value, dict):
        raise PlanError(f"{name} must be a table")
    return value


def _only(table: dict, allowed: tuple[str, ...], prefix: str) -> None:
    for key in table:
        if key not in allowed:
            raise PlanError(f"unknown key {prefix}.{key}")


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{where} must be a number")
    if not math.isfinite(value):
        raise PlanError(f"{where} must be finite")
    return float(value)


def _typed(name: str, value, where: str):
    if name == "max_tran_ns":
        v = _number(value, where)
        if v <= 0:
            raise PlanError(f"{where} must be above 0")
        return v
    kind = {f.name: f.type for f in fields(RouteInputs)}[name]
    if kind in (bool, "bool"):
        if not isinstance(value, bool):
            raise PlanError(f"{where} must be true or false")
        return value
    if kind in (int, "int"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise PlanError(f"{where} must be an integer")
        return value
    if kind in (float, "float"):
        return _number(value, where)
    if not isinstance(value, str):
        raise PlanError(f"{where} must be a string")
    return value


def _free_spec(name: str, value, where: str):
    if value == "all":
        if name == "length_um":
            raise PlanError(f"{where}: give a range or a list, not \"all\"")
        return "all"
    if isinstance(value, list):
        if not value:
            raise PlanError(f"{where} must not be empty")
        return tuple(_typed(name, v, where) for v in value)
    if isinstance(value, dict):
        _only(value, ("min", "max", "step"), where)
        for key in ("min", "max", "step"):
            if key not in value:
                raise PlanError(f"{where}.{key} is required")
        rng = KnobRange(_number(value["min"], f"{where}.min"),
                        _number(value["max"], f"{where}.max"),
                        _number(value["step"], f"{where}.step"))
        if not (rng.min < rng.max) or rng.step <= 0:
            raise PlanError(f"{where}: need min < max and step > 0")
        return rng
    raise PlanError(f"{where} must be \"all\", a list, or a {{min, max, step}} table")


def load_problem(path: Path) -> Problem:
    """Parse and validate the file's shape. `check_problem` validates it against a Tech."""
    try:
        doc = tomllib.loads(Path(path).read_text())
    except OSError as e:
        raise PlanError(f"{path}: {e}") from None
    except tomllib.TOMLDecodeError as e:
        raise PlanError(f"{path}: {e}") from None
    for key in doc:
        if key not in ("optimize", "objective", "constraints", "lock", "free", "search",
                       "provenance"):
            raise PlanError(f"unknown table {key!r}")

    opt = _table(doc, "optimize")
    _only(opt, ("name", "budget_sims", "jobs"), "optimize")
    name = opt.get("name", "optimize")
    if not isinstance(name, str) or not name:
        raise PlanError("optimize.name must be a non-empty string")
    budget = opt.get("budget_sims", 400)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
        raise PlanError("optimize.budget_sims must be an integer of at least 1")
    jobs = opt.get("jobs")
    if jobs is not None and (isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 1):
        raise PlanError("optimize.jobs must be an integer of at least 1")

    obj = _table(doc, "objective")
    _only(obj, METRICS, "objective")
    weights = {m: _number(obj.get(m, 0.0), f"objective.{m}") for m in METRICS}
    if any(w < 0 for w in weights.values()) or sum(weights.values()) <= 0:
        raise PlanError("objective: weights must be at least 0 and not all 0")

    con = _table(doc, "constraints")
    _only(con, _CAP_KEYS, "constraints")
    caps = {k: _number(con.get(k, 0.0), f"constraints.{k}") for k in _CAP_KEYS}
    if any(v < 0 for v in caps.values()):
        raise PlanError("constraints: caps must be at least 0 (0 means no cap)")

    lock = _table(doc, "lock")
    _only(lock, LOCKABLE, "lock")
    locked = {k: _typed(k, v, f"lock.{k}") for k, v in lock.items()}

    free = _table(doc, "free")
    _only(free, KNOBS, "free")
    both = sorted(set(lock) & set(free))
    if both:
        raise PlanError(f"{both[0]} is in both lock and free")
    free_specs = {k: _free_spec(k, v, f"free.{k}") for k, v in free.items()}
    # The transition limit is always a knob: either locked or searched, never absent.
    if "max_tran_ns" not in locked and "max_tran_ns" not in free_specs:
        raise PlanError("max_tran_ns must be in lock or in free")

    search = _table(doc, "search")
    _only(search, _SEARCH_KEYS, "search")
    tol = _number(search.get("tol", 0.001), "search.tol")
    if not 0 < tol < 1:
        raise PlanError("search.tol must lie between 0 and 1")
    restarts = search.get("restarts", 1)
    if isinstance(restarts, bool) or not isinstance(restarts, int) or restarts < 1:
        raise PlanError("search.restarts must be an integer of at least 1")
    seed_max = search.get("seed_max", 64)
    if isinstance(seed_max, bool) or not isinstance(seed_max, int) or seed_max < 1:
        raise PlanError("search.seed_max must be an integer of at least 1")

    prov = doc.get("provenance")
    provenance = None
    if isinstance(prov, dict):
        settings = prov.get("settings", {})
        if not isinstance(settings, dict):
            raise PlanError("provenance.settings must be a table")
        provenance = Provenance(
            config=str(prov.get("config", "")), version=str(prov.get("version", "")),
            settings={str(k): str(v) for k, v in settings.items()},
            candidates=int(prov.get("candidates", 0)))

    # A locked limit is the single limit; a free one starts at the loosest in its
    # grid, and every candidate carries its own.
    return Problem(name=name, locked=locked, free=free_specs, weights=weights, caps=caps,
                   max_tran_ns=reference_limit(locked, free_specs), jobs=jobs,
                   budget_sims=budget, tol=tol, restarts=restarts, seed_max=seed_max,
                   provenance=provenance)


def check_problem(problem: Problem, tech) -> None:
    """Validate the locks against the config grid and the base route against the stack."""
    for name in ("width_factor", "spacing_factor", "cap_multiplier", "supply_pin_ohms"):
        if name not in problem.locked:
            continue
        value = problem.locked[name]
        rng = getattr(tech.cfg, name)
        if not (rng.min <= value <= rng.max):
            raise PlanError(f"lock.{name}: {value} lies outside [{rng.min}, {rng.max}]")
        index = round((value - rng.min) / rng.step)
        if abs(rng.min + index * rng.step - value) > 1e-9 * max(1.0, abs(value)):
            raise PlanError(f"lock.{name}: {value} is not on the step-{rng.step} grid")
    if "length_um" in problem.locked:
        step = tech.cfg.length_step_um
        value = problem.locked["length_um"]
        if abs(round(value / step) * step - value) > 1e-9 * max(1.0, abs(value)):
            raise PlanError(f"lock.length_um: {value} is not on the step-{step} grid")
    if "via_cuts" in problem.locked and problem.locked["via_cuts"] not in tech.cfg.via_cut_choices:
        raise PlanError(f"lock.via_cuts: {problem.locked['via_cuts']} is not one of "
                        f"{list(tech.cfg.via_cut_choices)}")
    validate_route(tech.cfg, tech.catalog, tech.stack,
                   problem.base_route(tech.cfg, tech.catalog, tech.stack))
    for knob in problem.free:
        problem.grid(tech, knob)


# -- writing ---------------------------------------------------------------------

def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {value!r}")


def _free_value(spec) -> str:
    if spec == "all":
        return '"all"'
    if isinstance(spec, KnobRange):
        return (f"{{ min = {_toml_value(spec.min)}, max = {_toml_value(spec.max)}, "
                f"step = {_toml_value(spec.step)} }}")
    return _toml_value(spec)


def dump_problem(problem: Problem) -> str:
    lines = ["[optimize]", f"name = {_toml_value(problem.name)}",
             f"budget_sims = {problem.budget_sims}"]
    if problem.jobs is not None:
        lines.append(f"jobs = {problem.jobs}")
    lines += ["", "[objective]"]
    lines += [f"{m} = {_toml_value(problem.weights.get(m, 0.0))}" for m in METRICS]
    lines += ["", "[constraints]"]
    lines += [f"{k} = {_toml_value(problem.caps.get(k, 0.0))}" for k in _CAP_KEYS]
    lines += ["", "[lock]"]
    lines += [f"{k} = {_toml_value(v)}" for k, v in problem.locked.items()]
    lines += ["", "[free]"]
    if problem.free:
        lines += [f"{k} = {_free_value(v)}" for k, v in problem.free.items()]
    lines += ["", "[search]",
              f"tol = {_toml_value(problem.tol)}",
              f"restarts = {problem.restarts}",
              f"seed_max = {problem.seed_max}"]
    if problem.provenance is not None:
        prov = problem.provenance
        lines += ["", "[provenance]",
                  f"config = {_toml_value(prov.config)}",
                  f"version = {_toml_value(prov.version)}",
                  f"candidates = {prov.candidates}",
                  "", "[provenance.settings]"]
        lines += [f"{k} = {_toml_value(v)}" for k, v in sorted(prov.settings.items())]
    return "\n".join(lines) + "\n"

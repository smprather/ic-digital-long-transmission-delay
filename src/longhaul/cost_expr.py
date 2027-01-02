"""Safe AST compiler and evaluator for custom optimization cost equations.

Variable names are strictly the 8 GP-modeled metrics (in display units) and
their ``*_ref`` counterparts (the locked base reference design in those same
display units).  The same compiled expression runs on scalar floats (for
evaluated ``CandidateRow`` scoring) and on vectorized NumPy arrays (for
``MetricSurrogates.score_samples``).
"""

from __future__ import annotations

import ast
import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from longhaul.errors import PlanError
from longhaul.optimize_spec import METRICS

# Display units matching ``optimize.METRIC_UNITS`` (kept here to avoid cycles).
DISPLAY_UNITS: dict[str, tuple[str, float]] = {
    "delay": ("ps", 1e12),
    "window": ("ps", 1e12),
    "energy": ("pJ", 1e12),
    "area": ("um2", 1.0),
    "um_per_bit": ("um/bit", 1.0),
    "worst_tran": ("ps", 1e12),
    "ir_drop": ("%", 1.0),
    "tracks_per_bit": ("tracks/bit", 1.0),
}

METRIC_VARS: frozenset[str] = frozenset(METRICS)
REF_VARS: frozenset[str] = frozenset(f"{metric}_ref" for metric in METRICS)
ALL_VARS: frozenset[str] = METRIC_VARS | REF_VARS

SAFE_FUNCTIONS: tuple[str, ...] = (
    "min",
    "max",
    "abs",
    "log",
    "log10",
    "exp",
    "sqrt",
    "clamp",
)
_ARITY: dict[str, tuple[int, int | None]] = {
    "min": (2, None),
    "max": (2, None),
    "abs": (1, 1),
    "log": (1, 1),
    "log10": (1, 1),
    "exp": (1, 1),
    "sqrt": (1, 1),
    "clamp": (3, 3),
}

_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)
_ALLOWED_UNARYOPS = (ast.UAdd, ast.USub)
_MAX_EXPRESSION_LEN = 2000


def _check_node(
    node: ast.AST,
    metrics_seen: set[str],
    refs_seen: set[str],
) -> None:
    if isinstance(node, ast.Expression):
        _check_node(node.body, metrics_seen, refs_seen)
        return
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _ALLOWED_BINOPS):
            raise PlanError(
                f"objective.expression: unsupported operator {type(node.op).__name__}; "
                "allowed: +, -, *, /, **")
        _check_node(node.left, metrics_seen, refs_seen)
        _check_node(node.right, metrics_seen, refs_seen)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, _ALLOWED_UNARYOPS):
            raise PlanError(
                f"objective.expression: unsupported unary operator "
                f"{type(node.op).__name__}; allowed: +, -")
        _check_node(node.operand, metrics_seen, refs_seen)
        return
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise PlanError(
                f"objective.expression: unsupported literal {node.value!r}; "
                "only numbers are allowed")
        if not math.isfinite(float(node.value)):
            raise PlanError(
                f"objective.expression: literal {node.value!r} must be finite")
        return
    if isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Load):
            raise PlanError("objective.expression: assignments are not allowed")
        name = node.id
        if name in METRIC_VARS:
            metrics_seen.add(name)
            return
        if name in REF_VARS:
            refs_seen.add(name[:-4])
            return
        known = ", ".join(METRICS)
        raise PlanError(
            f"objective.expression: unknown variable {name!r}; "
            f"use one of: {known} (or <metric>_ref)")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise PlanError(
                "objective.expression: only direct function calls are allowed")
        fname = node.func.id
        if fname not in _ARITY:
            allowed = ", ".join(SAFE_FUNCTIONS)
            raise PlanError(
                f"objective.expression: unknown function {fname!r}; "
                f"allowed: {allowed}")
        if node.keywords:
            raise PlanError(
                f"objective.expression: keyword arguments are not allowed in {fname}()")
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                raise PlanError(
                    f"objective.expression: starred arguments are not allowed in {fname}()")
            _check_node(arg, metrics_seen, refs_seen)
        lo, hi = _ARITY[fname]
        count = len(node.args)
        if count < lo or (hi is not None and count > hi):
            if hi is None:
                expected = f"at least {lo}"
            elif lo == hi:
                expected = f"{lo}"
            else:
                expected = f"{lo} to {hi}"
            raise PlanError(
                f"objective.expression: {fname}() expects {expected} argument(s), "
                f"got {count}")
        return
    raise PlanError(
        f"objective.expression: unsupported syntax ({type(node).__name__}); "
        "only arithmetic, numeric literals, metric variables, and safe math functions are allowed")


def _eval_scalar_node(node: ast.AST, env: dict[str, float]) -> float:
    if isinstance(node, ast.Expression):
        return _eval_scalar_node(node.body, env)
    if isinstance(node, ast.Constant):
        return float(node.value)  # type: ignore[arg-type]
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        val = _eval_scalar_node(node.operand, env)
        return val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, ast.BinOp):
        left = _eval_scalar_node(node.left, env)
        right = _eval_scalar_node(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0.0:
                raise ZeroDivisionError("division by zero")
            return left / right
        # ast.Pow
        if left < 0.0 and not right.is_integer():
            raise ValueError("negative base with fractional exponent")
        if left == 0.0 and right < 0.0:
            raise ZeroDivisionError("zero raised to negative power")
        if abs(right) > 1000.0 and abs(left) not in (0.0, 1.0):
            raise OverflowError("exponent too large")
        out = left ** right
        if isinstance(out, complex):
            raise TypeError("complex result")
        return float(out)
    if isinstance(node, ast.Call):
        fname = node.func.id  # type: ignore[attr-defined]
        args = [_eval_scalar_node(arg, env) for arg in node.args]
        if fname == "min":
            return min(args)
        if fname == "max":
            return max(args)
        if fname == "abs":
            return abs(args[0])
        if fname == "log":
            if args[0] <= 0.0:
                raise ValueError("log domain error")
            return math.log(args[0])
        if fname == "log10":
            if args[0] <= 0.0:
                raise ValueError("log10 domain error")
            return math.log10(args[0])
        if fname == "exp":
            return math.exp(args[0])
        if fname == "sqrt":
            if args[0] < 0.0:
                raise ValueError("sqrt domain error")
            return math.sqrt(args[0])
        # clamp(x, lo, hi)
        x, lo, hi = args
        if lo > hi:
            raise ValueError("clamp requires lo <= hi")
        return min(max(x, lo), hi)
    raise RuntimeError(f"unexpected AST node {type(node).__name__}")


def _eval_array_node(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_array_node(node.body, env)
    if isinstance(node, ast.Constant):
        return float(node.value)  # type: ignore[arg-type]
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        val = _eval_array_node(node.operand, env)
        return val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, ast.BinOp):
        left = _eval_array_node(node.left, env)
        right = _eval_array_node(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return np.divide(left, right)
        # ast.Pow
        return np.power(np.asarray(left, dtype=float), np.asarray(right, dtype=float))
    if isinstance(node, ast.Call):
        fname = node.func.id  # type: ignore[attr-defined]
        args = [_eval_array_node(arg, env) for arg in node.args]
        if fname == "min":
            out = np.asarray(args[0], dtype=float)
            for item in args[1:]:
                out = np.minimum(out, item)
            return out
        if fname == "max":
            out = np.asarray(args[0], dtype=float)
            for item in args[1:]:
                out = np.maximum(out, item)
            return out
        if fname == "abs":
            return np.abs(args[0])
        if fname == "log":
            return np.log(args[0])
        if fname == "log10":
            return np.log10(args[0])
        if fname == "exp":
            return np.exp(args[0])
        if fname == "sqrt":
            return np.sqrt(args[0])
        # clamp(x, lo, hi)
        x, lo, hi = args
        return np.where(lo > hi, np.nan, np.clip(x, lo, hi))
    raise RuntimeError(f"unexpected AST node {type(node).__name__}")


@dataclass(frozen=True)
class CompiledExpression:
    """A validated cost equation and its extracted metric dependencies."""

    source: str
    tree: ast.Expression
    metrics: tuple[str, ...]
    ref_metrics: tuple[str, ...]

    def eval_scalar(self, env: dict[str, float]) -> float | None:
        """Evaluate on scalar display-unit values; return None on missing/invalid."""
        for metric in self.metrics:
            value = env.get(metric)
            if value is None or not math.isfinite(value):
                return None
        for metric in self.ref_metrics:
            value = env.get(f"{metric}_ref")
            if value is None or not math.isfinite(value) or value <= 0.0:
                return None
        try:
            result = _eval_scalar_node(self.tree, env)
        except (ZeroDivisionError, ValueError, TypeError, OverflowError, FloatingPointError):
            return None
        return float(result) if math.isfinite(result) else None

    def eval_array(
        self,
        env: dict[str, Any],
        shape: tuple[int, ...],
    ) -> np.ndarray:
        """Evaluate on vectorized display-unit arrays; non-finite draws become +inf."""
        for metric in self.metrics:
            if metric not in env:
                return np.full(shape, np.inf, dtype=float)
        for metric in self.ref_metrics:
            key = f"{metric}_ref"
            value = env.get(key)
            if value is None or not math.isfinite(float(value)) or float(value) <= 0.0:
                return np.full(shape, np.inf, dtype=float)
        with np.errstate(all="ignore"):
            raw = _eval_array_node(self.tree, env)
        arr = np.broadcast_to(np.asarray(raw, dtype=float), shape).copy()
        arr[~np.isfinite(arr)] = np.inf
        return arr


_COMPILE_CACHE: dict[str, CompiledExpression] = {}


def compile_expression(source: str) -> CompiledExpression:
    """Parse and validate a custom cost equation string."""
    if not isinstance(source, str):
        raise PlanError("objective.expression must be a string")
    text = source.strip()
    if not text:
        raise PlanError("objective.expression cannot be empty")
    if len(text) > _MAX_EXPRESSION_LEN:
        raise PlanError(
            f"objective.expression is too long (max {_MAX_EXPRESSION_LEN} characters)")
    cached = _COMPILE_CACHE.get(text)
    if cached is not None:
        return cached
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        detail = exc.msg or "syntax error"
        if exc.offset:
            raise PlanError(f"objective.expression: {detail} (at column {exc.offset})") from None
        raise PlanError(f"objective.expression: {detail}") from None
    metrics_seen: set[str] = set()
    refs_seen: set[str] = set()
    _check_node(tree, metrics_seen, refs_seen)
    if not metrics_seen:
        raise PlanError(
            "objective.expression must reference at least one candidate metric "
            f"({', '.join(METRICS)})")
    compiled = CompiledExpression(
        source=text,
        tree=tree,
        metrics=tuple(metric for metric in METRICS if metric in metrics_seen),
        ref_metrics=tuple(metric for metric in METRICS if metric in refs_seen),
    )
    if len(_COMPILE_CACHE) < 128:
        _COMPILE_CACHE[text] = compiled
    return compiled


def expression_from_weights(weights: dict[str, float]) -> str:
    """Build the equivalent ``*_ref`` weighted-sum equation for active weights."""
    terms = []
    for metric in METRICS:
        weight = float(weights.get(metric, 0.0))
        if weight <= 0.0:
            continue
        ratio = f"{metric} / {metric}_ref"
        if math.isclose(weight, 1.0, rel_tol=0.0, abs_tol=1e-12):
            terms.append(ratio)
        else:
            terms.append(f"{weight:g} * ({ratio})")
    return " + ".join(terms) if terms else "delay / delay_ref"

"""Batch trust-region search with a mixed-feature GP surrogate.

The batch search keeps every wave full: it grows the batch from the simulation
slot budget and the observed cost of a solve, and uses the remaining slots for
edge probes and a Thompson-sampled surrogate fill.  It never declares
convergence: a trust region that shrinks to the grid resolution is restarted
from fresh samples until the domain is exhausted, cancelled, or `max_minutes`
elapses.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from longhaul import optimize
from longhaul.execution import simulation_slots
from longhaul.logging_setup import logger
from longhaul.optimize_spec import METRICS, Grid, Problem, dump_problem

ORDINAL = ("drive", "layer")
NUMERIC_BATCH = ("width_factor", "spacing_factor", "max_tran_ns")
CATEGORICAL_BATCH = ("vth", "family", "shielded")

INITIAL_SIDE = 0.5
MAX_SIDE = 1.0
IMPROVEMENT_REL = 1e-9
SUCCESSES_TO_EXPAND = 3
THOMPSON_CANDIDATES = 2000
GP_MAX_ROWS = 500
GP_NUGGET = 1e-6
FEASIBILITY_THRESHOLD = 0.5
EDGE_STEPS = (-8, -4, -2, 2, 4, 8)


def knob_kind(knob: str) -> str:
    """The encoding kind of one free knob."""
    if knob in ORDINAL:
        return "ordinal"
    if knob in NUMERIC_BATCH:
        return "numeric"
    if knob in CATEGORICAL_BATCH:
        return "categorical"
    # Any future free knob is treated as categorical: a safe, explicit grid
    # choice rather than silently assuming an order it does not have.
    return "categorical"


def _grid_index(values: Sequence, current) -> int | None:
    try:
        return list(values).index(current)
    except ValueError:
        if all(isinstance(v, (int, float)) and not isinstance(v, bool)
               for v in values) and isinstance(current, (int, float)):
            return min(range(len(values)), key=lambda i: (abs(values[i] - current), i))
        return None


class Encoding:
    """The mixed ordinal/numeric/categorical vector encoding of one problem.

    Ordinal knobs (`drive`, `layer`) use their grid index scaled to [0, 1],
    numeric knobs use their value scaled to [0, 1], and categorical knobs
    (`vth`, `family`, `shielded`) use one-hot dimensions.  Locked knobs are not
    represented: their values come from the problem's base route.
    """

    def __init__(self, problem: Problem, tech, grids: dict[str, Grid] | None = None):
        self.problem = problem
        self.tech = tech
        if grids is None:
            grids = {k: problem.grid(tech, k) for k in problem.free_knobs}
        self.grids = grids
        self.knobs = tuple(problem.free_knobs)
        self.kind = {knob: knob_kind(knob) for knob in self.knobs}
        self.offsets: dict[str, tuple[int, int, str]] = {}
        cursor = 0
        for knob in self.knobs:
            width = len(grids[knob].values) if self.kind[knob] == "categorical" else 1
            self.offsets[knob] = (cursor, cursor + width, self.kind[knob])
            cursor += width
        self.dim = cursor
        self.continuous_dims = [
            self.offsets[k][0] for k in self.knobs if self.kind[k] != "categorical"
        ]
        self.scalar_knobs = [
            k for k in self.knobs if self.kind[k] != "categorical"
        ]
        self.categorical_knobs = [
            k for k in self.knobs if self.kind[k] == "categorical"
        ]
        self.categorical_slices = [
            self.offsets[k] for k in self.categorical_knobs
        ]
        self.rules = problem.rules(tech.cfg)
        self.base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        self._cache: dict[tuple, Any] = {}

    def slice(self, knob: str):
        start, stop, _kind = self.offsets[knob]
        return slice(start, stop)

    def _encode_knob(self, knob: str, value, x: np.ndarray) -> None:
        start, _stop, kind = self.offsets[knob]
        values = self.grids[knob].values
        if kind == "categorical":
            try:
                index = list(values).index(value)
            except ValueError:
                raise ValueError(
                    f"{knob} value {value!r} is not in its grid") from None
            x[start + index] = 1.0
            return
        if kind == "ordinal":
            index = _grid_index(values, value)
            if index is None:
                raise ValueError(f"{knob} value {value!r} is not in its grid")
            x[start] = index / (len(values) - 1) if len(values) > 1 else 0.0
            return
        lo, hi = float(values[0]), float(values[-1])
        scaled = 0.0 if hi <= lo else (float(value) - lo) / (hi - lo)
        x[start] = min(1.0, max(0.0, scaled))

    def encode(self, candidate) -> np.ndarray:
        x = np.zeros(self.dim, dtype=float)
        for knob in self.knobs:
            value = (candidate.max_tran_ns if knob == "max_tran_ns"
                     else getattr(candidate.route, knob))
            self._encode_knob(knob, value, x)
        return x

    def _decode_knob(self, knob: str, x: np.ndarray):
        start, stop, kind = self.offsets[knob]
        values = self.grids[knob].values
        if kind == "categorical":
            part = x[start:stop]
            return values[int(np.argmax(part))] if len(values) else values[0]
        raw = float(x[start])
        if len(values) == 1:
            return values[0]
        raw = min(1.0, max(0.0, raw))
        if kind == "ordinal":
            index = math.floor(raw * (len(values) - 1) + 0.5)
            return values[min(len(values) - 1, max(0, index))]
        lo, hi = float(values[0]), float(values[-1])
        target = lo + raw * (hi - lo)
        return min(values, key=lambda value: (abs(float(value) - target), value))

    def candidate(self, values: dict[str, Any]):
        key = tuple(values[knob] for knob in self.knobs)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        changes = {}
        limit = self.problem.max_tran_ns
        for knob in self.knobs:
            value = values[knob]
            if knob == "max_tran_ns":
                limit = float(value)
            else:
                changes[knob] = value
        route = self.base
        if changes:
            route = optimize.apply(self.problem, self.tech.stack, route,
                                   rules=self.rules, **changes)
        result = optimize.CandidateIdentity(route, limit)
        self._cache[key] = result
        return result

    def decode(self, x: np.ndarray) -> optimize.CandidateIdentity:
        values = {knob: self._decode_knob(knob, x) for knob in self.knobs}
        return self.candidate(values)

    def grid_step(self, knob: str) -> float | None:
        """One grid step in the encoded coordinate, or None if there is none."""
        kind = self.kind[knob]
        if kind == "categorical":
            return None
        values = self.grids[knob].values
        if len(values) < 2:
            return None
        if kind == "ordinal":
            return 1.0 / (len(values) - 1)
        lo, hi = float(values[0]), float(values[-1])
        if hi <= lo:
            return None
        gaps = [float(b) - float(a)
                for a, b in itertools.pairwise(values)
                if float(b) > float(a)]
        if not gaps:
            return None
        return min(gaps) / (hi - lo)

    def below_grid_steps(self, side: float) -> bool:
        """Whether `side` is narrower than one grid step on every scalar knob."""
        steps = [self.grid_step(knob) for knob in self.scalar_knobs]
        steps = [step for step in steps if step is not None]
        return all(side < step - 1e-12 for step in steps)


@dataclass
class TrustRegion:
    """The trust-region side and consecutive success/failure counters."""

    side: float = INITIAL_SIDE
    successes: int = 0
    failures: int = 0

    def reset(self) -> None:
        self.side = INITIAL_SIDE
        self.successes = 0
        self.failures = 0

    def update(self, improved: bool, *, dims: int, wave_size: int) -> None:
        """Update the trust region after one batch wave.

        `dims` is the encoded vector length and `wave_size` is that wave's Q.
        """
        wave_size = max(1, int(wave_size))
        dims = max(1, int(dims))
        if improved:
            self.successes += 1
            self.failures = 0
            if self.successes >= SUCCESSES_TO_EXPAND:
                self.side = min(MAX_SIDE, self.side * 2.0)
                self.successes = 0
        else:
            self.failures += 1
            self.successes = 0
            limit = math.ceil(dims / wave_size) + 1
            if self.failures >= limit:
                self.side = max(1e-12, self.side * 0.5)
                self.failures = 0


def improves_score(incumbent: float, candidate: float) -> bool:
    """Strict relative improvement over `incumbent` by fixed 1e-9."""
    if not math.isfinite(candidate) or not math.isfinite(incumbent):
        return False
    if candidate >= incumbent:
        return False
    if incumbent == 0.0:
        return candidate < 0.0
    return incumbent - candidate > IMPROVEMENT_REL * abs(incumbent)


def expected_slots_per_point(rows: Sequence) -> float:
    """Mean fresh simulations per solve seen so far, starting at 3."""
    if not rows:
        return 3.0
    return sum(getattr(row, "simulated", 0) for row in rows) / len(rows)


def batch_size(slots: int, rows: Sequence) -> int:
    """Q = max(1, slots // mean simulations per solve)."""
    expected = expected_slots_per_point(rows)
    if expected <= 0:
        return max(1, int(slots))
    return max(1, math.floor(int(slots) / expected))


def problem_seed(problem: Problem) -> int:
    """A stable 64-bit seed from the problem's canonical TOML."""
    from dataclasses import replace

    text = dump_problem(replace(problem, provenance=None))
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little")


def _base_candidate(problem: Problem, tech, incumbent, knob: str, value,
                    rules: dict | None):
    if knob == "max_tran_ns":
        return optimize.CandidateIdentity(incumbent.route, float(value))
    route = optimize.apply(problem, tech.stack, incumbent.route, rules=rules,
                           **{knob: value})
    return optimize.CandidateIdentity(route, incumbent.max_tran_ns)


def pattern_core(problem: Problem, tech, incumbent, grids: dict[str, Grid],
                 rules: dict | None = None) -> list:
    """Every one-step neighbour on each free knob (the pattern core)."""
    rules = problem.rules(tech.cfg) if rules is None else rules
    out = []
    seen = set()
    for knob in problem.free_knobs:
        grid = grids[knob]
        values = grid.values
        current = (incumbent.max_tran_ns if knob == "max_tran_ns"
                   else getattr(incumbent.route, knob))
        index = _grid_index(values, current)
        kind = knob_kind(knob)
        if kind == "categorical":
            changes = [value for value in values if value != current]
        else:
            if index is None:
                continue
            changes = [values[target] for target in (index - 1, index + 1)
                       if 0 <= target < len(values)]
        for value in changes:
            candidate = _base_candidate(problem, tech, incumbent, knob, value, rules)
            if candidate not in seen:
                seen.add(candidate)
                out.append(candidate)
    return out


def edge_probes(problem: Problem, tech, incumbent, grids: dict[str, Grid],
                rules: dict | None = None) -> list:
    """Long-range line-search probes along ordinal/numeric knobs and grid ends."""
    rules = problem.rules(tech.cfg) if rules is None else rules
    out = []
    seen = set()
    for knob in problem.free_knobs:
        kind = knob_kind(knob)
        if kind == "categorical":
            continue
        grid = grids[knob]
        values = grid.values
        current = (incumbent.max_tran_ns if knob == "max_tran_ns"
                   else getattr(incumbent.route, knob))
        index = _grid_index(values, current)
        if index is None:
            continue
        targets = []
        for delta in EDGE_STEPS:
            target = index + delta
            if (0 <= target < len(values) and target != index
                    and target not in targets):
                targets.append(target)
        for target in (0, len(values) - 1):
            if target != index and target not in targets:
                targets.append(target)
        for target in targets:
            candidate = _base_candidate(problem, tech, incumbent, knob,
                                        values[target], rules)
            if candidate not in seen:
                seen.add(candidate)
                out.append(candidate)
    return out


def _grid_coords(encoding: Encoding, knob: str, values) -> list[float]:
    kind = encoding.kind[knob]
    if kind == "ordinal":
        n = len(values)
        return [i / (n - 1) if n > 1 else 0.0 for i in range(n)]
    lo, hi = float(values[0]), float(values[-1])
    if hi <= lo:
        return [0.0 for _ in values]
    return [min(1.0, max(0.0, (float(v) - lo) / (hi - lo))) for v in values]


def _trust_region_candidates(encoding: Encoding, incumbent, side: float,
                             rng: np.random.Generator,
                             count: int | None = None) -> list:
    """Draw random candidates in the incumbent's trust region.

    The scalar box is [incumbent - side/2, incumbent + side/2], clipped to
    [0, 1].  Categorical knobs switch with probability `side`.  Every draw
    changes at least one knob; a draw with no legal alternative is skipped.
    """
    x0 = encoding.encode(incumbent)
    half = max(0.0, side) * 0.5
    current = {}
    allowed = {}
    for knob in encoding.knobs:
        values = encoding.grids[knob].values
        kind = encoding.kind[knob]
        current[knob] = (incumbent.max_tran_ns if knob == "max_tran_ns"
                         else getattr(incumbent.route, knob))
        if kind == "categorical":
            allowed[knob] = values
            continue
        start = encoding.offsets[knob][0]
        coords = _grid_coords(encoding, knob, values)
        index = _grid_index(values, current[knob])
        inside = [i for i, coord in enumerate(coords)
                  if abs(coord - float(x0[start])) <= half + 1e-12]
        if not inside:
            inside = [index] if index is not None else [0]
        allowed[knob] = inside
    out = []
    seen = set()
    attempts = THOMPSON_CANDIDATES if count is None else count
    for _ in range(max(0, attempts)):
        values = {}
        changed = False
        for knob in encoding.knobs:
            values_now = encoding.grids[knob].values
            kind = encoding.kind[knob]
            if kind == "categorical":
                if len(values_now) <= 1:
                    value = current[knob]
                elif float(rng.random()) < side:
                    others = [v for v in values_now if v != current[knob]]
                    if not others:
                        value = current[knob]
                    else:
                        value = others[int(rng.integers(len(others)))]
                        changed = True
                else:
                    value = current[knob]
            else:
                indices = allowed[knob]
                if len(indices) <= 1:
                    index = indices[0]
                else:
                    index = indices[int(rng.integers(len(indices)))]
                value = values_now[index]
                if value != current[knob]:
                    changed = True
            values[knob] = value
        if not changed:
            alternatives = []
            for knob in encoding.knobs:
                kind = encoding.kind[knob]
                values_now = encoding.grids[knob].values
                if kind == "categorical":
                    if side > 0.0:
                        alternatives.extend(
                            (knob, value) for value in values_now
                            if value != current[knob])
                else:
                    alternatives.extend(
                        (knob, values_now[index]) for index in allowed[knob]
                        if values_now[index] != current[knob])
            if not alternatives:
                continue
            knob, value = alternatives[int(rng.integers(len(alternatives)))]
            values[knob] = value
        candidate = encoding.candidate(values)
        if candidate in seen:
            continue
        seen.add(candidate)
        out.append(candidate)
    return out


def _kernel_matern52(X1: np.ndarray, X2: np.ndarray,
                     cont_dims: Sequence[int], cont_ell: np.ndarray) -> np.ndarray:
    if not cont_dims:
        return np.ones((X1.shape[0], X2.shape[0]), dtype=float)
    A = X1[:, list(cont_dims)] / cont_ell
    B = X2[:, list(cont_dims)] / cont_ell
    sq = (np.sum(A * A, axis=1)[:, None] + np.sum(B * B, axis=1)[None, :]
          - 2.0 * (A @ B.T))
    sq = np.maximum(sq, 0.0)
    r = np.sqrt(sq)
    sqrt5 = math.sqrt(5.0)
    return (1.0 + sqrt5 * r + (5.0 / 3.0) * sq) * np.exp(-sqrt5 * r)


def _kernel_overlap(X1: np.ndarray, X2: np.ndarray,
                    cat_slices: Sequence[tuple[int, int, str]],
                    cat_ell: np.ndarray) -> np.ndarray:
    out = np.ones((X1.shape[0], X2.shape[0]), dtype=float)
    for ((start, stop, _knob), ell) in zip(cat_slices, cat_ell, strict=True):
        if stop - start <= 1:
            continue
        overlap = X1[:, start:stop] @ X2[:, start:stop].T
        mismatch = np.maximum(0.0, 1.0 - overlap)
        out *= np.exp(-mismatch / ell)
    return out


class MixedGP:
    """GP regression with Matern-5/2 ARD and categorical overlap kernels."""

    def __init__(self, encoding: Encoding, nugget: float | None = None):
        self.encoding = encoding
        self.cont_dims = list(encoding.continuous_dims)
        self.cat_slices = list(encoding.categorical_slices)
        self.nugget = GP_NUGGET if nugget is None else float(nugget)
        self.X: np.ndarray | None = None
        self.y_mean = 0.0
        self.y_std = 1.0
        self.cont_ell = np.full(len(self.cont_dims), 0.5)
        self.cat_ell = np.full(len(self.cat_slices), 0.5)
        self.L: np.ndarray | None = None
        self.alpha: np.ndarray | None = None

    def _kernel(self, X1: np.ndarray, X2: np.ndarray,
                cont_ell: np.ndarray | None = None,
                cat_ell: np.ndarray | None = None) -> np.ndarray:
        cont_ell = self.cont_ell if cont_ell is None else cont_ell
        cat_ell = self.cat_ell if cat_ell is None else cat_ell
        return (_kernel_matern52(X1, X2, self.cont_dims, cont_ell)
                * _kernel_overlap(X1, X2, self.cat_slices, cat_ell))

    def _log_marginal(self, X: np.ndarray, z: np.ndarray,
                      cont_ell: np.ndarray, cat_ell: np.ndarray) -> float:
        K = self._kernel(X, X, cont_ell, cat_ell)
        K[np.diag_indices_from(K)] += self.nugget
        try:
            L = np.linalg.cholesky(K)
        except np.linalg.LinAlgError:
            return -math.inf
        alpha = np.linalg.solve(L, z)
        alpha = np.linalg.solve(L.T, alpha)
        return (-0.5 * float(z @ alpha)
                - float(np.sum(np.log(np.diag(L))))
                - 0.5 * len(z) * math.log(2.0 * math.pi))

    def _fit_parameters(self, X: np.ndarray, z: np.ndarray) -> None:
        n_cont = len(self.cont_dims)
        n_cat = len(self.cat_slices)
        base_cont = np.full(n_cont, 0.5)
        base_cat = np.full(n_cat, 0.5)
        best_ll = -math.inf
        best_cont = base_cont.copy()
        best_cat = base_cat.copy()
        # A short maximum-likelihood grid over a common lengthscale, then one
        # coordinate sweep for per-dimension ARD lengthscales.
        for scale in (0.2, 0.5, 1.0, 2.0):
            cont = base_cont * scale
            cat = base_cat * scale
            ll = self._log_marginal(X, z, cont, cat)
            if ll > best_ll + 1e-12:
                best_ll = ll
                best_cont, best_cat = cont, cat
        for index in range(n_cont):
            for factor in (0.5, 2.0):
                trial = best_cont.copy()
                trial[index] = min(1e3, max(1e-3, float(trial[index]) * factor))
                ll = self._log_marginal(X, z, trial, best_cat)
                if ll > best_ll + 1e-12:
                    best_ll = ll
                    best_cont = trial
        for index in range(n_cat):
            for factor in (0.5, 2.0):
                trial = best_cat.copy()
                trial[index] = min(1e3, max(1e-3, float(trial[index]) * factor))
                ll = self._log_marginal(X, z, best_cont, trial)
                if ll > best_ll + 1e-12:
                    best_ll = ll
                    best_cat = trial
        self.cont_ell = best_cont
        self.cat_ell = best_cat

    def fit(self, X: np.ndarray, y: np.ndarray, *,
            params: tuple[np.ndarray, np.ndarray] | None = None) -> MixedGP:
        X = np.asarray(X, dtype=float)
        y = np.asarray(y, dtype=float)
        if X.ndim == 1:
            X = X.reshape(len(X), -1)
        self.X = X
        self.y_mean = float(np.mean(y)) if len(y) else 0.0
        std = float(np.std(y)) if len(y) else 1.0
        self.y_std = std if std > 1e-12 else 1.0
        if len(y) == 0:
            return self
        z = (y - self.y_mean) / self.y_std
        if params is None:
            self._fit_parameters(X, z)
        else:
            self.cont_ell = np.asarray(params[0], dtype=float).copy()
            self.cat_ell = np.asarray(params[1], dtype=float).copy()
        K = self._kernel(X, X)
        K[np.diag_indices_from(K)] += self.nugget
        jitter = 0.0
        while True:
            try:
                self.L = np.linalg.cholesky(K + jitter * np.eye(len(K)))
                break
            except np.linalg.LinAlgError:
                jitter = 1e-9 if jitter == 0.0 else jitter * 10.0
                if jitter > 1.0:
                    raise
        self.alpha = np.linalg.solve(self.L.T, np.linalg.solve(self.L, z))
        return self

    def predict(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if self.X is None or len(self.X) == 0:
            return (np.zeros(len(X)), np.ones(len(X)))
        assert self.L is not None and self.alpha is not None
        K_s = self._kernel(self.X, X)
        mean_z = K_s.T @ self.alpha
        V = np.linalg.solve(self.L, K_s)
        var_z = np.maximum(0.0, 1.0 - np.sum(V * V, axis=0))
        mean = self.y_mean + self.y_std * mean_z
        var = (self.y_std ** 2) * np.maximum(var_z, 1e-12)
        return mean, var

    def posterior_covariance(self, X: np.ndarray) -> np.ndarray:
        if self.X is None or len(self.X) == 0:
            return np.eye(len(X)) * (self.y_std ** 2)
        assert self.L is not None
        K_ss = self._kernel(X, X)
        K_s = self._kernel(self.X, X)
        V = np.linalg.solve(self.L, K_s)
        cov = K_ss - V.T @ V
        cov = (cov + cov.T) * 0.5
        cov = np.maximum(cov, -1.0)  # guard against tiny negative roundoff
        cov[np.diag_indices_from(cov)] = np.maximum(
            cov[np.diag_indices_from(cov)], 1e-12)
        cov *= self.y_std ** 2
        return cov


def _encode_rows(encoding: Encoding, rows: Sequence) -> np.ndarray:
    return np.array([encoding.encode(row.identity) for row in rows], dtype=float)


def _select_training_rows(rows: Sequence, encoding: Encoding,
                          incumbent, limit: int | None = None) -> list:
    if limit is None:
        limit = GP_MAX_ROWS
    if len(rows) <= limit:
        return list(rows)
    incumbent_x = encoding.encode(incumbent) if incumbent is not None else None
    X = _encode_rows(encoding, rows)
    if incumbent_x is None:
        order = sorted(range(len(rows)), key=lambda i: -i)
    else:
        distances = np.max(np.abs(X - incumbent_x), axis=1)
        order = sorted(range(len(rows)), key=lambda i: (float(distances[i]), -i))
    chosen = sorted(order[:limit])
    return [rows[i] for i in chosen]


def _sigmoid(values: np.ndarray) -> np.ndarray:
    clipped = np.clip(values, -50.0, 50.0)
    return 1.0 / (1.0 + np.exp(-clipped))


class MetricSurrogates:
    """One log-metric GP per metric plus the feasibility GP.

    Hyperparameters are reused between refits once enough rows exist, and fit is
    keyed on finished rows/pending identities/refs/incumbent rather than on the
    objective weights, so changing weights reuses the same posterior models.
    """

    OPTIMIZE_ALWAYS = 24
    OPTIMIZE_BUCKET = 40

    def __init__(self, encoding: Encoding):
        self.encoding = encoding
        self.fit_count = 0
        self._signature = None
        self.metric_gps: dict[str, MixedGP | None] = {}
        self._metric_params: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._metric_opt_counts: dict[str, int] = {}
        self.feasibility_gp: MixedGP | None = None
        self._feas_params: tuple[np.ndarray, np.ndarray] | None = None
        self._feas_opt_count = -1
        self._refs: dict[str, float] = {}

    def _encode_pending(self, pending: Sequence) -> np.ndarray:
        if not pending:
            return np.empty((0, self.encoding.dim), dtype=float)
        rows = []
        for item in pending:
            candidate = item.identity if hasattr(item, "identity") else item
            rows.append(self.encoding.encode(candidate))
        return np.array(rows, dtype=float)

    def _need_optimize(self, metric: str, count: int) -> bool:
        if metric not in self._metric_params:
            return True
        if count <= self.OPTIMIZE_ALWAYS:
            return True
        last = self._metric_opt_counts.get(metric, 0)
        return count // self.OPTIMIZE_BUCKET != last // self.OPTIMIZE_BUCKET

    def _need_feas_optimize(self, count: int) -> bool:
        if self._feas_params is None:
            return True
        if count <= self.OPTIMIZE_ALWAYS:
            return True
        return (count // self.OPTIMIZE_BUCKET
                != self._feas_opt_count // self.OPTIMIZE_BUCKET)

    def fit(self, problem: Problem, rows: Sequence, refs: dict[str, float],
            incumbent, pending: Sequence = ()) -> bool:
        pending = list(pending)
        # Weight/reference changes must not force a refit: the posterior depends
        # only on finished rows, pending identities and the incumbent used for
        # row selection.  `refs` and `problem.weights` enter only at scoring.
        # Weight changes (and a new incumbent they pick) must not force a
        # refit: the posterior depends only on finished rows and pending
        # identities. Weights and refs enter only at scoring.
        signature = (
            tuple((row.identity.key(), row.status) for row in rows),
            tuple(sorted(
                item.identity.key() if hasattr(item, "identity")
                else item.key() for item in pending)),
        )
        if signature == self._signature:
            return False
        self._signature = signature
        self._refs = {k: float(v) for k, v in refs.items() if v is not None}
        domain_rows = [row for row in rows
                       if optimize.in_domain(problem, row.route, row.max_tran_ns)]
        feasible = [row for row in domain_rows if row.feasible]
        domain_pending = [
            item for item in pending
            if optimize.in_domain(
                problem,
                (item.identity if hasattr(item, "identity") else item).route,
                (item.identity if hasattr(item, "identity") else item).max_tran_ns,
            )
        ]
        X_pending = self._encode_pending(domain_pending)
        self.metric_gps = {}
        for metric in METRICS:
            pairs = []
            for row in feasible:
                value = row.metric(metric)
                if value is not None and value > 0 and math.isfinite(value):
                    pairs.append((row, float(value)))
            if not pairs:
                self.metric_gps[metric] = None
                continue
            by_identity = {row.identity: value for row, value in pairs}
            selected = _select_training_rows(
                [row for row, _value in pairs], self.encoding, incumbent)
            y = np.log(np.array([by_identity[row.identity] for row in selected],
                                dtype=float))
            X = _encode_rows(self.encoding, selected)
            optimize_here = self._need_optimize(metric, len(selected))
            params = None if optimize_here else self._metric_params[metric]
            base = MixedGP(self.encoding).fit(X, y, params=params)
            if params is None:
                self._metric_params[metric] = (
                    base.cont_ell.copy(), base.cat_ell.copy())
                self._metric_opt_counts[metric] = len(selected)
            gp = base
            if len(X_pending):
                mean, _var = base.predict(X_pending)
                X_aug = np.vstack([X, X_pending])
                y_aug = np.concatenate([y, mean])
                gp = MixedGP(self.encoding).fit(
                    X_aug, y_aug, params=(base.cont_ell, base.cat_ell))
            self.metric_gps[metric] = gp

        feas_pairs = [(row, 1.0 if row.feasible else -1.0)
                      for row in domain_rows]
        if feas_pairs:
            by_identity = {row.identity: label for row, label in feas_pairs}
            selected = _select_training_rows(
                [row for row, _label in feas_pairs], self.encoding, incumbent)
            y = np.array([by_identity[row.identity] for row in selected],
                         dtype=float)
            X = _encode_rows(self.encoding, selected)
            optimize_here = self._need_feas_optimize(len(selected))
            params = None if optimize_here else self._feas_params
            base = MixedGP(self.encoding).fit(X, y, params=params)
            if params is None:
                self._feas_params = (base.cont_ell.copy(), base.cat_ell.copy())
                self._feas_opt_count = len(selected)
            gp = base
            if len(X_pending):
                mean, _var = base.predict(X_pending)
                X_aug = np.vstack([X, X_pending])
                y_aug = np.concatenate([y, mean])
                gp = MixedGP(self.encoding).fit(
                    X_aug, y_aug, params=(base.cont_ell, base.cat_ell))
            self.feasibility_gp = gp
        else:
            self.feasibility_gp = None
        self.fit_count += 1
        return True

    def posterior_metric_means(self,
                               candidates: Sequence) -> dict[str, np.ndarray]:
        if not candidates:
            return {}
        X = np.array([self.encoding.encode(candidate)
                      for candidate in candidates], dtype=float)
        out = {}
        for metric in METRICS:
            gp = self.metric_gps.get(metric)
            if gp is None:
                continue
            mean, var = gp.predict(X)
            out[metric] = np.exp(np.clip(mean + 0.5 * var, -50.0, 50.0))
        return out

    def sample_metric_values(self, problem: Problem, candidates: Sequence,
                             refs: dict[str, float], rng: np.random.Generator,
                             slots: int, *,
                             weights: dict[str, float] | None = None,
                             expression: str | None = None
                             ) -> dict[str, np.ndarray]:
        if not candidates or slots <= 0:
            return {}
        if expression is None and weights is None:
            expression = problem.expression
        if expression is not None:
            from longhaul.cost_expr import compile_expression

            active = list(compile_expression(expression).metrics)
        else:
            effective = problem.weights if weights is None else weights
            active = [metric for metric in METRICS
                      if effective.get(metric, 0.0) > 0]
        X = np.array([self.encoding.encode(candidate)
                      for candidate in candidates], dtype=float)
        count = len(candidates)
        out = {}
        for metric in active:
            gp = self.metric_gps.get(metric)
            if gp is None:
                continue
            mean, _var = gp.predict(X)
            cov = gp.posterior_covariance(X)
            cov[np.diag_indices_from(cov)] += 1e-9
            jitter = 0.0
            while True:
                try:
                    L = np.linalg.cholesky(cov + jitter * np.eye(count))
                    break
                except np.linalg.LinAlgError:
                    jitter = 1e-8 if jitter == 0.0 else jitter * 10.0
                    if jitter > 1.0:
                        L = None
                        break
            samples = np.empty((slots, count), dtype=float)
            for slot in range(slots):
                if L is None:
                    log_sample = mean
                else:
                    log_sample = mean + L @ rng.standard_normal(count)
                samples[slot] = np.exp(np.clip(log_sample, -50.0, 50.0))
            out[metric] = samples
        return out

    def score_samples(self, problem: Problem,
                      metric_samples: dict[str, np.ndarray],
                      refs: dict[str, float], *,
                      weights: dict[str, float] | None = None,
                      expression: str | None = None) -> np.ndarray:
        if expression is None and weights is None:
            expression = problem.expression
        if not metric_samples:
            return np.zeros((0, 0), dtype=float)
        shape = next(iter(metric_samples.values())).shape
        if expression is not None:
            from longhaul.cost_expr import compile_expression

            compiled = compile_expression(expression)
            env: dict[str, Any] = {}
            for metric in compiled.metrics:
                if metric not in metric_samples:
                    return np.full(shape, np.inf, dtype=float)
                _unit, scale = optimize.METRIC_UNITS[metric]
                env[metric] = metric_samples[metric] * scale
            for metric in compiled.ref_metrics:
                ref = refs.get(metric)
                if ref is None or ref <= 0:
                    return np.full(shape, np.inf, dtype=float)
                _unit, scale = optimize.METRIC_UNITS[metric]
                env[f"{metric}_ref"] = float(ref) * scale
            return compiled.eval_array(env, shape)
        weights = problem.weights if weights is None else weights
        scores = np.zeros(shape, dtype=float)
        for metric in METRICS:
            weight = weights.get(metric, 0.0)
            if weight <= 0 or metric not in metric_samples:
                continue
            ref = refs.get(metric)
            if ref is None or ref <= 0:
                continue
            scores += weight * metric_samples[metric] / ref
        return scores

    def thompson_candidates(self, problem: Problem, candidates: Sequence,
                            refs: dict[str, float], needed: int,
                            rng: np.random.Generator, *,
                            weights: dict[str, float] | None = None,
                            expression: str | None = None) -> list:
        if needed <= 0 or not candidates:
            return []
        if expression is None and weights is None:
            expression = problem.expression
        weights = problem.weights if weights is None else weights
        X = np.array([self.encoding.encode(candidate)
                      for candidate in candidates], dtype=float)
        if self.feasibility_gp is not None:
            feas_mean, _var = self.feasibility_gp.predict(X)
            probabilities = _sigmoid(feas_mean)
        else:
            probabilities = np.full(len(candidates), 0.5)
        eligible_indices = [
            index for index in range(len(candidates))
            if probabilities[index] >= FEASIBILITY_THRESHOLD]
        if not eligible_indices:
            return []
        eligible = [candidates[index] for index in eligible_indices]
        if expression is not None:
            from longhaul.cost_expr import compile_expression

            compiled = compile_expression(expression)
            for metric in compiled.metrics:
                if self.metric_gps.get(metric) is None:
                    return []
            for metric in compiled.ref_metrics:
                ref = refs.get(metric)
                if ref is None or ref <= 0:
                    return []
        else:
            for metric in METRICS:
                if weights.get(metric, 0.0) <= 0:
                    continue
                if self.metric_gps.get(metric) is None:
                    continue
                ref = refs.get(metric)
                if ref is None or ref <= 0:
                    return []
        values = self.sample_metric_values(
            problem, eligible, refs, rng, needed,
            weights=weights, expression=expression)
        if not values:
            return []
        scores = self.score_samples(
            problem, values, refs, weights=weights, expression=expression)
        chosen = []
        used = np.zeros(len(eligible), dtype=bool)
        for slot in range(needed):
            available = ~used
            if not available.any() or scores.shape[0] <= slot:
                break
            masked = np.where(available, scores[slot], np.inf)
            index = int(np.argmin(masked))
            if not math.isfinite(float(masked[index])):
                break
            used[index] = True
            chosen.append(eligible[index])
        return chosen


def thompson_candidates(run, encoding: Encoding, incumbent, side: float,
                        needed: int, rng: np.random.Generator,
                        excluded: set | None = None) -> list:
    """Fill up to `needed` batch slots by joint Thompson sampling."""
    if needed <= 0:
        return []
    problem = run.problem
    excluded = set() if excluded is None else excluded
    raw = _trust_region_candidates(encoding, incumbent, side, rng)
    candidates = []
    seen = set()
    for candidate in raw:
        if (candidate in run.evaluated or candidate in excluded
                or candidate in seen):
            continue
        if not optimize.in_domain(problem, candidate.route, candidate.max_tran_ns):
            continue
        seen.add(candidate)
        candidates.append(candidate)
    if not candidates:
        return []

    domain_rows = [
        row for row in run.rows
        if optimize.in_domain(problem, row.route, row.max_tran_ns)
    ]
    scored_rows = []
    for row in domain_rows:
        if not row.feasible:
            continue
        score = optimize.objective(problem, row, run.refs)
        if score is not None:
            scored_rows.append((row, score))
    if not scored_rows:
        return []
    selected = _select_training_rows(
        [row for row, _score in scored_rows], encoding, incumbent)
    score_by_identity = {row.identity: score for row, score in scored_rows}
    y_scores = np.array([score_by_identity[row.identity]
                         for row in selected], dtype=float)

    feasibility_rows = _select_training_rows(domain_rows, encoding, incumbent)
    feasibility_y = np.array([
        1.0 if row.feasible else -1.0 for row in feasibility_rows
    ], dtype=float)

    X_candidates = np.array([encoding.encode(c) for c in candidates], dtype=float)
    if len(feasibility_rows):
        feas_gp = MixedGP(encoding).fit(
            _encode_rows(encoding, feasibility_rows), feasibility_y)
        feas_mean, _feas_var = feas_gp.predict(X_candidates)
        probabilities = _sigmoid(feas_mean)
    else:
        probabilities = np.full(len(candidates), 0.5)

    eligible_indices = [i for i in range(len(candidates))
                        if probabilities[i] >= FEASIBILITY_THRESHOLD]
    if not eligible_indices:
        return []
    eligible = [candidates[i] for i in eligible_indices]
    X_elig = X_candidates[eligible_indices]
    score_gp = MixedGP(encoding).fit(
        _encode_rows(encoding, selected), y_scores)
    mean, _var = score_gp.predict(X_elig)
    cov = score_gp.posterior_covariance(X_elig)
    cov[np.diag_indices_from(cov)] += 1e-9
    jitter = 0.0
    while True:
        try:
            L = np.linalg.cholesky(cov + jitter * np.eye(len(cov)))
            break
        except np.linalg.LinAlgError:
            jitter = 1e-8 if jitter == 0.0 else jitter * 10.0
            if jitter > 1.0:
                return []
    selected = []
    used = np.zeros(len(eligible), dtype=bool)
    for _slot in range(needed):
        available = ~used
        if not available.any():
            break
        draw = rng.standard_normal(len(eligible))
        sample = mean + L @ draw
        masked = np.where(available, sample, np.inf)
        index = int(np.argmin(masked))
        if not math.isfinite(float(masked[index])):
            break
        used[index] = True
        selected.append(eligible[index])
    return selected


def _lhs_candidates(encoding: Encoding, rng: np.random.Generator,
                    count: int) -> list:
    """A seeded Latin-hypercube sample decoded to the problem's grids."""
    if count <= 0:
        return []
    n_knobs = len(encoding.knobs)
    if n_knobs == 0:
        return [encoding.decode(np.zeros(0, dtype=float))]
    strata = np.empty((count, n_knobs), dtype=float)
    for j in range(n_knobs):
        perm = rng.permutation(count)
        strata[:, j] = (perm + rng.random(count)) / count
    out = []
    for row in range(count):
        x = np.zeros(encoding.dim, dtype=float)
        for j, knob in enumerate(encoding.knobs):
            start, _stop, kind = encoding.offsets[knob]
            values = encoding.grids[knob].values
            u = float(strata[row, j])
            if kind == "categorical":
                index = min(len(values) - 1, max(0, int(u * len(values))))
                x[start + index] = 1.0
            elif kind == "ordinal":
                index = min(len(values) - 1, max(0, int(u * len(values))))
                x[start] = index / (len(values) - 1) if len(values) > 1 else 0.0
            else:
                lo, hi = float(values[0]), float(values[-1])
                if len(values) <= 1 or hi <= lo:
                    x[start] = 0.0
                else:
                    target = lo + u * (hi - lo)
                    index = min(range(len(values)),
                                key=lambda i: (abs(float(values[i]) - target), i))
                    x[start] = min(1.0, max(
                        0.0, (float(values[index]) - lo) / (hi - lo)))
        out.append(encoding.decode(x))
    return out


def _domain_cursor(run, problem: Problem, grids: dict[str, Grid], tech,
                   start, rules: dict):
    """A deterministic lazy fallback over the fixed domain order."""
    it = iter(optimize._domain_candidates(problem, grids, tech, start, rules))
    blocked = set()

    def take(needed: int, excluded: set | None = None) -> list:
        excluded = set() if excluded is None else excluded
        out = []
        while len(out) < needed:
            try:
                candidate = next(it)
            except StopIteration:
                break
            if (candidate in run.evaluated or candidate in blocked
                    or candidate in excluded):
                continue
            blocked.add(candidate)
            out.append(candidate)
        return out

    return take


def _fresh_candidates(run, encoding: Encoding, rng: np.random.Generator,
                      needed: int, blocked: set, fallback) -> list:
    """Fill slots with fresh LHS samples, falling back to domain order."""
    out = []
    if needed <= 0:
        return out
    for _round in range(12):
        remaining = needed - len(out)
        if remaining <= 0:
            break
        draw = max(remaining, 1)
        sampled = _lhs_candidates(encoding, rng, draw)
        if not sampled:
            break
        for candidate in sampled:
            if candidate in run.evaluated or candidate in blocked:
                continue
            blocked.add(candidate)
            out.append(candidate)
            if len(out) >= needed:
                break
    while len(out) < needed:
        more = fallback(needed - len(out), blocked)
        if not more:
            break
        added = False
        for candidate in more:
            if candidate in run.evaluated or candidate in blocked:
                continue
            blocked.add(candidate)
            out.append(candidate)
            added = True
        if not added:
            break
    return out


def _add_candidate(candidate, wave: list, blocked: set, q: int,
                   evaluated) -> None:
    if len(wave) >= q:
        return
    if candidate in evaluated or candidate in blocked:
        return
    blocked.add(candidate)
    wave.append(candidate)


GLOBAL_ENUMERATE_LIMIT = 2048
GLOBAL_SAMPLE = 512
MAXIMIN_ENUMERATE_LIMIT = 20000
MAXIMIN_SAMPLE = 2048


class _ExploreMix:
    """Cumulative global-exploration share, rounded so the long-run matches."""

    def __init__(self, fraction: float):
        self.fraction = max(0.0, min(1.0, float(fraction)))
        self.count = 0
        self.globals = 0

    def choose(self) -> str | None:
        """'thompson' or 'maximin' for a global proposal, else None."""
        self.count += 1
        if self.fraction <= 0.0:
            return None
        target = round(self.fraction * self.count)
        if self.globals >= target:
            return None
        kind = "thompson" if self.globals % 2 == 0 else "maximin"
        self.globals += 1
        return kind


def _grid_domain(encoding: Encoding, problem: Problem) -> list:
    """Every in-domain point of the discrete grid domain, in product order."""
    out = []
    seen = set()
    for combo in itertools.product(
            *(encoding.grids[k].values for k in encoding.knobs)):
        values = dict(zip(encoding.knobs, combo, strict=True))
        candidate = encoding.candidate(values)
        if candidate in seen:
            continue
        seen.add(candidate)
        if optimize.in_domain(problem, candidate.route, candidate.max_tran_ns):
            out.append(candidate)
    return out


def _whole_domain_pool(encoding: Encoding, problem: Problem,
                       rng: np.random.Generator, blocked: set,
                       full_domain: Sequence | None = None) -> list:
    """Unevaluated candidates drawn from the whole domain (no trust region)."""
    if full_domain is not None:
        return [c for c in full_domain if c not in blocked]
    out = []
    seen = set()
    for _ in range(8):
        for candidate in _lhs_candidates(encoding, rng, GLOBAL_SAMPLE):
            if candidate in blocked or candidate in seen:
                continue
            if not optimize.in_domain(problem, candidate.route,
                                      candidate.max_tran_ns):
                continue
            seen.add(candidate)
            out.append(candidate)
            if len(out) >= GLOBAL_SAMPLE:
                break
        if len(out) >= GLOBAL_SAMPLE:
            break
    return out


def _maximin_candidate(encoding: Encoding, problem: Problem,
                       rng: np.random.Generator, blocked: set,
                       references: Sequence,
                       full_domain: Sequence | None = None):
    """The unevaluated domain point farthest from every evaluated/pending point.

    Distance is encoded L2; ties are resolved by the seeded RNG.
    """
    if full_domain is not None:
        candidates = [c for c in full_domain if c not in blocked]
    else:
        candidates = []
        seen = set()
        for _ in range(8):
            for candidate in _lhs_candidates(encoding, rng, MAXIMIN_SAMPLE):
                if candidate in blocked or candidate in seen:
                    continue
                if not optimize.in_domain(problem, candidate.route,
                                          candidate.max_tran_ns):
                    continue
                seen.add(candidate)
                candidates.append(candidate)
                if len(candidates) >= MAXIMIN_SAMPLE:
                    break
            if len(candidates) >= MAXIMIN_SAMPLE:
                break
    if not candidates:
        return None
    unique_refs = []
    seen_refs = set()
    for item in references:
        identity = item.identity if hasattr(item, "identity") else item
        if identity in seen_refs:
            continue
        if not optimize.in_domain(problem, identity.route, identity.max_tran_ns):
            continue
        seen_refs.add(identity)
        unique_refs.append(identity)
    if not unique_refs:
        return candidates[int(rng.integers(len(candidates)))]
    X = np.array([encoding.encode(c) for c in candidates], dtype=float)
    R = np.array([encoding.encode(c) for c in unique_refs], dtype=float)
    d2 = (np.sum(X * X, axis=1)[:, None] + np.sum(R * R, axis=1)[None, :]
          - 2.0 * (X @ R.T))
    nearest = np.sqrt(np.maximum(d2, 0.0)).min(axis=1)
    best = float(nearest.max())
    tied = [i for i in range(len(candidates)) if nearest[i] >= best - 1e-12]
    if len(tied) == 1:
        return candidates[tied[0]]
    return candidates[tied[int(rng.integers(len(tied)))]]


def _global_explore_candidate(encoding: Encoding, problem: Problem, run,
                              surrogate: MetricSurrogates,
                              rng: np.random.Generator, blocked: set,
                              full_domain: Sequence | None, kind: str):
    """One global proposal: whole-domain Thompson argmin or maximin."""
    if kind == "thompson":
        pool = _whole_domain_pool(
            encoding, problem, rng, blocked, full_domain)
        if not pool:
            return None
        picked = surrogate.thompson_candidates(
            problem, pool, run.refs, 1, rng)
        return picked[0] if picked else None
    references = list(run.rows) + list(blocked)
    return _maximin_candidate(
        encoding, problem, rng, blocked, references, full_domain)


def _domain_seen(run, grids: dict[str, Grid]) -> int:
    values = {knob: frozenset(grid.values) for knob, grid in grids.items()}
    seen = 0
    for candidate in run.evaluated:
        if all((candidate.max_tran_ns if knob == "max_tran_ns"
                else getattr(candidate.route, knob)) in choices
               for knob, choices in values.items()):
            seen += 1
    return seen


class _SlotTracker:
    """Integral of active simulations for per-reporting-wave slot use."""

    def __init__(self, tech, clock):
        self.clock = clock
        self._lock = threading.Lock()
        self._client = optimize.simulation_client(tech)
        self._active = 0
        self._last = clock()
        self._integral = 0.0
        if self._client is not None and hasattr(self._client, "active_simulations"):
            self._active = int(self._client.active_simulations())
        if self._client is not None and hasattr(self._client, "add_listener"):
            self._client.add_listener(self._changed)

    def _changed(self, count: int) -> None:
        now = self.clock()
        with self._lock:
            dt = max(0.0, now - self._last)
            self._integral += self._active * dt
            self._last = now
            self._active = int(count)

    def integral_now(self) -> float:
        now = self.clock()
        with self._lock:
            return self._integral + self._active * max(0.0, now - self._last)

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "remove_listener"):
            self._client.remove_listener(self._changed)


class _AsyncBatch:
    """Slot-filling asynchronous batch search on one full pool."""

    def __init__(self, run, problem: Problem, tech, grids: dict[str, Grid],
                 start, reference, rules: dict):
        self.run = run
        self.problem = problem
        self.tech = tech
        self.grids = grids
        self.rules = rules
        self.slots = max(1, int(simulation_slots(tech, run.executor)))
        self.concurrency = max(1, min(run.schedule.jobs, self.slots))
        self.domain_size = math.prod(len(grids[k].values)
                                     for k in problem.free_knobs)
        self.encoding = Encoding(problem, tech, grids)
        self.rng = np.random.default_rng(problem_seed(problem))
        self.fallback = _domain_cursor(run, problem, grids, tech, start, rules)
        self.queue: list = []
        self.queued: set = set()
        self.inflight: dict = {}
        self.done = False
        self.incumbent = None
        self.trust = TrustRegion()
        self.surrogate = MetricSurrogates(self.encoding)
        self.explore = _ExploreMix(problem.explore_fraction)
        self.full_domain = (_grid_domain(self.encoding, problem)
                            if self.domain_size <= MAXIMIN_ENUMERATE_LIMIT
                            else None)
        self.restart_remaining = 0
        self.group_rows: list = []
        self.group_count = 0
        self.group_baseline = None
        self.groups_completed = 0
        self.finish_seq = 0
        self.reference_done = False
        self.group_started_at = run.clock()
        self.group_last_integral = 0.0
        self.tracker = _SlotTracker(tech, run.clock)
        initial = []
        ref = run.reference_identity or reference
        if ref is not None:
            initial.append(ref)
        initial.extend(optimize.seed_candidates(
            problem, tech, self.encoding.base, rules=rules))
        added = self._enqueue(initial)
        self._seed_queue = set(added)

    def _sync_weights(self) -> bool:
        """Apply a live weight change: new incumbent, reset trust region."""
        if not self.run.sync_weights():
            return False
        self.problem = self.run.problem
        self.trust = TrustRegion()
        self.restart_remaining = 0
        # Keep seed points not launched yet (weight-independent); discard
        # proposals generated under the old weights.
        self.queue = [c for c in self.queue if c in self._seed_queue]
        self.queued = set(self.queue)
        self.incumbent = optimize.best_row(
            self.problem, self.run.rows, self.run.refs)
        if self.incumbent is not None:
            probes = (pattern_core(self.problem, self.tech,
                                   self.incumbent.identity, self.grids,
                                   self.rules)
                      + edge_probes(self.problem, self.tech,
                                    self.incumbent.identity, self.grids,
                                    self.rules))
            self._priority(probes)
        self.group_baseline = self.incumbent
        self.groups_completed = 0
        return True

    def _enqueue(self, candidates: Sequence, *, front: bool = False) -> list:
        added = []
        seen = set()
        for candidate in candidates:
            if (candidate in self.run.evaluated or candidate in self.inflight
                    or candidate in self.queued or candidate in seen):
                continue
            seen.add(candidate)
            added.append(candidate)
            self.queued.add(candidate)
        if front:
            self.queue = added + self.queue
        else:
            self.queue.extend(added)
        return added

    def _priority(self, candidates: Sequence) -> None:
        """Move new-incumbent probes to the front of the proposal queue."""
        added = []
        seen = set()
        for candidate in candidates:
            if (candidate in self.run.evaluated or candidate in self.inflight
                    or candidate in seen):
                continue
            seen.add(candidate)
            if candidate in self.queued:
                self.queue = [item for item in self.queue if item != candidate]
            else:
                self.queued.add(candidate)
            added.append(candidate)
        if added:
            self.queue = added + self.queue

    def _progress(self, message: str) -> None:
        if message.startswith("wave 0:"):
            return
        if self.run.progress is not None:
            self.run.progress(message)

    def _on_row(self, row) -> None:
        if row.status == "cancelled":
            self.inflight.pop(row.identity, None)
            return
        self._sync_weights()
        self.finish_seq += 1
        row = replace(row, wave=self.run.wave + 1,
                      finish_order=self.finish_seq)
        self.inflight.pop(row.identity, None)
        self.run.evaluated[row.identity] = row
        self.run.rows.append(row)
        if (self.run.reference_identity is not None
                and row.identity == self.run.reference_identity):
            self.reference_done = True
            for metric, value in optimize.references(
                    self.problem, row,
                    all_metrics=self.run.live_weights).items():
                self.run.refs.setdefault(metric, value)
        if self.reference_done:
            self.run.fill_refs([row])
        if self.run.on_row is not None:
            self.run.on_row(row)
        if (self.run.abort_on_failure and row.status == "failed"
                and self.run.aborted_by is None
                and not (self.run.cancel is not None
                         and self.run.cancel.cancelled)):
            self.run.aborted_by = row
            if self.run.abort_token is not None:
                self.run.abort_token.cancel()
        self._finished(row)

    def _finished(self, row) -> None:
        new_best = optimize.best_row(self.problem, self.run.rows, self.run.refs)
        if new_best is not None and (
                self.incumbent is None
                or new_best.identity != self.incumbent.identity):
            self.incumbent = new_best
            probes = (pattern_core(self.problem, self.tech, new_best.identity,
                                   self.grids, self.rules)
                      + edge_probes(self.problem, self.tech, new_best.identity,
                                    self.grids, self.rules))
            self._priority(probes)
        self.group_rows.append(row)
        self.group_count += 1
        q = batch_size(self.slots, self.run.rows)
        if self.group_count >= q:
            self._close_group(q)

    def _close_group(self, q: int, *, partial: bool = False) -> None:
        group = self.group_rows
        self.group_rows = []
        self.group_count = 0
        if not group:
            return
        self.run.wave += 1
        wave_no = self.run.wave
        now = self.run.clock()
        elapsed = max(0.0, now - self.group_started_at)
        integral = self.tracker.integral_now()
        slot_integral = max(0.0, integral - self.group_last_integral)
        capacity_seconds = self.slots * elapsed
        slot_pct = (0.0 if capacity_seconds <= 0
                    else 100.0 * slot_integral / capacity_seconds)
        self.group_started_at = now
        self.group_last_integral = integral
        if not partial:
            if self.groups_completed >= 1:
                old = self.group_baseline
                old_score = (optimize.objective(self.problem, old, self.run.refs)
                             if old is not None else None)
                new = self.incumbent
                new_score = (optimize.objective(self.problem, new, self.run.refs)
                             if new is not None else None)
                improved = (
                    new is not None and new_score is not None
                    and (old is None or old_score is None
                         or improves_score(old_score, new_score)))
                self.trust.update(improved, dims=self.encoding.dim,
                                  wave_size=max(1, q))
                if (not improved
                        and self.encoding.below_grid_steps(self.trust.side)):
                    self.trust.reset()
                    self.restart_remaining = max(1, len(group))
            self.group_baseline = self.incumbent
        self.groups_completed += 1
        points_word = "point" if len(group) == 1 else "points"
        message = (f"wave {wave_no} (async): {len(group)} {points_word}, "
                   f"slots {slot_pct:.0f}% busy of {self.slots}, "
                   f"{elapsed:.1f} s")
        logger("optimize").info("%s", message)
        if self.run.progress is not None:
            self.run.progress(message)
        if self.run.on_wave is not None:
            self.run.on_wave(group)

    def _generate(self, needed: int) -> list:
        if needed <= 0:
            return []
        self._sync_weights()
        blocked = (set(self.run.evaluated) | set(self.inflight)
                   | set(self.queued))
        out = []
        if self.restart_remaining > 0:
            take = min(needed, self.restart_remaining)
            fresh = _fresh_candidates(self.run, self.encoding, self.rng, take,
                                      blocked, self.fallback)
            out.extend(fresh)
            self.restart_remaining -= len(fresh)
            if not fresh:
                self.restart_remaining = 0
            blocked.update(fresh)
            needed -= len(fresh)
        if needed > 0 and self.incumbent is None:
            fresh = _fresh_candidates(self.run, self.encoding, self.rng, needed,
                                      blocked, self.fallback)
            out.extend(fresh)
            blocked.update(fresh)
            return out
        if needed <= 0:
            return out

        incumbent = self.incumbent
        assert incumbent is not None
        self.surrogate.fit(self.problem, self.run.rows, self.run.refs,
                           incumbent.identity, list(self.inflight))
        while needed > 0:
            kind = self.explore.choose()
            chosen = None
            if kind is not None:
                chosen = self._global_pick(kind, blocked, out)
                if chosen is None:
                    # One kind can be unavailable early (no surrogate yet);
                    # try the alternate global pick before fresh sampling.
                    other = "maximin" if kind == "thompson" else "thompson"
                    chosen = self._global_pick(other, blocked, out)
            else:
                raw = _trust_region_candidates(
                    self.encoding, incumbent.identity, self.trust.side, self.rng)
                candidates = [
                    candidate for candidate in raw
                    if candidate not in blocked
                    and optimize.in_domain(self.problem, candidate.route,
                                           candidate.max_tran_ns)
                ]
                if candidates:
                    picked = self.surrogate.thompson_candidates(
                        self.problem, candidates, self.run.refs, 1, self.rng)
                    if picked:
                        chosen = picked[0]
            if chosen is not None and chosen not in blocked:
                out.append(chosen)
                blocked.add(chosen)
                needed -= 1
                continue
            fresh = _fresh_candidates(self.run, self.encoding, self.rng, 1,
                                      blocked, self.fallback)
            if not fresh:
                break
            candidate = fresh[0]
            out.append(candidate)
            blocked.add(candidate)
            needed -= 1
        return out

    def _global_pick(self, kind: str, blocked: set, out: list):
        return _global_explore_candidate(
            self.encoding, self.problem, self.run, self.surrogate, self.rng,
            blocked, self.full_domain, kind)

    def _candidates(self):
        while True:
            if self.run.stop_requested():
                self.done = True
                return
            while self.queue:
                candidate = self.queue.pop(0)
                self.queued.discard(candidate)
                if candidate in self.run.evaluated or candidate in self.inflight:
                    continue
                self.inflight[candidate] = None
                yield candidate
            if self.done:
                return
            needed = max(1, self.concurrency - len(self.inflight))
            added = self._generate(needed)
            if not added:
                self.done = True
                return
            self._enqueue(added)

    def execute(self) -> None:
        if self.run.stop_requested():
            self.tracker.close()
            return
        base_simulated, base_cached = self.run.simulated, self.run.cached
        try:
            result = optimize.run_wave(
                self.run.schedule, self._candidates(),
                cancel=self.run.run_token, solve_fn=self.run.solve_fn,
                wave=0, ledger=self.run.ledger, on_row=self._on_row,
                stop=self.run.stop_requested, on_progress=self._progress,
                executor=self.run.executor, sigma=self.run.sigma,
                stop_on_failure=self.run.abort_on_failure,
                on_flight=self.run.on_flight, on_fill=self.run.on_fill,
                on_launch=self.run.on_launch, clock=self.run.clock)
        finally:
            self.tracker.close()
        if self.group_rows:
            self._close_group(len(self.group_rows), partial=True)
        self.run.simulated = base_simulated + result.simulated
        self.run.cached = base_cached + result.cached
        self.run.slot_seconds += result.slot_seconds
        self.run.capacity_seconds += result.capacity_seconds
        if self.reference_done or self.run.refs:
            self.run.fill_refs(self.run.rows)


def _run_barrier_batch_search(run, problem: Problem, tech, grids: dict[str, Grid],
                              start, reference, rules: dict) -> None:
    """The original wave-barrier batch search (kept for benchmark comparison)."""
    slots = simulation_slots(tech, run.executor)
    domain_size = math.prod(len(grids[k].values) for k in problem.free_knobs)
    encoding = Encoding(problem, tech, grids)
    rng = np.random.default_rng(problem_seed(problem))
    q_initial = batch_size(slots, [])
    domain = None
    if domain_size <= 3 * q_initial:
        seen = set()
        domain = []
        for candidate in optimize._domain_candidates(
                problem, grids, tech, start, rules):
            if candidate not in seen:
                seen.add(candidate)
                domain.append(candidate)
        domain_size = len(domain)

    if domain is not None:
        pointer = 0
        reference_done = False
        while not run.stop_requested():
            if reference_done and pointer >= len(domain):
                break
            q = batch_size(slots, run.rows)
            wave = []
            blocked = set()
            if not reference_done and run.reference_identity is not None:
                wave.append(run.reference_identity)
                blocked.add(run.reference_identity)
                reference_done = True
            while pointer < len(domain) and len(wave) < q:
                candidate = domain[pointer]
                pointer += 1
                if candidate in run.evaluated or candidate in blocked:
                    continue
                blocked.add(candidate)
                wave.append(candidate)
            if not wave:
                break
            run.wave_run(wave, "exhaustive")
            run.sync_weights()
        return

    fallback = _domain_cursor(run, problem, grids, tech, start, rules)
    blocked = set()
    wave = []
    initial_reference = run.reference_identity or reference
    if initial_reference is not None:
        wave.append(initial_reference)
        blocked.add(initial_reference)
    if len(wave) < q_initial:
        for candidate in optimize.seed_candidates(
                problem, tech, encoding.base, rules=rules):
            if len(wave) >= q_initial:
                break
            if candidate in run.evaluated or candidate in blocked:
                continue
            blocked.add(candidate)
            wave.append(candidate)
    if len(wave) < q_initial:
        wave.extend(_fresh_candidates(run, encoding, rng,
                                      q_initial - len(wave), blocked, fallback))
    run.wave_run(wave, "seed")
    if run.stop_requested():
        return
    trust = TrustRegion()
    incumbent = optimize.best_row(problem, run.rows, run.refs)
    restart_next = False
    explore = (_ExploreMix(problem.explore_fraction)
               if problem.explore_fraction > 0 else None)
    surrogate = MetricSurrogates(encoding) if explore is not None else None
    full_domain = (_grid_domain(encoding, problem)
                   if explore is not None
                   and domain_size <= MAXIMIN_ENUMERATE_LIMIT else None)

    while not run.stop_requested():
        if _domain_seen(run, grids) >= domain_size:
            break
        if run.sync_weights():
            problem = run.problem
            incumbent = optimize.best_row(problem, run.rows, run.refs)
            trust = TrustRegion()
            restart_next = False
            continue
        q = batch_size(slots, run.rows)
        wave = []
        blocked = set(run.evaluated)
        label = "batch"
        if incumbent is None:
            wave = _fresh_candidates(run, encoding, rng, q, blocked, fallback)
            label = "sample"
            if not wave:
                break
            rows = run.wave_run(wave, label)
            if not rows:
                break
            incumbent = optimize.best_row(problem, run.rows, run.refs)
            continue

        core = pattern_core(problem, tech, incumbent.identity, grids, rules)
        for candidate in core:
            _add_candidate(candidate, wave, blocked, q, run.evaluated)
        if restart_next:
            label = "restart"
            wave.extend(_fresh_candidates(run, encoding, rng,
                                          q - len(wave), blocked, fallback))
            restart_next = False
        else:
            if len(wave) < q:
                for candidate in edge_probes(problem, tech, incumbent.identity,
                                             grids, rules):
                    _add_candidate(candidate, wave, blocked, q, run.evaluated)
            if len(wave) < q:
                if explore is None:
                    for candidate in thompson_candidates(
                            run, encoding, incumbent.identity, trust.side,
                            q - len(wave), rng, excluded=blocked):
                        _add_candidate(candidate, wave, blocked, q, run.evaluated)
                elif surrogate is not None:
                    while len(wave) < q:
                        kind = explore.choose()
                        chosen = None
                        surrogate.fit(problem, run.rows, run.refs,
                                      incumbent.identity, [])
                        if kind is not None:
                            chosen = _global_explore_candidate(
                                encoding, problem, run, surrogate, rng,
                                blocked, full_domain, kind)
                            if chosen is None:
                                other = ("maximin" if kind == "thompson"
                                         else "thompson")
                                chosen = _global_explore_candidate(
                                    encoding, problem, run, surrogate, rng,
                                    blocked, full_domain, other)
                        else:
                            raw = _trust_region_candidates(
                                encoding, incumbent.identity, trust.side, rng)
                            candidates = [
                                candidate for candidate in raw
                                if candidate not in blocked
                                and optimize.in_domain(
                                    problem, candidate.route,
                                    candidate.max_tran_ns)]
                            if candidates:
                                picked = surrogate.thompson_candidates(
                                    problem, candidates, run.refs, 1, rng)
                                if picked:
                                    chosen = picked[0]
                        if (chosen is None or chosen in blocked
                                or chosen in run.evaluated):
                            break
                        before = len(wave)
                        _add_candidate(chosen, wave, blocked, q, run.evaluated)
                        if len(wave) == before:
                            break
            if len(wave) < q:
                wave.extend(_fresh_candidates(run, encoding, rng,
                                              q - len(wave), blocked, fallback))
        if not wave:
            break
        old = incumbent
        old_score = optimize.objective(problem, old, run.refs)
        rows = run.wave_run(wave, label)
        if not rows:
            break
        if run.sync_weights():
            problem = run.problem
            incumbent = optimize.best_row(problem, run.rows, run.refs)
            trust = TrustRegion()
            restart_next = False
            continue
        new_best = optimize.best_row(problem, run.rows, run.refs)
        new_score = (optimize.objective(problem, new_best, run.refs)
                     if new_best is not None else None)
        improved = False
        if new_best is not None and new_score is not None:
            if old is None or old_score is None:
                improved = True
            else:
                improved = improves_score(old_score, new_score)
            if old is None or old_score is None or new_score < old_score:
                incumbent = new_best
        trust.update(improved, dims=encoding.dim, wave_size=q)
        if (not improved and encoding.below_grid_steps(trust.side)):
            trust.reset()
            restart_next = True

    logger("optimize").debug(
        "batch search finished with side %.4g after %d waves",
        trust.side, run.wave)


def run_batch_search(run, problem: Problem, tech, grids: dict[str, Grid],
                     start, reference, rules: dict, *,
                     variant: str = "async") -> None:
    """Run the batch search on an already constructed `_Run`.

    Small domains stay exhaustive in fixed order.  Large domains use the
    asynchronous slot-filling scheduler unless `variant="barriers"` selects the
    original wave-barrier batch for the benchmark.
    """
    if variant != "barriers":
        slots = simulation_slots(tech, run.executor)
        domain_size = math.prod(len(grids[k].values)
                                for k in problem.free_knobs)
        if domain_size > 3 * batch_size(slots, []):
            _AsyncBatch(run, problem, tech, grids, start, reference, rules).execute()
            return
    _run_barrier_batch_search(run, problem, tech, grids, start, reference, rules)


__all__ = [
    "CATEGORICAL_BATCH",
    "NUMERIC_BATCH",
    "ORDINAL",
    "Encoding",
    "MetricSurrogates",
    "MixedGP",
    "TrustRegion",
    "batch_size",
    "edge_probes",
    "expected_slots_per_point",
    "improves_score",
    "pattern_core",
    "problem_seed",
    "run_batch_search",
    "thompson_candidates",
]

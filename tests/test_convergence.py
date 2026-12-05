"""Numerical convergence: results must not depend on discretisation settings."""

import dataclasses
import math

import pytest

from longhaul.model import default_route
from longhaul.probe import simulate
from longhaul.solve import solve
from longhaul.tech import load_tech

from conftest import CONFIG

pytestmark = pytest.mark.slow

MAX_TRAN_S = 0.5e-9
REL = 5e-3


def _variant(tech, **changes):
    return dataclasses.replace(tech, cfg=dataclasses.replace(tech.cfg, **changes))


@pytest.fixture(scope="module")
def conv_tech(tmp_path_factory):
    return load_tech(CONFIG, cache_dir=tmp_path_factory.mktemp("conv_cache"))


@pytest.fixture(scope="module")
def route(conv_tech):
    r = default_route(conv_tech.cfg, conv_tech.catalog, conv_tech.stack)
    return dataclasses.replace(r, length_um=3000.0)


@pytest.fixture(scope="module")
def baseline(conv_tech, route):
    res = solve(conv_tech, route, 0.5)
    assert res.status == "met", res.status
    n = res.n_stages
    assert n >= 2
    at_n = simulate(conv_tech, route, n)
    at_nm1 = simulate(conv_tech, route, n - 1)
    # Precondition: both worst transitions are clear of the limit.
    assert abs(at_n.worst_tran_s() - MAX_TRAN_S) > 0.005 * MAX_TRAN_S
    assert abs(at_nm1.worst_tran_s() - MAX_TRAN_S) > 0.005 * MAX_TRAN_S
    assert at_n.worst_tran_s() <= MAX_TRAN_S < at_nm1.worst_tran_s()
    return n, at_n, at_nm1


@pytest.mark.parametrize("changes", [
    {"max_pi_segment_um": 25.0},
    {"tran_step_scale": 0.5},
], ids=["pi_segment_25um", "tran_step_half"])
def test_variant_matches_baseline(conv_tech, route, baseline, changes):
    n, base_n, _ = baseline
    var = _variant(conv_tech, **changes)
    v_n = simulate(var, route, n)
    v_nm1 = simulate(var, route, n - 1)
    assert not v_n.cached and not v_nm1.cached
    assert v_n.worst_tran_s() == pytest.approx(base_n.worst_tran_s(), rel=REL)
    assert v_n.delay_rise_s == pytest.approx(base_n.delay_rise_s, rel=REL)
    assert v_n.delay_fall_s == pytest.approx(base_n.delay_fall_s, rel=REL)
    # The chosen N stays N*.
    assert v_n.worst_tran_s() <= MAX_TRAN_S
    assert v_nm1.worst_tran_s() > MAX_TRAN_S


def test_pull_ohms_experiment_runs(conv_tech, route, baseline):
    n = baseline[0]
    res = simulate(_variant(conv_tech, pull_ohms=500.0), route, n)
    assert math.isfinite(res.delay_rise_s)
    assert math.isfinite(res.delay_fall_s)

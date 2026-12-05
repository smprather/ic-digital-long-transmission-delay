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
    # 3200 um, not the schematic-era 3000: the extracted cells are slower, which put
    # N*-1 at 3000 um 0.3% over the limit, inside the 0.5% clearance the baseline
    # demands. At 3200 um N* = 8 with 6% clearance on N* and 7% on N*-1.
    return dataclasses.replace(r, length_um=3200.0)


@pytest.fixture(scope="module")
def short_route(conv_tech):
    r = default_route(conv_tech.cfg, conv_tech.catalog, conv_tech.stack)
    return dataclasses.replace(r, family="inv", drive=4, length_um=50.0)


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
    assert v_n.worst_tran_s() == pytest.approx(base_n.worst_tran_s(), rel=REL, abs=0.0)
    assert v_n.delay_rise_s == pytest.approx(base_n.delay_rise_s, rel=REL, abs=0.0)
    assert v_n.delay_fall_s == pytest.approx(base_n.delay_fall_s, rel=REL, abs=0.0)
    # The chosen N stays N*.
    assert v_n.worst_tran_s() <= MAX_TRAN_S
    assert v_nm1.worst_tran_s() > MAX_TRAN_S


def test_pull_ohms_experiment_runs(conv_tech, route, baseline):
    n = baseline[0]
    res = simulate(_variant(conv_tech, pull_ohms=500.0), route, n)
    assert math.isfinite(res.delay_rise_s)
    assert math.isfinite(res.delay_fall_s)


# The short point: `inv_4` over 50 um, where a stage is only a few time constants.
# At the plan's 0.5 ns limit the smallest passing count is N=1, so N*-1 does not
# exist and the "the chosen N stays N*" precondition cannot hold. 0.06 ns puts
# N*=2 with N*=1 failing, which is the check the plan asks for. With the
# extracted (slower) cells 0.06 ns puts N*=2 within 0.03% of the limit, so the
# limit is 0.062 ns: N*=2 worst 60.0 ps (97% of the limit), N*=1 worst 71.5 ps.
SHORT_MAX_TRAN_NS = 0.062


@pytest.fixture(scope="module")
def short_baseline(conv_tech, short_route):
    limit_s = SHORT_MAX_TRAN_NS * 1e-9
    res = solve(conv_tech, short_route, SHORT_MAX_TRAN_NS)
    assert res.status == "met", res.status
    n = res.n_stages
    assert n >= 2
    at_n = simulate(conv_tech, short_route, n)
    at_nm1 = simulate(conv_tech, short_route, n - 1)
    assert abs(at_n.worst_tran_s() - limit_s) > 0.005 * limit_s
    assert abs(at_nm1.worst_tran_s() - limit_s) > 0.005 * limit_s
    assert at_n.worst_tran_s() <= limit_s < at_nm1.worst_tran_s()
    return n, at_n, at_nm1


def test_short_point_halving_the_step_matches_baseline(conv_tech, short_route, short_baseline):
    limit_s = SHORT_MAX_TRAN_NS * 1e-9
    n, base_n, _ = short_baseline
    var = _variant(conv_tech, tran_step_scale=0.5)
    v_n = simulate(var, short_route, n)
    v_nm1 = simulate(var, short_route, n - 1)
    assert not v_n.cached and not v_nm1.cached
    assert v_n.tran_step_ps == pytest.approx(base_n.tran_step_ps / 2.0)
    assert v_n.worst_tran_s() == pytest.approx(base_n.worst_tran_s(), rel=REL, abs=0.0)
    assert v_n.delay_rise_s == pytest.approx(base_n.delay_rise_s, rel=REL, abs=0.0)
    assert v_n.delay_fall_s == pytest.approx(base_n.delay_fall_s, rel=REL, abs=0.0)
    # The chosen N stays N*.
    assert v_n.worst_tran_s() <= limit_s
    assert v_nm1.worst_tran_s() > limit_s

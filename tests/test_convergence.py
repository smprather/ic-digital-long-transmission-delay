"""Numerical convergence: results must not depend on discretisation settings."""

import dataclasses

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
    from longhaul.sides import SideRoutes

    r = default_route(conv_tech.cfg, conv_tech.catalog, conv_tech.stack)
    # 3200 um, not the schematic-era 3000: the extracted cells are slower, which put
    # N*-1 at 3000 um 0.3% over the limit, inside the 0.5% clearance the baseline
    # demands. Period 12 ns: the largest total delay here is ~5.26 ns (rise at
    # N=11), so a 6 ns half-window still settles with the identical measured
    # delays/transitions as at 20 ns (verified), at ~0.65x the sim time.
    return dataclasses.replace(r, length_um=3200.0, sides=SideRoutes(period_ns=12.0))


@pytest.fixture(scope="module")
def short_route(conv_tech):
    from longhaul.sides import SideRoutes

    r = default_route(conv_tech.cfg, conv_tech.catalog, conv_tech.stack)
    # Period 2 ns: the largest total delay here is ~0.49 ns (fall at N=8), so
    # a 1 ns half-window settles with delays identical to 20 ns and worst
    # transitions within 0.15% (step-grid alignment), at ~1/8 the sim time.
    return dataclasses.replace(r, family="inv", drive=4, length_um=50.0,
                               sides=SideRoutes(period_ns=2.0))


@pytest.fixture(scope="module")
def baseline(conv_tech, route):
    # Measured with the same input ramp the solve uses (max_tran_ns=0.5):
    # at 3200 um the worst transitions read ~0.527 ns at 10 stages and
    # ~0.481 ns at 11, so the solve's N*=11 straddles the 0.5 ns limit
    # with clear margins on both sides.
    res = solve(conv_tech, route, 0.5)
    assert res.status == "met", res.status
    n = res.n_stages
    assert n >= 2
    at_n = simulate(conv_tech, route, n, max_tran_ns=0.5)
    at_nm1 = simulate(conv_tech, route, n - 1, max_tran_ns=0.5)
    # Precondition: both worst transitions are clear of the limit.
    assert abs(at_n.worst_tran_s() - MAX_TRAN_S) > 0.005 * MAX_TRAN_S
    assert abs(at_nm1.worst_tran_s() - MAX_TRAN_S) > 0.005 * MAX_TRAN_S
    assert at_n.worst_tran_s() <= MAX_TRAN_S < at_nm1.worst_tran_s()
    return n, at_n, at_nm1


@pytest.mark.parametrize("changes", [
    {"pi_per_span": 16},
    {"tran_step_scale": 0.5},
], ids=["pi_per_span_16", "tran_step_half"])
def test_variant_matches_baseline(conv_tech, route, baseline, changes):
    n, base_n, _ = baseline
    var = _variant(conv_tech, **changes)
    v_n = simulate(var, route, n, max_tran_ns=0.5)
    v_nm1 = simulate(var, route, n - 1, max_tran_ns=0.5)
    assert not v_n.cached and not v_nm1.cached
    assert v_n.worst_tran_s() == pytest.approx(base_n.worst_tran_s(), rel=REL, abs=0.0)
    assert v_n.delay_rise_s == pytest.approx(base_n.delay_rise_s, rel=REL, abs=0.0)
    assert v_n.delay_fall_s == pytest.approx(base_n.delay_fall_s, rel=REL, abs=0.0)
    # The chosen N stays N*.
    assert v_n.worst_tran_s() <= MAX_TRAN_S
    assert v_nm1.worst_tran_s() > MAX_TRAN_S


# The short point: `inv_4` over 50 um, where a stage is only a few time
# constants and the plan's 0.5 ns limit would pass at N=1 (so N*-1 would
# not exist); 0.0525 ns instead puts N*=8 over N*-1=7, measured with the
# solve's own ramp at ~51.0 ps and ~54.0 ps, both clear of the limit.
SHORT_MAX_TRAN_NS = 0.0525


@pytest.fixture(scope="module")
def short_baseline(conv_tech, short_route):
    limit_s = SHORT_MAX_TRAN_NS * 1e-9
    res = solve(conv_tech, short_route, SHORT_MAX_TRAN_NS)
    assert res.status == "met", res.status
    n = res.n_stages
    assert n >= 2
    at_n = simulate(conv_tech, short_route, n, max_tran_ns=SHORT_MAX_TRAN_NS)
    at_nm1 = simulate(conv_tech, short_route, n - 1, max_tran_ns=SHORT_MAX_TRAN_NS)
    assert abs(at_n.worst_tran_s() - limit_s) > 0.005 * limit_s
    assert abs(at_nm1.worst_tran_s() - limit_s) > 0.005 * limit_s
    assert at_n.worst_tran_s() <= limit_s < at_nm1.worst_tran_s()
    return n, at_n, at_nm1


def test_short_point_halving_the_step_matches_baseline(conv_tech, short_route, short_baseline):
    limit_s = SHORT_MAX_TRAN_NS * 1e-9
    n, base_n, _ = short_baseline
    var = _variant(conv_tech, tran_step_scale=0.5)
    v_n = simulate(var, short_route, n, max_tran_ns=SHORT_MAX_TRAN_NS)
    v_nm1 = simulate(var, short_route, n - 1, max_tran_ns=SHORT_MAX_TRAN_NS)
    assert not v_n.cached and not v_nm1.cached
    assert v_n.tran_step_ps == pytest.approx(base_n.tran_step_ps / 2.0)
    assert v_n.worst_tran_s() == pytest.approx(base_n.worst_tran_s(), rel=REL, abs=0.0)
    assert v_n.delay_rise_s == pytest.approx(base_n.delay_rise_s, rel=REL, abs=0.0)
    assert v_n.delay_fall_s == pytest.approx(base_n.delay_fall_s, rel=REL, abs=0.0)
    # The chosen N stays N*.
    assert v_n.worst_tran_s() <= limit_s
    assert v_nm1.worst_tran_s() > limit_s

"""Numerical convergence: results must not depend on discretisation settings."""

import dataclasses
import fcntl
import hashlib
import json
import os
import pickle
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import CONFIG

from longhaul.model import default_route
from longhaul.probe import simulate
from longhaul.solve import solve
from longhaul.tech import load_tech

pytestmark = pytest.mark.slow

MAX_TRAN_S = 0.5e-9
REL = 5e-3


def _variant(tech, **changes):
    return dataclasses.replace(tech, cfg=dataclasses.replace(tech.cfg, **changes))


def _simulate_pair(tech, route, n: int, max_tran_ns: float):
    """Run the two independent stage-count probes concurrently."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        at_n = pool.submit(simulate, tech, route, n, max_tran_ns=max_tran_ns)
        at_nm1 = pool.submit(simulate, tech, route, n - 1,
                             max_tran_ns=max_tran_ns)
        return at_n.result(), at_nm1.result()


def _shared_baseline(tmp_path_factory, name: str, tech, route, max_tran_ns: float,
                     build):
    """Compute a baseline once per pytest run across xdist workers.

    Workers share `tmp_path_factory.getbasetemp().parent`. The key covers the
    technology revision, route and limit; an `flock` makes one worker build
    while the others wait and read the atomically published pickle.
    """
    payload = {
        "schema": 1,
        "name": name,
        "revision": getattr(tech, "revision", None),
        "route": dataclasses.asdict(route),
        "max_tran_ns": max_tran_ns,
    }
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    basetemp = tmp_path_factory.getbasetemp()
    # xdist gives each worker <run>/popen-gwN; serial pytest uses <run> itself.
    shared = basetemp.parent if basetemp.name.startswith("popen-gw") else basetemp
    root = shared / "convergence-baselines"
    root.mkdir(parents=True, exist_ok=True)
    data = root / f"{name}-{key}.pickle"
    lock_path = root / f"{name}-{key}.lock"
    with open(lock_path, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(data, "rb") as cached:
                return pickle.load(cached)
        except (OSError, EOFError, pickle.UnpicklingError):
            pass
        result = build()
        temporary = root / f"{data.name}.{os.getpid()}.tmp"
        temporary.write_bytes(pickle.dumps(result))
        os.replace(temporary, data)
        return result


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
def baseline(conv_tech, route, tmp_path_factory):
    # Measured with the same input ramp the solve uses (max_tran_ns=0.5):
    # at 3200 um the worst transitions read ~0.527 ns at 10 stages and
    # ~0.481 ns at 11, so the solve's N*=11 straddles the 0.5 ns limit
    # with clear margins on both sides.
    def build():
        res = solve(conv_tech, route, 0.5)
        assert res.status == "met", res.status
        n = res.n_stages
        assert n >= 2
        at_n, at_nm1 = _simulate_pair(conv_tech, route, n, 0.5)
        # Precondition: both worst transitions are clear of the limit.
        assert abs(at_n.worst_tran_s() - MAX_TRAN_S) > 0.005 * MAX_TRAN_S
        assert abs(at_nm1.worst_tran_s() - MAX_TRAN_S) > 0.005 * MAX_TRAN_S
        assert at_n.worst_tran_s() <= MAX_TRAN_S < at_nm1.worst_tran_s()
        return n, at_n, at_nm1

    return _shared_baseline(tmp_path_factory, "baseline", conv_tech, route, 0.5,
                            build)


@pytest.mark.parametrize("changes", [
    {"pi_per_span": 16},
    {"tran_step_scale": 0.5},
], ids=["pi_per_span_16", "tran_step_half"])
def test_variant_matches_baseline(conv_tech, route, baseline, changes):
    n, base_n, _ = baseline
    var = _variant(conv_tech, **changes)
    v_n, v_nm1 = _simulate_pair(var, route, n, 0.5)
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
def short_baseline(conv_tech, short_route, tmp_path_factory):
    limit_s = SHORT_MAX_TRAN_NS * 1e-9

    def build():
        res = solve(conv_tech, short_route, SHORT_MAX_TRAN_NS)
        assert res.status == "met", res.status
        n = res.n_stages
        assert n >= 2
        at_n, at_nm1 = _simulate_pair(
            conv_tech, short_route, n, SHORT_MAX_TRAN_NS)
        assert abs(at_n.worst_tran_s() - limit_s) > 0.005 * limit_s
        assert abs(at_nm1.worst_tran_s() - limit_s) > 0.005 * limit_s
        assert at_n.worst_tran_s() <= limit_s < at_nm1.worst_tran_s()
        return n, at_n, at_nm1

    return _shared_baseline(tmp_path_factory, "short-baseline", conv_tech,
                            short_route, SHORT_MAX_TRAN_NS, build)


def test_short_point_halving_the_step_matches_baseline(conv_tech, short_route, short_baseline):
    limit_s = SHORT_MAX_TRAN_NS * 1e-9
    n, base_n, _ = short_baseline
    var = _variant(conv_tech, tran_step_scale=0.5)
    v_n, v_nm1 = _simulate_pair(var, short_route, n, SHORT_MAX_TRAN_NS)
    assert not v_n.cached and not v_nm1.cached
    assert v_n.tran_step_ps == pytest.approx(base_n.tran_step_ps / 2.0)
    assert v_n.worst_tran_s() == pytest.approx(base_n.worst_tran_s(), rel=REL, abs=0.0)
    assert v_n.delay_rise_s == pytest.approx(base_n.delay_rise_s, rel=REL, abs=0.0)
    assert v_n.delay_fall_s == pytest.approx(base_n.delay_fall_s, rel=REL, abs=0.0)
    # The chosen N stays N*.
    assert v_n.worst_tran_s() <= limit_s
    assert v_nm1.worst_tran_s() > limit_s

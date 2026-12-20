"""Pure tests for the running optimization rate."""

import pytest
from helpers import synthetic_route

from longhaul.gui.rate import PointRate
from longhaul.optimize import CandidateRow, point_counts


def test_point_rate_uses_the_last_window_and_stall_grows_it():
    now = [100.0]

    def clock():
        return now[0]

    rate = PointRate(clock=clock)
    assert rate.seconds_per_point() is None
    for step in range(1, 11):
        now[0] = 100.0 + 2.0 * step
        rate.add()
    # Fewer than K+1 completions: the reference is the run start.
    now[0] = 120.0
    assert rate.seconds_per_point() == pytest.approx(20.0 / 10)
    # The 11th completion shifts the window: its reference is completion 1.
    now[0] = 122.0
    rate.add()
    assert rate.seconds_per_point() == pytest.approx((122.0 - 102.0) / 10)
    # Time moves with no new completion: the stale stall climbs the rate.
    now[0] = 142.0
    assert rate.seconds_per_point() == pytest.approx((142.0 - 102.0) / 10)


def test_point_rate_custom_window_and_validation():
    now = [0.0]
    rate = PointRate(window=2, clock=lambda: now[0])
    for stamp in (1.0, 2.0, 3.0):
        now[0] = stamp
        rate.add()
    now[0] = 4.0
    # Last 2 completions are 2 and 3; the one just before is 1.
    assert rate.seconds_per_point() == pytest.approx((4.0 - 1.0) / 2)
    with pytest.raises(ValueError, match="window"):
        PointRate(window=0)


def test_cached_and_skipped_points_are_not_fresh():
    rows = [
        CandidateRow(route=synthetic_route(), status="met", simulated=0, cached=2),
        CandidateRow(route=synthetic_route(), status="met", simulated=1, cached=1),
        CandidateRow(route=synthetic_route(), status="skipped"),
    ]
    assert point_counts(rows) == (3, 1, 1)

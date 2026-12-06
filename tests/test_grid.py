import math

import pytest

from longhaul.grid import decimals, index_of, snap, spaced, value_at


def test_decimals():
    assert (decimals(0.05), decimals(0.5), decimals(10.0), decimals(100.0)) == (2, 1, 0, 0)


def test_value_at_is_exact_on_the_grid():
    assert value_at(1.0, 0.05, 2) == 1.1  # not 1.1000000000000001
    assert value_at(0.0, 0.05, 7) == 0.35
    assert index_of(1.1, 1.0, 0.05) == 2


@pytest.mark.parametrize("value, anchor, step, low, high, expected", [
    (1.12, 1.0, 0.05, 1.0, 2.0, 1.1),
    (0.5, 1.0, 0.05, 1.0, 2.0, 1.0),
    (7.0, 1.0, 0.5, 1.0, 5.0, 5.0),
    (1012.0, 0.0, 100.0, 100.0, math.inf, 1000.0),
    (20.0, 0.0, 100.0, 100.0, math.inf, 100.0),
    (0.33, 0.0, 0.05, 0.05, 2.5, 0.35),
])
def test_snap(value, anchor, step, low, high, expected):
    assert snap(value, anchor, step, low, high) == expected


def test_snap_with_no_grid_point_inside_raises():
    with pytest.raises(ValueError):
        snap(1.5, 0.0, 1.0, 1.2, 1.8)


@pytest.mark.parametrize("first, last, count, expected", [
    (0, 10, 3, [0, 5, 10]), (0, 9, 4, [0, 3, 6, 9]), (0, 3, 10, [0, 1, 2, 3]),
    (2, 2, 5, [2]), (10, 200, 2, [10, 200]), (4, 9, 1, [4]),
])
def test_spaced(first, last, count, expected):
    assert spaced(first, last, count) == expected


def test_spaced_needs_a_positive_count():
    with pytest.raises(ValueError):
        spaced(0, 10, 0)

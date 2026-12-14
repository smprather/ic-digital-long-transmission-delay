"""Unit tests for the Optimize table's column-filter predicate (no Qt events)."""

from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from longhaul.gui.optimize_tab import _column_specs
from longhaul.gui.table_filter import (
    Excluded,
    Range,
    data_range,
    is_discrete,
    passes,
    summary,
    values_with_counts,
)


@dataclass(frozen=True)
class Col:
    header: str
    text: Callable[[Any], str]
    plot: Callable[[Any], float | None] | None = None
    discrete: bool = False


def _measurement_columns():
    return {column.header: column for column in _column_specs(None)}


def _view(**attrs):
    return SimpleNamespace(**attrs)


def test_an_excluded_value_hides_its_rows():
    column = Col("Layer", lambda v: v.layer)
    columns = {"Layer": column}
    views = [_view(layer="Metal3"), _view(layer="Metal4")]
    filters = {"Layer": Excluded(frozenset({"Metal4"}))}
    assert passes(views[0], filters, columns)
    assert not passes(views[1], filters, columns)


def test_a_value_never_seen_passes_a_discrete_filter():
    column = Col("Layer", lambda v: v.layer)
    filters = {"Layer": Excluded(frozenset({"Metal4"}))}
    assert passes(_view(layer="Metal5"), filters, {"Layer": column})


def test_a_range_is_inclusive_and_in_display_units():
    columns = _measurement_columns()
    energy = _view(energy_cycle_j=1.0e-12)
    limit = {"Energy (pJ)": Range(lo=1.0, hi=2.0)}
    assert passes(energy, limit, columns)
    assert passes(_view(energy_cycle_j=2.0e-12), limit, columns)
    assert not passes(_view(energy_cycle_j=2.0001e-12), limit, columns)
    assert passes(energy, {"Energy (pJ)": Range(lo=1.0, hi=1.0)}, columns)
    late = _view(delay_late_s=1.5e-9)
    assert passes(late, {"Late variation delay (ps)": Range(lo=1500.0, hi=1500.0)}, columns)
    assert not passes(
        _view(delay_late_s=1.499e-9),
        {"Late variation delay (ps)": Range(lo=1500.0, hi=1500.0)}, columns)


def test_a_one_sided_range():
    columns = _measurement_columns()
    low = {"Energy (pJ)": Range(lo=1.0)}
    assert passes(_view(energy_cycle_j=1.0e-12), low, columns)
    assert not passes(_view(energy_cycle_j=0.5e-12), low, columns)
    high = {"Energy (pJ)": Range(hi=2.0)}
    assert passes(_view(energy_cycle_j=0.5e-12), high, columns)
    assert not passes(_view(energy_cycle_j=2.5e-12), high, columns)


def test_a_missing_value_fails_a_range_unless_kept():
    columns = _measurement_columns()
    missing = _view(energy_cycle_j=None)
    assert not passes(missing, {"Energy (pJ)": Range(lo=1.0, hi=2.0)}, columns)
    assert passes(missing, {"Energy (pJ)": Range(lo=1.0, hi=2.0, keep_missing=True)}, columns)
    assert passes(missing, {"Energy (pJ)": Range(lo=1.0, keep_missing=True)}, columns)
    assert not passes(missing, {"Energy (pJ)": Range(lo=1.0)}, columns)


def test_filters_combine_with_and():
    columns = {
        "Layer": Col("Layer", lambda v: v.layer),
        **_measurement_columns(),
    }
    view = _view(layer="Metal3", energy_cycle_j=1.5e-12)
    both = {"Layer": Excluded(frozenset({"Metal4"})), "Energy (pJ)": Range(0.0, 2.0)}
    assert passes(view, both, columns)
    assert not passes(_view(layer="Metal4", energy_cycle_j=1.5e-12), both, columns)
    assert not passes(_view(layer="Metal3", energy_cycle_j=3.0e-12), both, columns)


def test_skip_ignores_the_named_column():
    columns = {
        "Layer": Col("Layer", lambda v: v.layer),
        **_measurement_columns(),
    }
    view = _view(layer="Metal4", energy_cycle_j=1.5e-12)
    filters = {"Layer": Excluded(frozenset({"Metal4"})), "Energy (pJ)": Range(0.0, 2.0)}
    assert not passes(view, filters, columns)
    assert passes(view, filters, columns, skip="Layer")
    assert not passes(_view(layer="Metal4", energy_cycle_j=3.0e-12), filters, columns,
                      skip="Layer")


def test_values_sort_numerically_for_counts():
    columns = _measurement_columns()
    stages = columns["Stages"]
    views = [_view(n_stages=n) for n in (2, 10, 3, 10)]
    assert values_with_counts(views, stages) == [("2", 1), ("3", 1), ("10", 2)]
    layer = Col("Layer", lambda v: v.layer)
    layers = [_view(layer=name) for name in ("Metal4", "Metal10", "Metal3", "Metal3")]
    assert values_with_counts(layers, layer) == [
        ("Metal10", 1), ("Metal3", 2), ("Metal4", 1)]


def test_summary_names_the_headers_in_table_order():
    filters = {
        "Energy (pJ)": Range(lo=1.0),
        "Layer": Excluded(frozenset({"Metal4"})),
    }
    order = ["Stages", "Layer", "Energy (pJ)"]
    assert summary(filters, order) == "2 filters (Layer, Energy (pJ))"
    assert summary({"Layer": filters["Layer"]}, order) == "1 filter (Layer)"
    assert summary({}, order) == "0 filters"


def test_data_range_ignores_missing_values():
    columns = _measurement_columns()
    energy = columns["Energy (pJ)"]
    views = [_view(energy_cycle_j=2.0e-12), _view(energy_cycle_j=None),
             _view(energy_cycle_j=0.5e-12)]
    assert data_range(views, energy) == (0.5, 2.0)
    assert data_range([_view(energy_cycle_j=None)], energy) is None
    assert data_range(views, Col("Layer", lambda v: v.layer)) is None


def test_drive_and_stages_are_discrete_and_measurements_are_not():
    from longhaul.optimize_spec import Problem

    problem = Problem(name="p", locked={},
                      free={"vth": "all", "drive": (1, 2), "layer": "all"},
                      weights={"delay": 1.0}, max_tran_ns=0.5, jobs=None,
                      budget_sims=10, tol=0.1, restarts=1)
    columns = {column.header: column for column in _column_specs(problem)}
    assert is_discrete(columns["Drive"]) and columns["Drive"].discrete
    assert is_discrete(columns["Stages"]) and columns["Stages"].discrete
    assert is_discrete(columns["Routing layer"]) and is_discrete(columns["Vth"])
    assert not is_discrete(columns["Energy (pJ)"])
    assert not is_discrete(columns["Width (× min)"]) if "Width (× min)" in columns \
        else True


def test_an_empty_value_comes_last_and_keeps_the_numeric_order():
    stages = Col("Stages", lambda v: v.text, discrete=True)
    views = [SimpleNamespace(text=t) for t in ("2", "10", "", "3", "", "10")]
    assert values_with_counts(views, stages) == [("2", 1), ("3", 1), ("10", 2), ("", 2)]


def test_a_kept_value_is_listed_with_no_rows():
    layer = Col("Layer", lambda v: v.text)
    views = [SimpleNamespace(text="Metal2")]
    assert values_with_counts(views, layer, keep={"Metal1"}) == [
        ("Metal1", 0), ("Metal2", 1)]


def test_a_non_finite_value_counts_as_missing():
    energy = Col("Energy (pJ)", lambda v: "", lambda v: v.value)
    columns = {"Energy (pJ)": energy}
    nan = SimpleNamespace(value=float("nan"))
    assert not passes(nan, {"Energy (pJ)": Range(lo=0.0)}, columns)
    assert passes(nan, {"Energy (pJ)": Range(lo=0.0, keep_missing=True)}, columns)

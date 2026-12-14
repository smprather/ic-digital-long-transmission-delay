"""Pure column-filter predicate for the Optimize results table.

No Qt here: the tab builds `ColumnFilter` values, folds them into the scored
view, and the popups read the same column text and plot values the table and
scatter already use.
"""

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Excluded:
    """A discrete column filter: the values to hide, as the column's text."""

    values: frozenset[str]


@dataclass(frozen=True)
class Range:
    """A continuous filter in the column's display unit (its plot value)."""

    lo: float | None = None
    hi: float | None = None
    keep_missing: bool = False


ColumnFilter = Excluded | Range


class FilterColumn(Protocol):
    """What a table column provides for filtering."""

    @property
    def header(self) -> str: ...

    @property
    def text(self) -> Callable[..., str]: ...

    @property
    def plot(self) -> Callable[..., float | None] | None: ...

    @property
    def discrete(self) -> bool: ...


def is_discrete(column: FilterColumn) -> bool:
    """Whether a column is filtered by value text (discrete) rather than range."""
    return column.discrete or column.plot is None


def passes(view, filters: Mapping[str, ColumnFilter],
           columns: Mapping[str, FilterColumn], *, skip: str | None = None) -> bool:
    """Whether `view` passes every column filter except `skip` (that column's own)."""
    for header, column_filter in filters.items():
        if header == skip:
            continue
        column = columns.get(header)
        if column is None:
            continue
        if isinstance(column_filter, Excluded):
            if column.text(view) in column_filter.values:
                return False
            continue
        value = None if column.plot is None else column.plot(view)
        if value is None or not math.isfinite(value):
            if not column_filter.keep_missing:
                return False
            continue
        if column_filter.lo is not None and value < column_filter.lo:
            return False
        if column_filter.hi is not None and value > column_filter.hi:
            return False
    return True


def values_with_counts(views, column: FilterColumn,
                       keep: Iterable[str] = ()) -> list[tuple[str, int]]:
    """The distinct value texts and their row counts, sorted for the checklist.

    Sorted numerically when every text parses as a number, alphabetically
    otherwise; an empty text (a failed row's missing value) comes last. Each
    text in `keep` is listed even with no row (count 0), so a value another
    filter hides stays in the list and keeps its own exclusion.
    """
    counts: dict[str, int] = {text: 0 for text in keep}
    for view in views:
        text = column.text(view)
        counts[text] = counts.get(text, 0) + 1
    present = [(text, count) for text, count in counts.items() if text != ""]
    empty = [("", counts[""])] if "" in counts else []
    try:
        numbers = {text: float(text) for text, _count in present}
    except ValueError:
        return sorted(present) + empty
    return sorted(present, key=lambda item: (numbers[item[0]], item[0])) + empty


def data_range(views, column: FilterColumn) -> tuple[float, float] | None:
    """(min, max) of the column's plot values over `views`, ignoring missing ones."""
    if column.plot is None:
        return None
    known = []
    for view in views:
        value = column.plot(view)
        if value is not None and math.isfinite(value):
            known.append(value)
    if not known:
        return None
    return (min(known), max(known))


def summary(filters: Mapping[str, ColumnFilter], order: Sequence[str]) -> str:
    """`2 filters (Layer, Energy (pJ))` with the headers in table order."""
    names = [header for header in order if header in filters]
    names += [header for header in filters if header not in order]
    count = len(names)
    if count == 0:
        return "0 filters"
    noun = "filter" if count == 1 else "filters"
    return f"{count} {noun} ({', '.join(names)})"

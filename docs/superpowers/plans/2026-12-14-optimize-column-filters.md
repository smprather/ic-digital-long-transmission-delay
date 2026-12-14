# Optimize Column Filters Implementation Plan (#21)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Per-column filters on the Optimize results table. While any is active, the ranks, the bold Pareto rows, the best design (summary, scatter star, Apply best) and the scatter cover only the matching candidates.

**Architecture:**
- **The predicate:** a pure module, `src/longhaul/gui/table_filter.py`, with no Qt. It holds the filter types and the check of one view against them.
- **The rebuild:** `OptimizeTab._refresh` builds a *pool*: the rows that pass the column filters. It re-scores that pool with the run's own `refs`, through `scored_view(problem, pool_rows, refs)`, so the Pareto flags are recomputed over the pool and every score stays the same. Ranks, Pareto, best and counts come from the pool's view. The Show combo then picks which pool rows the table and scatter list, exactly as today.
- **The UI:** a header subclass draws a funnel per filterable column and opens a popup when the funnel is clicked. A click anywhere else on a header still sorts.

**Tech Stack:** PyQt6, pytest-qt (offscreen), ty.

**Spec:** `docs/superpowers/specs/2026-12-14-optimize-column-filters-design.md`; GitHub issue #21.

## Global Constraints

- Indent with spaces only, never tabs.
- Run Python with `uv run`.
- `uv run ty check` must show no new findings against HEAD.
- **Scores never change** under a filter. `refs` is always the run's own (`self._refs`).
- **The search is untouched:** `optimize.py`'s search, `result.best` and the CLI's run directory do not change. Filters are view state only, never written to `optimize.toml`.
- **The Show combo** (Feasible / Failed / All) keeps its meaning. It selects which pool rows are *listed and plotted*; it does not change ranks, Pareto or best. Ranks today ignore Show, and keep doing so.
- **Copy, from the spec:**
  - the button is `Remove Filters`;
  - the Apply best button reads `Apply best shown` while at least one column filter is active, and `Apply best` otherwise;
  - the status line reads `showing {listed} of {total} · {n} filter(s) ({Header, Header})`, or `{total} candidates` with no column filter.
- Leave `optimize.toml` and `.commandcode/` alone. Do not commit.

## Review Focus

1. **A live run:** rows arrive while filters are on. A value that first appears mid-run passes a discrete filter by default, because the filter stores *excluded* values. Filters survive every refresh.
2. **The run's winner filtered out:** the summary says so. The star and Apply best go to the pool's best, and Apply best applies exactly that design.
3. **A new run or a loaded problem changes the columns:** filters on headers that no longer exist are dropped; the others stay.
4. **A range on a column where a row has no value** (n/a): the row fails the filter unless `keep_missing` is set.
5. **Sorting:** a header click outside the funnel still sorts, both while a run is live (Qt sorting off) and after it (Qt sorting on). A funnel click never sorts.

---

### Task 1: `table_filter`, the predicate

**Files:**
- Create: `src/longhaul/gui/table_filter.py`
- Modify: `src/longhaul/gui/optimize_tab.py`. Add `discrete: bool = False` to `_Column`, and set it True for Drive and Stages. Columns with no `plot` (Vth, Family, Layer) are discrete too.
- Test: `tests/test_table_filter.py`

**Interfaces:**
- Produces:
```python
@dataclass(frozen=True)
class Excluded:            # a discrete column: the values to hide, as the column's text
    values: frozenset[str]

@dataclass(frozen=True)
class Range:               # a continuous column, in the column's display unit (its `plot` value)
    lo: float | None = None
    hi: float | None = None
    keep_missing: bool = False

ColumnFilter = Excluded | Range

class FilterColumn(Protocol):     # what _Column already provides
    header: str
    text: Callable[[Any], str]
    plot: Callable[[Any], float | None] | None
    discrete: bool

def is_discrete(column: FilterColumn) -> bool:        # column.discrete or column.plot is None
def passes(view, filters: Mapping[str, ColumnFilter],
           columns: Mapping[str, FilterColumn], *, skip: str | None = None) -> bool
def values_with_counts(views, column: FilterColumn) -> list[tuple[str, int]]   # sorted: numerically when every text parses as a number, else alphabetically
def data_range(views, column: FilterColumn) -> tuple[float, float] | None
def summary(filters: Mapping[str, ColumnFilter], order: Sequence[str]) -> str  # "2 filters (Layer, Energy (pJ))"; the headers in table order
```
- `Range` is inclusive at both ends.
- An `Excluded` with an empty set, or a `Range` with neither bound, is not a filter: the tab drops it.
- `passes(..., skip=header)` ignores that column's own filter, so a popup can list the values the *other* filters leave.

**Tests:**
- `test_an_excluded_value_hides_its_rows`.
- `test_a_value_never_seen_passes_a_discrete_filter`.
- `test_a_range_is_inclusive_and_in_display_units`: Energy in pJ, Late variation delay in ps.
- `test_a_one_sided_range`.
- `test_a_missing_value_fails_a_range_unless_kept`.
- `test_filters_combine_with_and`.
- `test_skip_ignores_the_named_column`.
- `test_values_sort_numerically_for_counts`: Stages 2, 10, 3 sort as 2, 3, 10.
- `test_summary_names_the_headers_in_table_order`.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 2: The tab's filter state, the pool, and every indicator

**Files:** `src/longhaul/gui/optimize_tab.py`, and `tests/test_gui_optimize.py`.

**Interfaces:**
- Produces, as public `OptimizeTab` API (the tests drive these):
  - `set_column_filter(header: str, column_filter: ColumnFilter | None) -> None`, where `None` clears that column;
  - `column_filters() -> dict[str, ColumnFilter]`;
  - `remove_filters() -> None`;
  - `self.remove_filters_button`, a `QPushButton("Remove Filters")` placed right after `filter_combo` in `result_actions`;
  - `self.filter_status`, a `QLabel` under the table.

**Behaviour:**
- **`_refresh`:**
  1. `all_views = scored_view(problem, self.rows, refs)`, kept as `self.all_views`.
  2. `pool = [v.row for v in all_views if passes(v, filters, columns)]`.
  3. `self.views = scored_view(problem, pool, refs)`.
  4. `_fill_table` and `_draw` keep taking `self.views`. Their Show filtering (`_filtered`) stays.
- **Rank** (`_fill_table`) already ranks the views it is given, so it now ranks the pool.
- **Best:**
  - The new `self.shown_best` is `best_of(self.views)`.
  - The star is `self.shown_best`, used where `_draw` uses `find_view(views, self.result.best)` today.
  - `_show_summary`, with a column filter active, reads `best of {len(pool)} matching the filters: <the same design text>`, and appends ` · the run's winner, <layer family_drive w=…>, is filtered out` when `result.best` is not in the pool. Without filters the text is unchanged.
  - `apply_best` applies `self.shown_best.row`. The button is enabled iff `self.shown_best` is not None, and its label follows Global Constraints.
- **The "N rejected" count** in the summary covers the pool.
- **The scatter** refits on every filter change. Use the same reset an axis change uses (find it in `ScatterView`). A colour or size change keeps the user's zoom, as today.
- **`remove_filters_button`** is enabled iff `column_filters()` is non-empty. It clears every column filter and leaves `filter_combo` as it is.
- **`filter_status`:** `listed` is the number of table rows; `total` is `len(self.rows)`.
- **Columns change** (`set_problem` / a new run): drop filters whose header is not in the new `_column_specs`.

**Tests**, with the existing `fake_search` / `a_row` helpers:
- `test_a_column_filter_hides_rows_and_reranks`: ranks run 1..k over the matching eligible rows.
- `test_a_design_joins_the_front_when_its_dominator_is_filtered_out`: it becomes bold.
- `test_scores_do_not_change_under_a_filter`.
- `test_the_scatter_draws_only_matching_rows`: `tab.plotted()`, the front indices, and the colour key's range spanning only the plotted values.
- `test_the_star_and_apply_best_follow_the_pool_best`: Review Focus 2. Covers the summary text, the button label and the applied route.
- `test_remove_filters_is_grey_without_filters_and_restores_everything`: the button is disabled, then enabled, then clicked. The table text, ranks and bold rows equal the unfiltered state, and `filter_combo` is unchanged.
- `test_the_status_line_counts_rows_and_names_filters`.
- `test_filters_survive_a_live_refresh_and_new_values_show`: Review Focus 1.
- `test_filters_on_vanished_columns_are_dropped`: Review Focus 3.
- `test_a_hidden_selection_is_cleared`: Apply selected becomes disabled, and the ring goes.
- `test_show_failed_lists_failures_without_changing_the_best`: the Show combo keeps its meaning.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 3: The funnel header and the popups

**Files:**
- Create: `src/longhaul/gui/filter_popup.py`, with the header and the two popup widgets.
- Modify: `optimize_tab.py`, to install the header on `self.results`.
- Test: `tests/test_gui_optimize.py`.

**Interfaces:**
- **`FilterHeader(QHeaderView)`:**
  - Signal `funnelClicked(int section, QPoint global_pos)`.
  - `set_filterable(sections: set[int])` and `set_active(sections: set[int])`.
  - It paints a small funnel at the right edge of each filterable section: faint when idle, solid with the palette's highlight colour when active.
  - A press inside the funnel's rect emits `funnelClicked` and is consumed. Any other press goes to `super()`, so sorting works.
  - Rank (section 0) is never filterable.
- **`DiscretePopup(QFrame)`, a `Qt.WindowType.Popup`:**
  - A checklist of `values_with_counts` from the rows passing the *other* filters, each labelled `value (count)`.
  - All, None and Invert links; Clear and Apply buttons.
  - Apply emits `Excluded(unchecked)`, or `None` when nothing is unchecked. Clear emits `None`.
- **`RangePopup(QFrame)`, a `Qt.WindowType.Popup`:**
  - `min` and `max` fields, parsed with `parse_number` / `locale_number` (blank means unbounded), plus `shown: lo .. hi <unit>` from `data_range`.
  - A "keep rows with no value" checkbox; Clear and Apply.
  - A field that does not parse shows its error under the fields and does not apply.
- **The tab** connects `funnelClicked` to opening the right popup for that column. The popup's result goes to `set_column_filter`, which also calls `set_active`.

**Tests:**
- `test_a_funnel_click_opens_a_popup_and_does_not_sort`: click at the funnel's rect with `qtbot.mouseClick` on the header viewport. A popup opens, and the sort indicator is unchanged.
- `test_a_header_click_outside_the_funnel_still_sorts`: both while live and after the run (Review Focus 5).
- `test_the_discrete_popup_applies_the_unchecked_values`.
- `test_the_range_popup_parses_locale_numbers_and_rejects_bad_text`.
- `test_an_active_column_shows_a_solid_funnel`: `FilterHeader`'s active set.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 4: README and the full suite

- **README:** in the Optimize GUI section, a short paragraph on the funnels, what follows a filter (ranks, front, best, scatter; scores never change), Remove Filters and the status line.
- **Full suite:** `uv run python -m pytest -q`. Then the ty comparison against HEAD.
- **Report:** `/tmp/claude-1000/s/493897740780/scratchpad/muse/filters-report.md`. Include an offscreen screenshot of the tab with two filters active: write it with the README screenshot script's approach, `~/.cache/longhaul/research/readme-shots/readme_shots.py`, to `/tmp/claude-1000/s/493897740780/scratchpad/muse/filters.png`, so I can look at it.

# Optimize results: column filters

## Intent

An optimizer run leaves hundreds of candidates in the Optimize tab's results table. The user wants to narrow them by column and see every indicator follow the narrowed set:
- the ranks;
- the Pareto marks;
- the best design;
- the scatter plot.

Then "the best Metal5 design under 1 pJ" is one filter away, instead of a hunt through a sorted table.

User request (2026-12-14): "add column filter capability to the optimize tables. when filtered, all result indicators (rankings, scatter plot) should update accordingly."

## Today

`OptimizeTab` (`src/longhaul/gui/optimize_tab.py`):
- **Table:** one results table, `self.results`. Its columns are Rank, the free knobs (Vth, Family, Drive, Layer, Width, Limit), then Stages and the measurements (Base delay, Late variation delay, Window, Sigma early/late, Delay/length, Energy, Area, Objective). They are built by `_column_specs`.
- **Show filter:** a combo (Feasible / Failed / All) narrows the rows, through `_filtered`.
- **Rank:** numbers the eligible scored candidates of *all* views by score.
- **Pareto:** bold rows; the flag is computed by `scored_view` over all eligible rows.
- **Scatter:** draws the Show-filtered feasible rows. Its 2-D front is computed over the plotted points. The star marks the run's winner (`result.best`), and the colour and size scales span the plotted points.
- **Summary line:** names the run's winner, with a "N rejected" count over all rows.

## Goals

- **The filter:** filter any data column. Rows match when they pass every column filter *and* the Show filter (AND).
- **Ranks:** recomputed over the eligible rows that pass, so the best of them is rank 1.
- **Pareto marks:** recomputed over the eligible rows that pass. A design whose dominator was filtered out joins the front.
- **Scatter:** only matching rows. Its front, colour scale, size scale and autoscaled view follow them.
- **Best:** the best design among the matching rows. It drives the scatter star, the summary line and **Apply best**.
- **Visibility:** you can always tell a filter is on, and on which columns, and clear one or all in one click.

## Non-goals

- **Scores never change.** A candidate's objective stays normalised by the reference design, never by the shown set, so its value stays comparable across filters.
- **The search is not changed:** not what it evaluates, not `result.best`, not what the CLI writes to the run directory. Filters are a view.
- **No Sweep tab filters** in this issue.
- **Filters are not saved** in the problem file (`optimize.toml`).

## Anti-goals

- A filter that silently changes what **Apply best** applies. Its label must say when it means the best *shown* design.
- A live run that resets the filters on every refresh.

## Design

### Opening a filter

Every column header but Rank gets a small funnel button. It is drawn faint when idle and solid when that column is filtered. Clicking it opens a popup under the header:

```
 Layer ▾(funnel)                     Energy (pJ) ▾(funnel)
 ┌─────────────────────────┐        ┌──────────────────────────────┐
 │ [x] Metal3        (112) │        │ min [        ]  max [ 1.0  ] │
 │ [ ] Metal4         (97) │        │ shown: 0.21 .. 3.7 pJ        │
 │ [x] Metal5        (203) │        │ [ ] keep rows with no value  │
 │ All · None · Invert     │        │ Clear            Apply       │
 │ Clear            Apply  │        └──────────────────────────────┘
 └─────────────────────────┘
```

### Column kinds

- **Discrete columns:** the categorical knobs (Vth, Family, Layer) and the counts (Drive, Stages). The popup is a checklist of the values present, each with its row count.
  - The filter stores the **excluded** values, so a value that first appears later in a live run shows by default.
- **Continuous columns:** Width, Limit and every measurement. The popup has an inclusive `min` and `max`, either one optional, entered in the column's display unit. It also shows the data range of the rows that pass the other filters.
  - A row with no value (n/a) fails an active range, unless "keep rows with no value" is ticked.

### Rank and the Show filter

**Rank** has no filter: it is an output of the filtering. The Show combo stays as it is, and the column filters combine with it.

### Removing filters, and the status line

A **Remove Filters** button goes in the button row under the results, right after the Show combo:

```
Show: [Feasible ▾]  [Remove Filters]          [Apply selected]  [Apply best shown]
```

- It clears every column filter at once.
- It is grayed out when no column filter is active.
- It leaves the Show combo alone, which is a visible control of its own.
- A popup's own **Clear** removes just that column's filter.

The status line under the table reads `showing 37 of 412 · 2 filters (Layer, Energy)`. With no filter it reads `412 candidates`.

### What follows the filters

All of these read one filtered view, built once per refresh:
`shown_rows → scored_view(problem, shown_rows, refs)`.

- **Pareto:** recomputed by that `scored_view` call over the shown rows; the scores are the same as before, because `refs` is the run's own.
- **Rank:** numbers that view's eligible rows.
- **Best:** `best_of(that view)`. It drives:
  - the scatter star;
  - the summary line, as `best of 37 shown: … (the run's winner, …, is filtered out)` when they differ;
  - **Apply best**, relabelled `Apply best shown` while a filter is active.
- **Scatter:** the shown feasible rows. Its user zoom is dropped on a filter change (as on an axis change), so the view refits.
- **Summary counts:** the "N rejected" count covers the shown rows.
- **Selection:** a selected row that a filter hides is deselected, and its scatter ring goes with it.

### Lifetime

- **A live run:** the filters apply to rows as they arrive.
- **A new run or a loaded problem:** filters stay for the columns that still exist, and are dropped for columns that went away (a knob locked since).
- **A session:** filters last for the tab's life and are not persisted.

### Code shape

- **A pure module, `src/longhaul/gui/table_filter.py`:** no Qt in the predicate logic.
  - `ColumnFilter` is either `Excluded(values: frozenset[str])` or `Range(lo: float | None, hi: float | None, keep_missing: bool)`.
  - `passes(view, filters, columns) -> bool`.
  - It reads the same `_Column.text` (discrete) and `_Column.plot` (continuous, display units) the table and the scatter already use, so a filter matches what the user reads.
- **The popup and header button:** a header subclass, or a header-button overlay, plus a popup widget, living in `optimize_tab.py` or a small `gui/filter_popup.py`. Clicking a header to sort keeps working: only the funnel area opens the popup.
- **`_refresh`:** builds `all_views` (for counts and the funnel popups' value lists), then `shown = [rows passing the Show and column filters]`, then `views = scored_view(problem, shown, refs)`. `_fill_table` and `_draw` take `views`. `_filtered` folds into the new predicate.

## Tests

- **`table_filter` unit tests:**
  - an excluded value;
  - a newly appearing value shown by default;
  - a range in display units (pJ, ps);
  - one-sided ranges;
  - an n/a value with and without "keep";
  - AND across columns.
- **GUI tests (offscreen):** set filters through the tab's API and check:
  - the visible rows;
  - ranks 1..k over the shown eligible rows;
  - bold Pareto rows recomputed, including a design whose dominator was filtered out becoming bold;
  - the scatter's points, front, star and colour-scale range;
  - the summary and Apply best label and target;
  - the status line text;
  - **Remove Filters** is disabled with no column filter, enabled with one, and a click restores the unfiltered state exactly, with the Show combo unchanged;
  - a selected row that gets filtered out is deselected;
  - filters survive a live refresh, and a value that first appears mid-run is shown.
- **Sorting:** a header click still sorts. A funnel click does not.

## Left to the builder

- The funnel's drawing and the popup's exact layout.
- How the popup's number fields parse locale input: reuse `parse_number` / `locale_number`.

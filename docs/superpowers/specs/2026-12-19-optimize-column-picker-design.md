# Optimize results table: column picker (design)

## Intent

The user wants the standard way to choose and order the Optimize results
table's columns: "a vertical checkmark list with draggable handles ... not
looking to reinvent the wheel." Then: "add it to the config.toml gui
interface. that way we have the same apply, and save to config buttons
already there."

## Decisions (user)

- The picker is a page of the existing **Configure config.toml** dialog
  (Tools menu), so it gets that dialog's **Reset / Apply / Save to
  config.toml / Close** for free. The layout is stored in `config.toml`.
- A checkable, drag-to-reorder list of the columns.
- **Rank is not in the list**: it is the frozen overlay column, always first
  and always shown.

## Decisions (mine)

- **Config keys**, a new optional section:
  ```toml
  [gui]
  optimize_column_order = ["family", "drive", "layer", "n_stages", ...]
  optimize_hidden_columns = ["sigma_early", "sigma_late"]
  ```
  Values are stable column ids, not header text (header text carries display
  units, which change). Absent keys mean the default order, all shown. An id
  this longhaul doesn't know is ignored with one log warning (a column renamed
  or removed in a later version must not block a launch); `check --update`
  drops unknown ids. Ids missing from the order go where the default order
  puts them: right after their nearest preceding default-order column.
- **Not part of any cache identity**: the `[gui]` keys never enter
  `run_settings`, the technology revision or the probe key (a test proves
  it). Reordering columns never costs a cache miss.
- **The page lists every column the table can have**, knob columns included,
  even when the current run doesn't search that knob. A column present
  in the table follows the list; others wait in place.
- **A Columns… button** on the Optimize tab (after Remove filters) opens the
  dialog on this page.
- **Header shortcuts:** drag a header section to move a column, and
  right-click the header for a checkable column menu. They change the
  in-memory config exactly as Apply does, and the open dialog page refreshes
  from it. Save to config.toml persists them. Rank can't be dragged and
  nothing can be dropped in front of it; at least one non-Rank column stays
  shown.
- **Hiding affects only the table.** The scatter's X/Y/Color/Size/Symbol
  still list every column; a filter on a hidden column keeps applying (the
  status line under the table names active filters); if the sort column is
  hidden the table sorts by Rank.
- The layout lives in the config only (no separate preference file, nothing
  extra in the resume state): an applied-but-unsaved layout lasts for the
  session, like every other Apply in that dialog.

## Non-goals

Pickers for other tables; hiding columns from the scatter.

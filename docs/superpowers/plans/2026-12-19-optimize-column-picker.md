# Optimize column picker Implementation Plan

**Goal:** choose, hide and reorder the Optimize results table's columns from a page of the Configure config.toml dialog (plus header drag and a header right-click menu), stored in `config.toml` `[gui]`.

**Spec:** `docs/superpowers/specs/2026-12-19-optimize-column-picker-design.md` (binding).

## Global Constraints

- `uv run` only; spaces only; ruff clean on touched lines; `uv run ty check` stays at 637 diagnostics or fewer.
- No modal dialogs in tests. New GUI tests go in `tests/test_gui_columns.py`; config tests next to the existing ones in `tests/test_config.py` / `tests/test_config_update.py`.
- Runs never write the config: only Save to config.toml and `check --update` do.
- No commits; the reviewer commits.

## Review Focus

1. Changing `[gui]` keys leaves `run_settings(tech)`, the technology revision and `probe_key` unchanged.
2. A rebuild with a different set of knob columns keeps the configured order and hidden set for the columns that remain.
3. Sorting by a column, then hiding it: the table falls back to Rank, with no crash and no blank table.
4. Header drag can't move Rank or drop before it; the Rank overlay stays aligned after moves and hides.
5. Saving the page into a config that has no `[gui]` section adds one, keeps comments, and the file still loads; an unknown id in the file only warns.

---

### Task 1: Config keys and column ids

**Files:** `src/longhaul/config.py` (schema, `Config` fields `optimize_column_order: tuple[str, ...] = ()`, `optimize_hidden_columns: tuple[str, ...] = ()`), `src/longhaul/config_update.py` (`check --update` drops unknown ids; template/comment for `[gui]` the way other optional sections are documented), `src/longhaul/gui/optimize_tab.py` (`_Column` gains a stable `key: str`; a module-level `OPTIMIZE_COLUMN_IDS: tuple[str, ...]` in default order, Rank excluded, knob columns included), new pure module `src/longhaul/gui/column_layout.py`.

**Produces:**
```python
# column_layout.py (pure, no Qt)
def arrange(present: Sequence[str], default: Sequence[str],
            order: Sequence[str], hidden: Collection[str]) -> tuple[list[str], set[str]]: ...
    # visual order of the present ids, and which present ids are hidden, per the spec's placement rule
def known_ids(ids: Sequence[str], valid: Collection[str]) -> tuple[tuple[str, ...], tuple[str, ...]]: ...
    # (kept, unknown), for the load-time warning and check --update
```
- Ids: the snake_case of what each column measures, matching output-registry names where one exists (`delay_late_s`, `energy_cycle_j`, `area_um2`, `n_stages`, ...), knob names for knob columns (`family`, `drive`, `layer`, `width_factor`, `max_tran_ns`, ...). Write the list in the report.
- Tests: the `[gui]` keys parse; absent means `()`; unknown id warns once (caplog) and is dropped; `check --update` removes unknown ids; **Review Focus 1** (`run_settings`, `technology_revision`, `probe_key` equal with and without `[gui]` keys); `arrange` cases (empty config gives the default; order kept; a missing id goes after its default predecessor; hidden filtered to present).

### Task 2: Apply to the table, header drag, right-click menu

**Files:** `src/longhaul/gui/optimize_tab.py` (column rebuild ~line 2466; header setup ~1434), `src/longhaul/gui/filter_popup.py` only if a hook is needed.

- After every column rebuild and whenever the in-memory config's layout changes, apply it with `header.moveSection` / `header.setSectionHidden`. Logical column 0 (Rank, under the overlay) stays at visual 0, always shown.
- `setSectionsMovable(True)`; `sectionMoved` that involves visual 0 is undone (re-entry guarded); otherwise the new order is written into the in-memory config through the same path the dialog's Apply uses (find how `ConfigDialog` applies: `on_apply` in `main_window.py`), and an open dialog page refreshes.
- Header right-click `QMenu`: one checkable action per non-Rank column present, in visual order; the last checked one is disabled.
- If the sort column becomes hidden, sort by Rank.
- Check every place that walks columns by index (column fit, `_on_main_col_resized`, hover card, filter status, copy/export if any) with moved and hidden sections; list them in the report.
- Tests (offscreen, fabricated candidates as the existing optimize GUI tests do): Review Focus 2-4; menu toggle; config change applies to an open table.

### Task 3: The dialog page and the Columns… button

**Files:** `src/longhaul/gui/config_dialog.py` (new page class, tab title "Optimize Table", following `ReduceSettingsPage` / `ExecutionSettingsPage`: `edited` signal, values read on Apply/Save, Reset back to the file's values), the config writer it already uses for Save, `src/longhaul/gui/optimize_tab.py` (`Columns…` button after Remove filters, opening the Configure dialog on that page; reuse the main window's existing open-config-dialog method).

- The page: a `QListWidget` with `DragDropMode.InternalMove`, checkable items, every id in `OPTIMIZE_COLUMN_IDS` shown by its header label (current display units), in configured order; a drag-handle look (`≡` or the drag cursor). A short hint: "Drag to reorder; uncheck to hide. Rank is always first." The last checked item can't be unchecked.
- Save writes `[gui] optimize_column_order` (the full list) and `optimize_hidden_columns`, keeping comments and the `.bak`, as the other pages' keys are written.
- Tests: the button opens the dialog on the page; uncheck + Apply hides the column; a programmatic list reorder + Apply reorders the table; Save into a config without `[gui]` adds it and the file loads again (Review Focus 5); a header drag refreshes the open page; Reset restores the file's values.

### Task 4: Docs

`docs/config-guide.md` (`[gui]` keys, ids list, not part of any cache identity), `README.md` (Optimize results-table bullets: the Columns… button, header drag, right-click menu, Rank fixed, hiding is table-only; the Configure dialog section gains the page), `help_text.py` config topic only if it lists sections, and the bundled skill only if it lists config sections (keep CLI docs and skill in sync).

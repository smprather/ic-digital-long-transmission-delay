# Save and Save As on Every Tab Implementation Plan

**Goal:** The Solve, Sweep and Optimize tabs each get a **Save** button beside a
**Save as...** button (today's "Save..."). Save writes the tab's study back to the
tab's current file, overwriting it without asking. It is grayed out while the tab has
no current file.

**Architecture:**
- Each tab tracks `current_path: Path | None`. It is set by a successful Load, a
  successful Save as, or a study file opened with the window (`longhaul gui --solve/--sweep/--optimize`
  through `Session`).
- Save writes to `current_path` with the same writer and error handling the tab's
  Save as uses.
- The File menu's actions act on the current tab, with the standard shortcuts.

**Tech stack:** PySide6, pytest-qt (the existing GUI tests' fixtures). Run everything
with `uv run`. Indent with spaces. No new ty or ruff findings against HEAD. Do not
commit. Leave `optimize.toml` and `.commandcode/` alone.

## Decisions (exact)

- **Buttons:**
  - Order in each tab: `Save`, `Save as...`, `Load...`, where today's `Save...`
    stands.
  - Keep the attribute `save_button` for Save as (rename its text only), so existing
    tests keep working. Add `save_now_button` for Save.
- **Save's state:**
  - enabled exactly when `current_path` is set;
  - enabled tooltip: `Save to <absolute path>`;
  - disabled tooltip: `Load a file or use Save as first`.
- **A successful Save or Save as** writes the tab's status line: `Saved <absolute path>`.
  Use the label the tab already uses for its file errors:
  - Solve: `status_label`;
  - Sweep: `status_label`;
  - Optimize: `status_label`.
- **Failures:**
  - failed Save or Save as: the existing error text, and `current_path` is
    unchanged;
  - failed Load: `current_path` is unchanged;
  - cancelled dialogs: nothing changes.
- **Optimize:** Save runs `_commit_length()` first, as Save as does.
- **Where `current_path` is set:**
  - In the dialog wrappers, and in `MainWindow.preload`. Give `preload` new keyword
    arguments `solve_path`, `sweep_path`, `problem_path`, passed by
    `Session.open_window` from `solve_path`, `sweep_path`, `opt_path`.
  - `save_to` / `load_from` stay pure file I/O. Tests call them.
- **Reload config** must reopen what each tab is now associated with. When a tab's
  `current_path` changes, it updates the matching `Session` path when the window has
  a session (`solve_path`, `sweep_path`, `opt_path`).
  - So Load or Save as, followed by Ctrl+R, re-reads the new file, and Save stays
    enabled in the new window.
  - Today a reload re-reads the file given on the command line even after the user
    loaded another one.
- **File menu:** replace `Load solve…` and `Save solve…` with three actions that act
  on the current main tab:
  - `Load…` (`QKeySequence.StandardKey.Open`);
  - `Save` (`StandardKey.Save`), enabled like the current tab's Save button,
    refreshed on tab change and whenever that tab's `current_path` changes;
  - `Save as…` (`StandardKey.SaveAs`).
  - Keep `Reload config` and `Quit` as they are.

## Tests

In the existing GUI test files (`tests/test_gui.py`,
`tests/test_gui_sweep.py` or wherever the Sweep tab's save/load tests are, and
`tests/test_gui_optimize.py`). Monkeypatch `QFileDialog.getSaveFileName` /
`getOpenFileName` as the existing tests do.

- Per tab (three tests or one parametrized):
  `test_save_is_gray_until_a_file_is_loaded_then_overwrites_it`:
  - Save is disabled at start;
  - Load a file: Save is enabled, with the `Save to` tooltip;
  - change one control and Save: the file on disk now has the change, and no dialog
    opened (make the dialog stubs fail the test if called);
  - the status shows `Saved <path>`.
- `test_save_as_moves_the_current_file`:
  - after Save as to a new path, Save writes there;
  - the old file is untouched.
- `test_a_failed_load_keeps_the_current_file`: Load a bad file after a good one.
  `current_path` is still the good one.
- `test_a_study_opened_with_the_window_can_be_saved`: `preload` with paths enables
  Save on those tabs.
- `test_file_menu_acts_on_the_current_tab`:
  - with the Sweep tab current, the menu's Save writes the sweep file;
  - the Save action's enabled state follows the tab switch.
- `test_reload_reopens_the_file_loaded_in_the_tab`:
  - Load a second solve file, then reload through the session path;
  - the session's `solve_path` is the second file.
  - Use whatever reload test fixture exists. If reload can't run in tests, assert the
    session path update only.

## README

In the GUI section that describes Save.../Load..., rename to Save as... and describe:
- Save, which overwrites the current file;
- when Save is gray;
- the File menu shortcuts;
- that Reload config reopens the tab's current file.

## Verification and report

- Full suite and slow tests green. No new ty or ruff findings.
- Offscreen screenshots of the three tabs' button rows, before any load and after a
  load:
  - `/tmp/claude-1000/s/493897740780/scratchpad/muse/save-solve.png`;
  - `save-sweep.png`;
  - `save-optimize.png`.
  - Check that nothing is clipped, and that the gray Save is visibly gray in the theme
    in use.
- Report to `/tmp/claude-1000/s/493897740780/scratchpad/muse/save-report.md`, then
  reply `worker: save done`.
- If blocked, write
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/save-question.md` and stop.

## Addendum: control buttons stay out of the scrolling settings

The user: control buttons must not scroll with the settings, as they do today in the
Optimize tab.

- Optimize tab:
  - move the file row (`Save`, `Save as...`, `Load...`) out of `controls` (the widget
    inside `settings_scroll`);
  - put it in `left_layout` directly below the Run/Cancel row, mirroring the Sweep
    tab, whose file row sits under its action row below the scroll.
- Check all three tabs: no push button may sit inside a settings scroll area except
  per-item buttons that belong to a scrolled item (for example a row's own
  remove/gear button, or Sweep's "add group"). List what you found in the report.
- Test `test_optimize_file_buttons_stay_visible_when_settings_scroll`:
  - the Save, Save as and Load buttons are not descendants of `settings_scroll`'s
    widget;
  - with a small window height, they stay visible after scrolling the settings to the
    bottom.
- Include the after-screenshot of the Optimize tab at a short window height, with the
  settings scrolled, as
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/save-optimize-short.png`.

## Addendum 2: one button layout, the Solve tab's, in every tab

This replaces the placement in Addendum 1. The ban on buttons inside the scrolling
settings and its test still apply, extended to all three tabs.

The user wants the buttons as consistent across tabs as they can be, and likes the
Solve tab's arrangement best:
- Run and its option sit under the settings;
- file and result actions sit in one bar along the bottom, with the status text;
- Cancel is the shared footer button.

Every tab follows that:

```
+-- left column ------------------+  +-- tab content ---------------+
| [Import Solve tab parameters]   |  |                              |
|  (Sweep, Optimize; fixed)       |  |                              |
| +-- settings (scroll) --------+ |  |                              |
| | settings only, no buttons   | |  |                              |
| +-----------------------------+ |  |                              |
| [Run X] <run option>            |  |                              |
+---------------------------------+  +------------------------------+
[Save] [Save as...] [Load...] <result actions> <status text, stretching>
                                  footer: <activity>            [Cancel]
```

- **Action row** (under the settings scroll, left-aligned, stretch after):
  - Solve: `Run solve`, `Auto update`, as now;
  - Sweep: `Run sweep`, `Plan`;
  - Optimize: `Run optimization`.
- **Cancel:** remove the per-tab Cancel buttons from Sweep and Optimize. The footer
  Cancel already cancels the front tab's job through `cancel_job(_front_mode())`,
  exactly what those buttons did through their own mode. Move the tests that click
  `sweep_tab.cancel_button` / `optimize_tab.cancel_button` to the footer button with
  that tab in front. If a test shows a difference in behavior, stop and write the
  question file.
- **Bottom bar:** one `QHBoxLayout` spanning the tab's full width under its content
  (the Solve tab's `bottom` row is the model). Build it in every tab with one helper in
  `gui/widgets.py`, so the bars cannot drift:
  `bottom_bar(save, save_as, load, extras: Sequence[QWidget], status: QLabel) -> QHBoxLayout`.
  The order is Save, Save as..., Load..., the extras, then the status label with
  stretch 1.
  - Solve extras: `Copy text`, `Copy JSON`, `View netlist`. The file buttons move to
    the front, ahead of the Copy buttons.
  - Sweep extras: `Export...`, then the Enlarge combo and button. Status: the existing
    `status_label`, moved out of the plot area into the bar. File messages go there,
    not to `preview_label`. Update the Decisions table's Sweep entry accordingly.
  - Optimize extras: `Apply selected`, `Apply best`. Status: `status_label` (the
    `progress_label` alias), moved into the bar from the left column. `Show:`, the
    filter combo and `Remove filters` stay above the table: they belong to the table.
- **Text:**
  - `Remove Filters` -> `Remove filters`. Every button uses sentence case.
  - Buttons that open a dialog end in `...`.
- **Tests:**
  - `test_every_tab_has_the_same_bottom_bar`: in each tab, the bar's first three
    widgets are buttons reading `Save`, `Save as...`, `Load...`, and its last is that
    tab's status label with stretch 1.
  - `test_no_button_scrolls_with_the_settings`: in each tab, no `QAbstractButton`
    except per-item ones is a descendant of the settings scroll's widget. Whitelist
    them by name, with a comment saying why each one stays:
    - the sweep group rows' `Remove`;
    - `Add grouping`;
    - the side-route gear buttons, if they live in the settings.
  - `test_run_buttons_name_their_tab`.
- **Screenshots:**
  - The three per-tab screenshots from the main plan now show this layout, plus the
    short-window Optimize one from Addendum 1.
  - Then retake the README images:
    `uv run python -I ~/.cache/longhaul/research/readme-shots/readme_shots.py docs/images`
    (about a minute, real ngspice). Look at each image before keeping it.

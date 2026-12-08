# Longhaul Code Review Follow-up Implementation Plan

> **For the implementing agent** Use the Superpowers `executing-plans` skill for inline implementation or `subagent-driven-development` if the user authorizes delegation. Run each regression test before and after its fix. Keep independently testable changes together.

**Goal** Make simulation results, study decisions, GUI actions, replay files, and installation behavior match the inputs users supplied and the work Longhaul performed.

**Architecture** Keep the current simulation engine and desktop workflows. Repair identity at cache boundaries, choose optimization references at deterministic wave boundaries, carry the worker's run snapshot into presentation, and validate study and GUI inputs before execution.

**Tech stack** Python 3.14+, PyQt6 6.9, Matplotlib, Plotly, ngspice, Magic, the IHP SG13CMOS5L demo, the vendored Rust RC reducer, pytest, and pytest-qt.

**Specification** This file records the December 7 review, its reproduced failures, and the expected behavior for each fix. The existing [GUI and simulation plan](2026-12-06-gui-and-simulation-review.md) provides background for job ownership, cache identities, and results presentation.

## Baseline and scope

- Review baseline is `29b762e` on `main`. The baseline suite passed 997 Python tests. After the dark theme, 998 Python tests and 124 vendored reducer tests passed, the wheel built, and `longhaul demo --gui` completed a real 12-stage solve on Qt's X11 backend.
- The dark theme is already implemented in the working tree, including the untracked `src/longhaul/gui/theme.py` at handoff. Carry those changes forward if implementing in another checkout. Preserve the fixed dark style for Solve, Sweep, Optimize, dialogs, diagrams, and embedded plots. See Task 13 for the theme checks.
- The existing local `optimize.toml` edits belong to the user. Keep them out of the implementation. Use spaces for indentation and leave the shared tmux server running.
- Keep the CLI usable without GUI or plotting dependencies. Keep valid historical configs and study files readable. The changes to cache identity, sweep budget enforcement, relative planes, and wheel compatibility require documentation in their owning tasks.
- Tests assume a provisioned checkout with `.venv` and the prerequisites in the README. Land Tasks 1–3 first. Task 4 builds on candidate construction from Task 3, Task 6 uses the grid arithmetic from Task 5, and Task 9 uses its slider bounds. Run Task 13 on the combined result.

## Review focus

- A running GUI with retained cell reductions must see prebuilt edits, transitive include edits, and new sources taking precedence. Task 1 covers all three.
- An infeasible optimization reference can leave objective normalizers missing. Identical evaluated candidates must rank identically even when their workers finish in reverse order. Task 2 covers this.
- A layer change must resolve inherited and explicit relative planes again, and a candidate's quoted via count must match its simulated geometry. Tasks 3 and 4 cover this.
- Explicit sweep counts, steps, and groupings must be checked before their products or sample lists are allocated. Varying the transition limit must still reuse work on the same route. Task 6 covers this.
- Selection, accepted results, plot metadata, and visible drafts can outlive worker or table state. Tasks 8 through 11 cover the affected sequences through Qt's normal entry points.

## Task 1 — Include prebuilt LPE sources in the technology revision

**Priority P1.** In a real demo solve, changing the prebuilt buffer's output capacitance from 0.76927 fF to 500 fF still returned the original cached rise delay of 0.175645 ns in `for_run()`. A fresh Tech measured 0.722163 ns. Strict replay also missed the change.

**Files** `src/longhaul/{cache,tech,reduce}.py`, `tests/{test_cache,test_tech,test_probe,test_reduce,test_cli}.py`, `README.md`.

- [ ] Add `test_prebuilt_lpe_change_invalidates_run_revision_and_probe`. Copy the demo prebuilt directory, warm a result and the per-cell netlist memo, edit the selected source, and assert `changed_inputs()` lists it. Assert that `for_run()` creates a new revision and probe key and a new reduction, and that opening the identical inputs again hits the cache.
- [ ] Add cases for a change in a transitive `.include` or `.lib`, a prebuilt file appearing in an earlier search directory, and two existing sources switching precedence. Assert that replay fingerprints change and an in-progress run refuses to serve or publish under the earlier identity. Compare the chosen netlist with the source a newly opened Tech selects.
- [ ] Run `.venv/bin/pytest -q tests/test_cache.py tests/test_tech.py tests/test_probe.py tests/test_reduce.py tests/test_cli.py`. Confirm the new cases expose the omitted files.
- [ ] Extend `input_file_hashes(cfg)` to discover prebuilt SPICE sources under `cfg.lpe_prebuilt` and hash their include closure. Record the ordered prebuilt directories in the settings fingerprint so reordering changes identity even when the set of files is identical. Keep fallback extraction usable when prebuilt sources are absent. Use the existing revision-change path to clear stale netlist memo entries. Check that any reusable reduction still describes the selected source and its dependencies, including the resolution of relative includes.
- [ ] Rerun the focused command, including strict replay. Update the README cache identity description and record the technology fingerprint version change.

## Task 2 — Freeze optimizer objective references at an ordered boundary

**Priority P1.** With width 1 infeasible, width 2 at 1 ns and 4 pJ, and width 3 at 4 ns and 1 pJ, equal delay and energy weights produced a different winner depending on which alternative returned first.

**Files** `src/longhaul/optimize.py`, `tests/{test_optimize_search,test_optimize_wave,test_optimize_io}.py`.

- [ ] Add `test_alternative_reference_is_independent_of_worker_completion_order`. Use the three widths and measurements above, two workers, and synchronization events to reverse completion order. Assert one run with width 2 first and one with width 3 first both freeze the same references and return the same best identity and final scores. Include a seed/reference case that already supplies one normalizer and assert it is preserved.
- [ ] Add `test_spent_budget_can_find_a_cached_alternative`. Prime width 2 under the normal probe path, spend a one-probe budget on the infeasible width 1, and assert width 2 can win with a cache hit and no new admission after the cap.
- [ ] Run `.venv/bin/pytest -q tests/test_optimize_search.py tests/test_optimize_wave.py tests/test_optimize_io.py`. Confirm timing currently changes the fallback result and the spent-budget case skips the cached alternative.
- [ ] Evaluate the bounded alternative wave and apply missing normalizers after rows have been restored to submission order. Preserve the reference-design values where available and use the first positive measurement in deterministic row order for missing metrics. Keep live callbacks in completion order and tolerate unscored provisional rows. Let the existing probe ledger enforce the hard launch cap while normal solves continue to serve cache hits, including in the fallback wave. Keep cancellation and budget stop reasons distinct from domain exhaustion. Deterministic ranking here applies to the same evaluated candidates and measurements.
- [ ] Rerun the focused command. Verify live streaming, final CSV scores, and winner selection with one and multiple workers.

## Task 3 — Resolve optimizer planes for each candidate layer

**Priority P1.** In both shipped configs, `over_layer = "top"` with `[free] layer = "all"` loses the top-layer candidate. The explicit `[lock] over_layer = "top"` syntax described in the README fails validation.

**Files** `src/longhaul/{optimize_spec,optimize,model}.py`, `src/longhaul/gui/optimize_tab.py` if the loaded problem editor needs changes, `tests/{test_optimize_spec,test_optimize_search,test_gui_optimize}.py`, `README.md`.

- [ ] Add `test_all_layers_reapplies_inherited_top_rule` using the demo config. With no explicit over lock, assert a lower-layer candidate uses TopMetal1 and the TopMetal1 candidate reaches the solve function with `over_layer == "none"`. Start from the top layer and move back down to cover both directions. Repeat for an explicit `top` lock and round-trip its TOML and GUI value.
- [ ] Add or extend cases for a concrete over layer restricting the search domain, a relative ground rule following the layer, and a backend that supports neither plane. Probe all candidate construction paths that can change the layer.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_optimize_spec.py tests/test_optimize_search.py tests/test_gui_optimize.py`. Confirm the missing top-layer candidate and explicit lock rejection.
- [ ] Use a shared effective-rule lookup on `Problem` for `base_route`, layer grid filtering, and candidate layer moves. It must derive rules from explicit locks first and raw config defaults second. Carry the rules until the candidate layer is known and pass concrete routes to scheduling, probes, and results. Make explicit `top` valid for the supported backend. Keep concrete locks and unsupported backend checks. Ensure loaded rule values survive GUI Save and Run.
- [ ] Rerun the focused command and check the README examples against the accepted rules.

## Task 4 — Keep simulated route geometry and reported facts aligned

**Priority P2.** With Metal4, locked one cut, and width factor 10, optimization returned one cut, the geometry used two, and Apply best refused the route. The real 50 µm open demo reported a 60 Ω final down-via even though its deck had no `Rdn1`. Restorer facts can use the default receiver's pin layers.

**Files** `src/longhaul/{model,solve,optimize,sweep,outputs}.py`, `src/longhaul/gui/main_window.py`, `tests/{test_model,test_solve,test_optimize_wave,test_sweep_plan,test_outputs,test_gui_optimize}.py`.

- [ ] Add `test_optimizer_refuses_width_that_needs_more_locked_via_cuts`. Assert the one-cut candidate reports a field-specific skip before any probe and cannot win. A two-cut counterpart must solve, report two cuts, and round-trip through Apply best. Cover explicitly swept cuts as well as the existing automatic promotion for an unswept sweep default.
- [ ] Add `test_open_route_facts_have_no_final_down_via` and `test_restorer_facts_use_the_selected_receivers_pin_layer`. Assert open 50 µm reports zero final down-via contribution. Use receiver and restorer pin layers with different via resistances and compare the facts and Elmore input with the chosen topology.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_model.py tests/test_solve.py tests/test_optimize_wave.py tests/test_sweep_plan.py tests/test_outputs.py tests/test_gui_optimize.py`. Confirm each metadata discrepancy.
- [ ] Share the LEF minimum-cut check at the relevant planning and Apply boundaries. An explicit choice that is too low is invalid. An automatically selected cut count must be reflected in the route identity and export. Derive final route facts from the chosen end kind and cell while reusing the warm wire extraction where possible. An open end contributes zero final down-via resistance.
- [ ] Rerun the focused command and check an actual `longhaul demo --set length_um=50 --set end_load=false --json` against its deck.

## Task 5 — Preserve numerical grids and reject malformed configuration early

**Priority P2.** The valid width grid `1.05..2.05` by `0.1` changes both endpoints and the `1.15` default. The first few points at step `1e-6` collapse to zero. The optimizer rejects `0.4:0.5:0.1` as too wide. `solve = 7` and a zero minimum/default width reach untyped exceptions.

**Files** `src/longhaul/{grid,config,optimize_spec,model}.py`, `src/longhaul/gui/widgets.py`, `tests/{test_grid,test_config,test_optimize_spec,test_model,test_gui,test_sweep_plan}.py`.

- [ ] Add `test_grid_keeps_anchor_precision` and `test_grid_handles_scientific_notation`. Assert `value_at(1.05, 0.1, 1) == 1.15`, index 10 gives 2.05, and indices 0 through 5 at step `1e-6` give six distinct values from 0 through `5e-6`. Assert configured width defaults and slider endpoints preserve those values, and a sweep snaps 1.15 to itself.
- [ ] Add `test_one_step_transition_range_round_trips` for both TOML and GUI parse forms. Assert values `(0.4, 0.5)`, including both endpoints, and keep genuinely oversize steps rejected. Add config cases for a scalar `solve` table and a zero width range. Assert `ConfigError` names the offending key before extraction.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_grid.py tests/test_config.py tests/test_optimize_spec.py tests/test_model.py tests/test_gui.py tests/test_sweep_plan.py`.
- [ ] Derive grid precision from the decimal representation of both anchor and step, including exponents. Reuse that arithmetic for optimizer range generation and GUI formatting, preserving deliberate off-grid values. Apply one tolerance when comparing the range span with its step and counting steps. Use typed table lookup for transient settings and require a strictly positive wire width range.
- [ ] Rerun the focused command. Verify ordinary slider stepping and small transition limit range calculations.

## Task 6 — Enforce the sweep route budget and preserve study round trips

**Priority P2.** Length 1000–2000 with `max_points = 2` schedules 11 routes when given `count = 11` or `step = 100`. An infinite step passes parsing and raises `OverflowError`. A GUI load clamps `count = 1500` to 1000. A sweep named `Rocket 🚀` writes invalid TOML surrogate escapes.

**Files** `src/longhaul/{sweep,sweep_spec,sweep_io,cli}.py`, `src/longhaul/gui/sweep_tab.py`, `tests/{test_sweep_spec,test_sweep_plan,test_sweep_io,test_gui_sweep,test_cli}.py`, `README.md`.

- [ ] Replace the explicit sampling budget-override expectation in `test_sweep_plan.py` with a parameterized case for the length examples above. Assert a `PlanError` names the requested sample count or route count and `max_points = 2`. Retain exact endpoints for explicit sampling that fits. Assert a wide transition-limit axis or grouping on one route still consumes one route slot. Add a grouped range with a very small step and a low budget and assert rejection before materialization, plus nonfinite step inputs such as `inf` and `nan`.
- [ ] Add `test_primary_count_survives_gui_load` with a GUI-representable 1500-point draft and assert Save preserves 1500. Assert counts exceeding the editor's actual representable range fail before changing the current draft. Add `test_sweep_unicode_name_round_trips` for `Rocket 🚀`, an escaped quote, and a backslash through both Save and recorded replay.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_sweep_spec.py tests/test_sweep_plan.py tests/test_sweep_io.py tests/test_gui_sweep.py tests/test_cli.py`.
- [ ] Reject nonfinite values and validate range cardinalities and group products before constructing sample lists. Enforce the documented budget in CLI and GUI. Keep automatic thinning for implicit numeric ranges and reject explicit sampling that exceeds the budget so its resolution is never silently changed. Count transition-limit variations separately from physical routes. Handle duplicate grid indices and the final appended endpoint when computing sizes.
- [ ] Expand the primary count editor's representable range to at least 1500 and check high counts before changing a draft. Write TOML strings with literal Unicode scalar values and valid escapes. Rerun the focused command and update the README budget examples and CLI help if needed.

## Task 7 — Deduplicate optimizer domains and honor seed limits

**Priority P2.** With `seed_max = 3` and drives `[1, 2, 4]`, the seed list was `[4, 2, 4]`. A cap of one produced two seeds when two transition limits were available. Duplicate explicit values can also misreport an exhausted domain as `no_feasible`. The continuation code claims to expand transition-limit moves but never enters that branch.

**Files** `src/longhaul/{optimize,optimize_spec}.py`, `tests/{test_optimize_spec,test_optimize_search}.py`.

- [ ] Add `test_seed_cap_counts_unique_candidate_identities` with the drive and free-limit examples. Assert the first case contains every drive once and the second contains exactly one deterministic identity. Add a case where the domain fits exactly and a case where the cap forces thinning.
- [ ] Add `test_duplicate_values_do_not_hide_exhausted_domain` using `drive = [4, 4]` and a conclusive infeasible solve. Add `test_expansion_can_continue_a_free_transition_limit_move` with successive improving limits on the same route.
- [ ] Run `.venv/bin/pytest -q tests/test_optimize_spec.py tests/test_optimize_search.py`.
- [ ] Normalize duplicates in ordered explicit domains. Deduplicate seed routes before allocating route/limit slots, then cap unique full identities including the exact limit. Prefer retention of the start when thinning and preserve endpoints when slots permit. Count unique domain identities during exhaustion checks. Include `max_tran_ns` in the existing numeric continuation branch without introducing it into route-field lookups.
- [ ] Rerun the focused command and confirm the existing seed and streaming checks remain green.

## Task 8 — Bind Solve presentation and lifecycle to the submitted run

**Priority P2.** With Auto update off, starting a study during a manual Solve can cancel it and leave the UI at `solving …` with no job running. A previous revision's error can replace the pending status for edited inputs. A worker running with a 60% Liberty threshold plotted 0.54 V from the startup 50% threshold rather than 0.648 V at 1.08 V.

**Files** `src/longhaul/gui/{jobs,main_window,route_diagram}.py`, `tests/{test_gui,test_gui_sweep,test_gui_optimize}.py`.

- [ ] Add `test_manual_solve_interrupted_by_study_restarts_with_auto_off`. Use events to hold the solve, start Sweep, and release the study. Assert the latest valid request resumes once and the window leaves `running`. Assert close and explicit cancellation still prevent stale requests from restarting. Cover editing while the study holds the slot.
- [ ] Add `test_stale_solve_failure_cannot_overwrite_new_input_status`. Block a 5000 µm solve, edit to 3000 µm with Auto update off, then deliver failure and cancellation in separate runs. Assert status still belongs to the 3000 µm draft. Assert current failures still display logs.
- [ ] Add `test_waveform_and_diagram_use_worker_technology_snapshot`. Start with 50% and have `for_run()` supply the 60% threshold and changed geometry metadata. Assert the accepted waveform annotates 0.648 V and the diagram uses the worker's dimensions.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_gui.py tests/test_gui_sweep.py tests/test_gui_optimize.py`.
- [ ] Track whether a submitted Solve was manual through preemption and schedule one replacement when the study releases its slot. Keep job-ID release separate from render eligibility. Check request revision and job ownership for every completion outcome. Keep the worker's run Tech with the accepted result and pass it to waveform and schematic rendering while the editable controls retain their own technology metadata.
- [ ] Rerun the focused command. Verify the activity indicator, diagrams, clipboard, and plot all reflect the run they describe.

## Task 9 — Make numerical GUI edits agree with their execution state

**Priority P2.** Under `de_DE`, the Solve validator accepted `1.234` as 1234 µm and the route parser submitted 1.234 µm. Typing `1e308` into the transition limit Max field aborted the Qt process. Optimize Length visibly accepted an invalid draft while Run and Save used the old 5000 µm.

**Files** `src/longhaul/gui/{widgets,main_window,optimize_tab}.py`, `tests/{test_gui,test_gui_optimize}.py`.

- [ ] Add `test_german_length_validator_and_route_agree`. Keep the existing comma-decimal acceptance case, require exact round-trip formatting for a programmatically supplied fractional length, and assert grouped German text is rejected consistently by both validation and submission. Restore the previous locale in teardown.
- [ ] Extend the absurd Max field case with `1e308` at a step of 0.05. Assert the prior bounds and value survive and the field restores the prior maximum. Use a subprocess for the real keyboard abort reproduction if needed.
- [ ] Add `test_invalid_optimizer_length_blocks_run_and_save`. Give the optimizer a valid 5000 µm base, type `oops`, and assert a field-specific error, no worker start, and no problem-file write. A subsequent valid edit must schedule and save its exact value.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_gui.py tests/test_gui_optimize.py`.
- [ ] Give single-value length fields one locale-aware parsing and formatting contract. Display the active decimal separator without grouping, reject grouping in both the validator and parser, and keep TOML numeric syntax unchanged. Preserve exact programmatically delivered values and existing list separators. Bound-check Max edits before converting to a grid index so finite text cannot overflow. Make Run and Save validate the current optimizer editor text and commit it only after successful validation, using the existing problem snapshot and error display.
- [ ] Rerun the focused command and verify Qt editing, Apply best, Run, and Save through their normal controls.

## Task 10 — Keep Optimize selection and plots consistent with visible data

**Priority P2 for selection.** Filtering away a failed drive-1 row left Apply selected enabled for an unselected drive-4 row. **Lower priority for plots.** A design of 100 µm² and a design of 400 µm² in different stage groups both got 160 pt² markers. Switching a zoomed delay axis from 1500–3000 ps to area hid every point.

**Files** `src/longhaul/gui/optimize_tab.py`, `tests/test_gui_optimize.py`.

- [ ] Add `test_filtering_out_selection_disables_apply_selected`. Select a failed row, switch to Feasible, and assert no candidate, selection mark, or enabled button. Assert selecting a visible row still applies that exact identity. Preserve the existing streamed-wave selection test.
- [ ] Add `test_categorical_plot_sizes_points_against_the_whole_plot` with 100 and 400 µm² across different stages. Assert 40 and 160 pt² in categorical and numeric color modes. Verify Pareto rings enclose the corresponding marker sizes.
- [ ] Add `test_changing_numeric_axis_refits_in_new_units`. Zoom the Delay axis to 1500–3000 ps, switch to Area with values 100 and 400 µm², and assert both points lie in the new limits. Verify a color-only change or streaming redraw preserves a valid zoom.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_gui_optimize.py`.
- [ ] Resolve Apply selected from the actual selection model and identity. Clear the current index and plot marker if the old identity leaves the filtered rows. Compute one marker size scale over the plotted points and reuse it for groups and rings. Drop saved limits when the x or y metric changes.
- [ ] Rerun the focused command including plot hover and artist-to-candidate identity tests.

## Task 11 — Invalidate the Sweep draft once on importing Solve

**Priority P2.** Importing a Solve route with plane Metal2 after a Metal3 sweep changes the fixed table but leaves the Metal3 preview and suppresses the draft warning. A running preview can still publish under the unrevised draft identity.

**Files** `src/longhaul/gui/sweep_tab.py`, `tests/test_gui_sweep.py`.

- [ ] Add `test_importing_solve_invalidates_sweep_preview_and_revision`. Run with Metal3, hold a preview, import Solve's Metal2, and release the old preview. Assert the UI identifies the old plot as a previous run and never accepts the old preview as current. Assert the next plan uses Metal2 and export of a retained run continues to describe its recorded snapshot.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_gui_sweep.py`.
- [ ] After a successful `copy_from_main()`, use the same revision and preview invalidation path as a manual draft edit. Refresh the fixed geometry preview, and leave the last run and its export bound to the original snapshot.
- [ ] Rerun the focused command with and without an earlier run or outstanding preview.

## Task 12 — Cancel tool identification and reject corrupt probe records

**Priority P2.** Cancellation during ngspice version identification leaves the process running and can launch Magic afterwards. Each version probe can take 60 seconds. A valid JSON record can claim stage 999 for a stage-1 request, return negative slew, or carry empty transition arrays that crash the solve.

**Files** `src/longhaul/{tech,ngspice,magic_cap,probe,cache}.py`, `tests/{test_tech,test_ngspice,test_magic_cap,test_probe}.py`.

- [ ] Add `test_cancel_during_tool_identity_stops_before_magic` using a controlled version process and cancellation event. Assert the process is terminated and reaped promptly, `Cancelled` reaches the caller, and Magic never starts. Verify the existing timeout and startup error behavior with no token.
- [ ] Parameterize `test_inconsistent_result_json_is_a_cache_miss` with the wrong probe key, wrong stage count, mismatched end topology, empty transitions, negative slew, and a nonfinite measurement. Assert none count as a hit. Assert a correctly shaped open, loaded, or restorer record still loads, and the recomputed record replaces the invalid one without overwriting a valid concurrent publication.
- [ ] Run `.venv/bin/pytest -q tests/test_tech.py tests/test_ngspice.py tests/test_magic_cap.py tests/test_probe.py`.
- [ ] Thread an optional `CancelToken` from `Tech.begin_run` into the identity lookups and `tool_version` via the existing process runner. Keep no-argument callers usable. Avoid using the token as an identity cache key and check cancellation between tool and metadata phases.
- [ ] Validate probe records against the expected key, stage count, and resolved end at both read sites. Check required array lengths and finite values against the live writer's schema. Keep valid signed or optional measurements and use the existing cache-miss and atomic publication flow. Preserve typed cancellation and concurrent probe accounting.
- [ ] Rerun the focused command and check a cold probe, a valid cache hit, a corrupted cache recovery, and simultaneous requests for the same key.

## Task 13 — Fix wheel compatibility and preserve the dark GUI through delivery

**Priority P2 for packaging.** A fresh build emits a `py3-none-any` wheel carrying the demo's x86-64 Linux reducer and OSDI modules. The smoke script treats executable mode as sufficient and never exports the path of the rebuilt fallback reducer.

**Files** `pyproject.toml`, the Hatch build hook if required, `scripts/smoke_install.sh`, `tests/test_packaging.py`, `README.md`. Existing theme code lives in `src/longhaul/gui/theme.py`.

- [ ] Add a build-level check that inspects the wheel filename and internal `WHEEL` metadata alongside the native payload. Require an x86-64 Linux platform tag, no interpreter-specific ABI requirement for Longhaul itself, and the `longhaul/gui/theme.py` member. Assert a build on an incompatible platform cannot label the same payload for that build host.
- [ ] Exercise the reducer fallback in a disposable copy with an executable stub that fails its version check. Assert the script builds or selects a runnable reducer and exports the absolute `LONGHAUL_REDUCER` path before invoking Longhaul. Keep the prebuilt path fast when the binary works.
- [ ] Run `.venv/bin/pytest -q tests/test_packaging.py` and build the wheel to a scratch directory. Confirm the baseline wheel tag and fallback failures.
- [ ] Build a wheel tagged for the Linux x86-64 payload. Use `py3-none-linux_x86_64` unless a separate compatibility check establishes a supported manylinux policy. Document the bundled demo's architecture and verify any source-install path described for machines with their own native assets. Probe the executable before relying on it, validate any fallback the same way, and export the path before Config loads.
- [ ] Preserve the app-owned theme installed by the `gui` and `demo --gui` entry points before any window or startup error. Retain dark initial and enlarged plots, readable traces, keyboard focus, arrows, schematic accents, and Qt file dialogs. Run the existing startup-dialog and dark-plot regressions and check a fresh install under both offscreen Qt and X11 where available. Use an explicit light host palette and a competing style override during one check. Inspect Solve, Waveform, Sweep, Optimize, and a file dialog. Keep the external export styles and optional dependency boundaries.
- [ ] Rerun the packaging suite and `scripts/smoke_install.sh` with its documented pinned tools. Inspect the actual wheel and run the installed demo. Record any prerequisite that prevents the clean-install smoke from running.

## Final verification

- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q` with ngspice and Magic available. Record the pass/fail counts and any skips.
- [ ] Run `cargo test --locked --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`.
- [ ] Run `git diff --check` and check added source for tab characters. Confirm `optimize.toml` retains the user's original local changes.
- [ ] Confirm the real demo solves, that reopening unchanged inputs uses the cache, and that a copied demo with an edited prebuilt source computes a new result. Keep all test caches outside the user's normal cache.
- [ ] Confirm the same optimizer data ranks identically with reversed completion order and that a real Sweep and Optimize export can replay against their recorded technology fingerprint.
- [ ] Confirm the built wheel's platform classification, bundled theme, and actual GUI launch. Summarize any verified limitations and any pending checks in the handoff.

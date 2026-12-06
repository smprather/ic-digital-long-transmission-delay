# Longhaul GUI and Simulation Review Implementation Plan

> **For agentic workers** Use the Superpowers `executing-plans` or `subagent-driven-development` skill to implement the tasks in order. Each task has its own acceptance checks. Complete the handoff checklist before reporting the work ready.

**Goal** Make Solve, Sweep, and Optimize easier to operate and ensure that each result, export, diagram, and applied route describes the design that actually ran.

**Architecture** Keep the PyQt6 desktop application and the simulation-only engine. Bind each job to an immutable input snapshot and keep run state separate from widget state. Share route, candidate, validation, and unit semantics across GUI, CLI, reports, and cache, then build the new layouts around those contracts.

**Tech stack** Python 3.14, PyQt6, Matplotlib, Plotly, ngspice, Magic, the IHP SG13CMOS5L PDK, the vendored Rust RC reducer, pytest, and pytest-qt.

**Design reference** The [route schematic preview](../../../work/longhaul-route.html) shows the two requested end structures. The route contract and real examples below carry the design if the preview is unavailable. This plan supersedes the prior descriptions of the Solve GUI, optimizer budget enforcement, and affected behavior in the [simulation optimizer plan](2026-12-06-simulation-optimizer.md).

## Scope and working baseline

- Review baseline was `feature/optimizer` at `d1f9c6b`. The full suite passed 702 tests with the local PDK and tools. Separate Qt and engine probes reproduced the regressions listed below. The schematic preview is a design reference. The application changes are implementation work for this handoff.
- Follow the workspace `AGENTS.md` instructions, including space-only indentation and preserving the shared tmux server. The reviewed checkout already had local edits to `docs/images/stage-transitions.png`, `docs/images/sweep-tab.png`, and `docs/images/waveform.png`, plus untracked files. Keep them out of task commits unless their owner has integrated them. Refresh documentation screenshots from the implementation checkout.
- Keep Solve, Sweep, and Optimize as the three top-level modes. Keep PyQt6 and the output registry. Keep per-stage measurements available through existing result data and CLI exports when the Stage transitions tab is removed.
- Existing deck physics, solver inputs, TOML files, probe caches, and scripts are compatibility surfaces. Document deliberate changes to relative path semantics, strict replay, probe budgets, and exported fields. Retain valid historical data where feasible. Invalidate cache entries whose identity is ambiguous or whose inputs changed.
- Work by phase and keep independently testable commits. Run the targeted command in each task before and after the change. Run the end-to-end checks at the end. Commands below assume a provisioned checkout with `.venv` and the prerequisites from the README.

## Review focus

- A result can arrive during the next edit or after cancellation. The result, diagram, waveform, and clipboard must agree on the same snapshot. Task 1 covers both sequences.
- External tools can hang in preparation, or a different job can finish during close. Only the active job owns the busy state. Task 2 covers both sequences.
- An optimizer candidate can contain a valid off-grid number, and a loaded problem can lock a geometry different from Solve. Task 3 covers both round trips.
- A selected load may be replaced by a restorer, and an odd inverter count may remain inverted when the fix fails. Task 9 covers the measurement boundary and warning in both cases.
- A cache hit can hide changed ports or changed model content, while a cold run can race publication. Tasks 4 and 8 cover invalidation, failed work, and in-flight ownership.

## File map and dependencies

| Area | Main implementation files | Owns |
| --- | --- | --- |
| Solve state and shared job lifecycle | `gui/main_window.py`, new `gui/jobs.py`, `gui/sweep_tab.py`, `gui/optimize_tab.py` | Active job, input revision, accepted results, stale state, Cancel, shutdown |
| Simulator process and cache | `ngspice.py`, `magic_cap.py`, `lpe.py`, `reduce.py`, `tech.py`, `config.py`, `deck.py`, `cache.py`, `probe.py`, `solve.py` | Normalized assets, run input revision, extraction and probe identity, subprocess lifecycle, stage scan and budget |
| Study semantics | `optimize_spec.py`, `optimize.py`, `optimize_io.py`, `sweep_spec.py`, `sweep.py`, `sweep_io.py`, `sweep_plot.py`, `cli.py` | Canonical study inputs, candidate eligibility, scores, exports, preview, replay and CLI contract |
| Desktop presentation | New `gui/route_diagram.py`, `gui/main_window.py`, `gui/widgets.py`, `gui/sweep_tab.py`, `gui/optimize_tab.py` | Responsive inputs and results, route schematic, waveform, study setup and selection |
| Delivery | `tests/`, `README.md`, `docs/images/`, `pyproject.toml`, `uv.lock` as required | Regression coverage, rebuilt docs, installation and smoke checks |

Implementation paths in the first four rows are relative to `src/longhaul/`. Keep the file boundaries focused. New helper names in this plan define contracts for dependent tasks. An equivalent existing helper is suitable when it exposes the same behavior.

## Phase 1 — Trust the result and control the work

### Task 1 — Bind Solve presentation to the submitted route

**Files** `src/longhaul/gui/main_window.py`, `tests/test_gui.py`

**Interface** `SolveRequest` carries a revision, `RouteInputs`, and `max_tran_ns`. The presentation binds a completed `SolveResult` to that request. Task 9 consumes the same accepted result and presentation state.

- [x] Extend `test_cannot_meet_clears_old_result` to inspect the actual visible table, copy controls, and warning state after a successful 5 mm run followed by a failed 3 mm run. Assert that the previous `7.98 ns` cannot appear as the current 3 mm result. Add `test_copy_during_debounce_identifies_previous_route` and cover a completion that arrives during the debounce and a late completion after cancellation.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui.py -q -k 'clears_old_result or copy_during_debounce or landing_during_debounce or cancelled_worker'` and confirm the new assertions expose the stale table and clipboard behavior.
- [x] Store the submitted request and the accepted result explicitly. Render idle, pending, running, met, cannot-meet, failed, and cancelled states through one path. Always show the identity of any visible previous result. Keep only a current result eligible for the current-result Copy text and Copy JSON actions, and make any copy from the previous result explicitly labeled. Use the snapshot's route and limit in the summary and in copied text. Keep simulator error logs accessible. Replace tests of hidden labels with assertions on visible values and state.
- [x] Rerun `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui.py -q`. Commit this state fix independently.

### Task 2 — Coordinate jobs and cancel from preparation through shutdown

**Files** `src/longhaul/gui/jobs.py`, `src/longhaul/gui/{main_window,sweep_tab,optimize_tab}.py`, `src/longhaul/{ngspice,magic_cap,lpe,reduce,tech,solve}.py`, `tests/{test_gui,test_gui_sweep,test_gui_optimize,test_ngspice,test_solve}.py`

**Interface** One GUI job owns a job ID, mode, and `CancelToken`. Acquisition, cancellation, and release work on that ID. Keep current CLI cancellation entry points and pass an optional `cancel` keyword through preparation calls. A bounded subprocess runner returns an exit code and logs or raises the existing typed cancellation or failure.

- [x] Add `test_optimize_and_sweep_share_one_active_job`, `test_closing_cancels_an_active_optimizer`, and `test_cancel_during_preparation_stops_before_next_phase`. Use synchronization events and fake processes. Assert a second job cannot start, the correct worker owns the status until shutdown, a cancelled extraction cannot start reduction, and a timed-out fake deck is killed and reaped. Verify the window processes UI events while cleanup is pending.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui*.py tests/test_ngspice.py tests/test_solve.py -q -k 'active_job or active_optimizer or preparation or timeout or close'` and confirm the new assertions fail on the current behavior.
- [x] Use one coordinator for Solve, Sweep, and Optimize. Retain only the latest pending Solve request, release the busy state only when the owning job finishes, and ignore late signals by ID. Put current activity and Cancel in a persistent place across tabs. On close request cancellation, keep the Qt event loop alive during cleanup, and complete close after the worker exits. Cancel produces a distinct outcome and retains completed study rows.
- [x] Check cancellation before and between Magic capacitance extraction, cell extraction, reduction, and stage probing. Extend the existing process-group cancellation to those subprocesses and add a finite per-deck deadline, with the tool, phase, and log reported on failure. Reap children and clean unpublished staging data. Show preparation and probing as distinct progress phases. Preserve per-tool timeout behavior where a deadline already exists.
- [x] Rerun the GUI, solve, ngspice, Magic capacitance, LPE, and reducer suites. Commit the job and subprocess lifecycle work.

### Task 3 — Load and apply complete routes without losing precision

**Files** `src/longhaul/gui/{main_window,optimize_tab,widgets}.py`, `src/longhaul/{optimize_spec,grid}.py`, `tests/{test_gui,test_gui_optimize,test_optimize_spec}.py`

**Interface** Keep `MainWindow.show_route(route: RouteInputs, max_tran_ns: float) -> None`, with an exact round trip through `route()` and `max_tran_ns()`. `OptimizeTab.set_problem(problem: Problem) -> None` and `problem() -> Problem` round-trip effective inputs. `Use Solve route` explicitly replaces the optimizer base snapshot.

- [x] Add `test_loading_problem_preserves_locked_geometry_and_search_settings`. Load `configs/delay-example.optimize.toml` with Solve set to 3000 µm and assert the problem still uses 5000 µm. Round-trip fixed fields, exact weights and caps, seed cap, optional jobs, and free limit lists and ranges. Add `test_apply_preserves_the_candidate_route_and_limit` with width `1.25×`, length `3000.1234 µm`, and limit `0.47 ns`. Assert the next submitted Solve request matches exactly. Add a locale check for a length field accepting `3000,5` under `de_DE`.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui_optimize.py tests/test_gui.py tests/test_optimize_spec.py -q -k 'locked_geometry or preserves_the_candidate or locale'` and confirm the regressions reproduce.
- [x] Make the stored typed problem the source for fixed fields. Load, edit, save, and run this snapshot independently of later Solve edits. Preserve recognized study fields that lack a visible editor. Give exact-entry widgets locale-consistent parsing. Treat slider stepping as a convenient editing operation and retain valid off-grid values delivered by a file or candidate. Reject invalid values with field-specific errors before mutating a visible route. Use a shared parser and reference-limit rule for CLI and GUI.
- [x] Rerun `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui_optimize.py tests/test_gui.py tests/test_optimize_spec.py -q`. Commit exact route and problem round trips.

### Task 4 — Make file resolution and cache identity follow the experiment

**Files** `src/longhaul/{config,deck,lpe,magic_cap,tech,cache,probe}.py`, `tests/{test_config,test_deck,test_lpe,test_magic_cap,test_tech,test_cache,test_probe}.py`, `README.md`

**Interface** `load_config(Path)` yields normalized absolute asset paths. `extract_cell_lpe(..., ports: Sequence[str])` includes the requested ordered tuple in its identity. Each logical Solve, Sweep, or Optimize run uses a single technology revision. Tasks 5 and 8 consume this revision for replay and probe admission.

- [x] Add `test_solve_accepts_spaced_paths_from_another_cwd`, `test_extraction_key_changes_with_port_order`, `test_changed_transitive_model_invalidates_persistent_session`, and `test_invalid_capacitance_cache_is_rebuilt`. Reproduce the real 50 µm spaced-cache failure. Share a cache between requests for `(X, A, VDD, VSS)` and `(A, X, VDD, VSS)` and assert each `.subckt` order. Include malformed, incomplete, and nonfinite capacitance records. Verify that a mid-run file change prevents publishing a result under the previous identity.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_config.py tests/test_deck.py tests/test_lpe.py tests/test_magic_cap.py tests/test_tech.py tests/test_cache.py tests/test_probe.py -q` and confirm the new failure paths.
- [x] Expand `~` and environment variables, resolve relative assets against the TOML directory, and keep error messages tied to the original config key. Quote model, OSDI, extracted netlist, and GDS paths according to the receiving language. Test each quoting site with the real supported tool. Document how to migrate a config previously based on launch CWD.
- [x] Include port order in a versioned extraction key and avoid reusing derived reduced netlists for an invalidated extraction. Refresh or rebuild technology metadata and file identities once at a logical run boundary. Use immutable inputs or detect a revision change before publication, including transitive includes. Treat invalid capacitance records as cache misses and publish replacements atomically.
- [x] Rerun the targeted command and a real CLI solve from a different working directory with spaced asset and cache paths. Commit the file and cache fixes.

### Task 5 — Make CLI output, setup errors, and strict replay dependable

**Files** `src/longhaul/{cli,config,ngspice,magic_cap,cache,sweep_io,optimize_io}.py`, `tests/{test_cli,test_config,test_optimize_cli,test_sweep_io,test_optimize_io}.py`, `README.md`

**Interface** JSON mode emits a single JSON document on stdout when a result exists. Human progress and diagnostics go to stderr. Cancelled optimize runs exit `130` even before a winner exists. Study provenance includes a versioned run fingerprint alongside the content-based probe identity.

- [x] Add `test_optimize_json_stdout_parses_as_one_document`, `test_cancelled_json_run_without_a_winner_exits_130`, and `test_optimize_rejects_nonpositive_cli_overrides`. Test `spice = 3`, swing percentages `200`, `inf`, and `nan`, and a fake ngspice exiting `42` with useful stderr. Test that a `max_stages`-only change breaks strict study replay and preserves eligible probe cache reuse.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_cli.py tests/test_config.py tests/test_optimize_cli.py tests/test_sweep_io.py tests/test_optimize_io.py -q` to establish failing checks.
- [x] Validate TOML table types, numeric domains, and CLI overrides before scheduling or writing run output. Require a finite swing threshold strictly between 0 and 100. Convert startup tool and filesystem failures to typed errors with the executable or config key, exit status or timeout, bounded stderr, and remediation where available. Apply output stream and exit code rules across commands where applicable.
- [x] Fingerprint the resolved run inputs, including stage scan settings, inherited defaults, grid and sampling behavior, and technology revision. Keep probe identity tied to actual deck contents and dependencies. Handle pre-fingerprint study files with an intelligible replay diagnostic. Keep normal import available for supported older files.
- [x] Rerun the targeted command. Verify `json.loads(stdout)` against the subprocess output. Commit CLI, validation, and replay behavior.

## Phase 2 — Make study results correct

### Task 6 — Separate reference normalization from optimizer eligibility

**Files** `src/longhaul/{optimize,optimize_spec}.py`, `tests/{test_optimize_search,test_optimize_spec,test_optimize_metrics}.py`

**Interface** A candidate identity includes its complete `RouteInputs` and exact `max_tran_ns`. Keep `search(...) -> OptimizeResult`. `best_row(problem, rows, refs)` ranks only candidates eligible to win, with deterministic ties. Task 7 uses the same identity and eligibility.

- [x] Extend `tests/test_optimize_search.py` with `test_singleton_free_drive_never_returns_the_default`, `test_search_probes_an_alternate_width_after_infeasible_reference`, and `test_reported_best_can_improve_by_less_than_move_tolerance`. Require drive `1` from `[1]` even when the external reference drive `4` is faster, a passing width `2` after width `1` fails in a two-point domain, and a `5%` better evaluated result as winner with `tol=0.10`. Test a concrete plane that is valid for one free layer and invalid for the default layer, and restarts that differ only in transition limit.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_optimize_search.py tests/test_optimize_spec.py tests/test_optimize_metrics.py -q` to establish failing cases.
- [x] Validate explicit domain values through typed validators before resolving layers. Report invalid layer names and knobs with the field and value. Treat incompatible combinations of individually valid constraints as candidate-level skips. Choose deterministic in-domain starting candidates. Keep any external reference for normalization and account for its cost separately from selection. Sample numeric alternatives when the reference fails. Use search tolerance for accepting moves. Select the final winner from all eligible, evaluated and scored rows with the full identity as a stable tiebreaker. Report a bounded search that found no feasible design distinctly from a fully exhausted infeasible domain.
- [x] Round-trip categorical lists, numeric lists of exactly three values, numeric ranges and quoted strings through TOML without ambiguity. Reject malformed categorical ranges and provenance with typed diagnostics. Rerun targeted tests and commit the optimizer search fix.

### Task 7 — Present and export the same scored candidates

**Files** `src/longhaul/{optimize,optimize_io,cli}.py`, `src/longhaul/gui/optimize_tab.py`, `tests/{test_optimize_metrics,test_optimize_io,test_optimize_cli,test_gui_optimize}.py`

**Interface** Produce a scored view from `Problem`, `CandidateRow`, and final references with candidate identity, transition and cap outcomes, optional objective, and exact SI metrics. Reuse this view for table, scatter, best selection, CSV, PNG, and HTML. Keep raw SI values in data exports.

- [x] Add a cap-rejected candidate with otherwise excellent delay, a reference with weights `1.0` and `0.5`, and a candidate with `1e-12 J`. Assert exclusion from the feasible Pareto front, an optional score handled by HTML, final CSV score `1.5`, and matching `1 pJ` plot coordinate and axis. In Qt, require populated numeric Drive and Stage count cells and numeric sorting. Test exact row identity for hover and selection on grouped, ringed, and best-point artists.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_optimize_metrics.py tests/test_optimize_io.py tests/test_optimize_cli.py tests/test_gui_optimize.py -q` and confirm the current mismatches.
- [x] Distinguish transition-met from feasible under all caps. Keep rejected rows and reasons available as diagnostics. Use one Pareto calculation for feasible rows and one shared metric-to-display conversion. Use pJ consistently for energy axes and labels. Include tested `max_tran_ns` in Pareto CSV, hover, and the result inspector when it varies. Bind each plot artist to its own candidate IDs and render table integers as text with numeric sort roles.
- [x] Persist raw progress durably, then atomically publish a final scored CSV using frozen references. Keep completed rows on cancellation and distinguish an unavailable score from a valid zero. Make the plot and HTML handle empty or unscored datasets without formatting exceptions. Rerun targeted tests and commit.

### Task 8 — Budget new probes at admission and finish the stage scan correctly

**Files** `src/longhaul/{probe,solve,optimize,cache}.py`, `tests/{test_probe,test_solve,test_optimize_wave,test_optimize_search,test_optimize_cli}.py`

**Interface** Thread a run-scoped ledger through `search`, `solve`, and `simulate` using optional keyword arguments or the existing dependency injection seam. Admission happens for an uncached, unique probe key before its edge decks start. Track unique launches, including failures, separately from cache hits and completed rows. A probe consists of the two edges and any retries.

- [x] Add `test_budget_one_admits_only_one_failing_probe` using four candidates and multiple workers. Add `test_concurrent_limits_share_a_cold_probe` with two limits, the same route and N, and a barrier. Assert only one rise/fall pair launches and both consumers see the same outcome. Cover cancellation of a waiter, cache hits at a spent budget, and partial runs retaining completed candidates. Add stage checks for a fast `N=1` with held larger counts and an even-polarity scan where `N=4` fails and `N=6` passes after odd `N=3`.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_probe.py tests/test_solve.py tests/test_optimize_wave.py tests/test_optimize_search.py tests/test_optimize_cli.py -q` and confirm duplicate launches, missed failure charges, and even-scan behavior before the fix.
- [x] Reserve against the cap atomically when a new probe starts. Share results or failures for concurrent in-process requests for the same key, and preserve atomic publication between processes. A budget-exhausted solve must expose its true stop reason. Stop dispatching speculative N after a winner is certifiable and finish or cancel unneeded work. Certify only when smaller stage counts have definitive outcomes. Retain failed counts and their diagnostic logs across the normal and even scans, and report unresolved lower even counts. Keep chosen `n_stages` distinct from best-effort failure diagnostics.
- [x] Rerun the targeted command with varied worker counts and verify that output counts reconcile with observed launches. Commit the probe admission and stage search work.

## Phase 3 — Redesign the desktop workflows

### Task 9 — Replace Stage transitions with a route schematic and a focused Solve pane

**Files** `src/longhaul/gui/route_diagram.py`, `src/longhaul/gui/{main_window,widgets}.py`, `src/longhaul/model.py` if sharing wire geometry, `tests/test_gui.py`, `README.md`, `docs/images/`

**Interface** `RouteDiagramData.from_result(tech: Tech, result: SolveResult) -> RouteDiagramData | None` derives a data model when the result has a selected probe. The diagram widget displays that model and its stale state. Use `result.route`, `result.n_stages`, `result.probe.stage_length_um`, and `probe.end_kind`, `probe.end_cell`, and `probe.end_fanout` as the topology source. Use `Cell.inverting` for the symbol. Share the existing LEF width and spacing calculations without invoking Magic from the GUI thread.

#### Schematic contract

Draw one left-to-right signal path. Place the actual cell name above each shown triangle. Give an inverter a small output bubble. Put Stage 1, Stage 2, and the final stage below their symbols as appropriate. Draw all stages when they fit. For long routes show the first stages, an explicit omitted stage range, and the last stage. Put layer and physical length on a representative interconnect span, and show the common width, spacing, reference layers, and via cuts in one compact line. The diagrams below use a plain-text stand-in for triangles and the dashed vertical boundary.

```text
sg13cmos5l_buf_4            sg13cmos5l_buf_4          sg13cmos5l_buf_4                 sg13cmos5l_buf_4
A ──▷── Metal4 · 416.7 µm ──▷── … stages 3–11 … ────▷── Metal4 ────────────────┆ B ──▷
    Stage 1                 Stage 2                  Stage 12                        End load

sg13cmos5l_inv_4              sg13cmos5l_inv_4         sg13cmos5l_inv_2                 sg13cmos5l_inv_2
A ──▷○── … stages 2–4 … ─────▷○── Metal4 · 300 µm ───▷○───────────────────────┆ B ──▷○
    Stage 1                   Stage 5                 Restorer                        Fanout × 3
```

| Selected probe | Position of B and dashed line | End treatment |
| --- | --- | --- |
| `end_load` | At the end-load input, after the last route span | Show the actual load cell after B. Its input loading is included in the simulation. Its output is beyond the measured path. |
| `restorer` | At the restorer output, after the inversion bubble | Show the restorer in the timed path and the note **End load replaced by restorer** when that load was requested. Show the actual configured restorer fanout after B. The normal end-load symbol is omitted. |
| `open` | At the end of the last span | End at B. No receiver symbol. |
| No selected probe | No confirmed stage count or final topology | Keep the previous schematic clearly labeled as previous, or show an awaiting-result state. Never infer a successful polarity repair from the config alone. |

Real examples from the review use standard Vth and Metal4, with `0.20 µm` width, `0.21 µm` spacing, Metal3 below, TopMetal1 above, and one via cut. The buffer route is 5000 µm, `buf_4`, 0.50 ns limit, 12 stages, 11 repeaters, and a `buf_4` end load. The restoration route is 1500 µm, `inv_4`, 0.40 ns limit, `polarity.policy = "restorer"`, 5 route stages and an `inv_2` restorer driving three `inv_2` loads. A result with unresolved odd inversion retains its warning and shows the actual selected end structure.

- [x] Add `test_route_diagram_end_load_boundary`, `test_route_diagram_open_boundary`, `test_route_diagram_restorer_replaces_load`, `test_route_diagram_unfixed_odd_inverter`, and `test_route_diagram_tracks_result_revision`. Assert node order, exact labels, cell types and fanout, length per span, omitted stage range, and that a failed or stale result cannot look current. Replace the tests specific to the removed stage chart with schematic tests. Assert the worst stage and edge remain visible in the summary and the per-stage measurements remain in JSON.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui.py -q -k 'route_diagram or results_tabs'` and verify the old UI fails these requirements.
- [x] Create the palette-aware Qt schematic with accessible labels using the data model above. Place it at the top of the Solve results pane, visible in both Results and Waveform. Use a resizable side-by-side layout. Put Length, Cell, Drive, Layer, and Transition limit at the top of the input pane. Put geometry, coupling, load, and supply settings under **Advanced**, with exact numeric fields and sliders where useful. Keep a single primary **Run solve** action with an **Auto update** option for interactive tweaking. When enabled, auto update debounces and submits the latest valid snapshot. Group delay, worst transition, repeater count, energy per cycle, and area. Show the limit, worst stage, and edge alongside worst transition. Move the remaining registry metrics to **Details**. Remove the Stage transitions tab and its README references.
- [x] At 1000×650 and 1440×900, open Solve and resize the splitter with both themes. Confirm primary inputs and Run remain reachable by keyboard, long labels and stage counts fit, and the schematic stays visible above the selected result view. Rerun `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui.py tests/test_outputs.py -q` and commit the Solve redesign.

### Task 10 — Make waveform timing legible and theme-consistent

**Files** `src/longhaul/gui/main_window.py`, `src/longhaul/sweep_plot.py` if sharing palette helpers, `tests/test_gui.py`, `docs/images/waveform.png` when available

**Interface** Render the accepted result's waveform and threshold crossings from the same result data as the schematic. Use ns and V for the axes and explicit units for delay labels.

- [x] Extend `test_the_delay_markers_sit_at_the_input_crossing_plus_the_delay` and add cases for a missing crossing, coincident midpoint and target thresholds, inverted arrival, and dark palette. Assert the bracket endpoints and a single threshold entry at a 50% swing target. Assert missing data produces an informative state and no invented crossing at zero.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui.py -q -k 'waveform or delay_markers'` and confirm the new requirements fail on the old rendering.
- [x] Mark input and arrival crossings, show the delay between them and offset text away from the curves. Derive arrival direction from the chosen result and tag the corresponding node B. Use distinct line styles and direct labels where helpful. Merge coincident thresholds numerically. Apply one shared Qt-derived light and dark plot style across Solve, Sweep, and Optimize. Keep meaningful axis labels and stale context in empty and pending states.
- [x] Rerun waveform tests and capture both themes at 1000×650. Check edge labels, units, plot contrast, and no overlap. Commit the waveform changes.

### Task 11 — Make Sweep's plan, geometry, run, and plots visible together

**Files** `src/longhaul/gui/sweep_tab.py`, `src/longhaul/{sweep,sweep_spec,sweep_plot,sweep_io}.py`, `tests/{test_gui_sweep,test_sweep_spec,test_sweep_plan,test_sweep_run,test_sweep_plot}.py`, `README.md`

**Interface** Plans and runs retain independent `SweepSpec` snapshots. Preserve compatibility with existing studies and exports. `preview(tech, plan) -> PlanPreview` uses an indexed history and runs off the GUI thread through a cancellable or discardable preview request. A preview with the wrong revision is discarded.

- [x] Add a layer sweep over Metal2, Metal1, and Metal3 with concrete ground plane Metal1. Assert the Metal1 case is skipped with a reason. Test the analogous over-layer case. Assert edited controls cannot relabel or export a prior run as current. At 1200×760 with four metrics, assert the plot grid width fits. With 500 routes and 10,000 history records, assert a scheduled UI heartbeat completes during preview and the history is indexed once instead of rescanned per route.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui_sweep.py tests/test_sweep_spec.py tests/test_sweep_plan.py tests/test_sweep_run.py tests/test_sweep_plot.py -q` and confirm the incorrect fallback and layout behavior.
- [x] Use a primary axis picker, explicit Range and List modes for numeric axes, and typed categorical choices. Put **Add grouping** behind the first axis. Keep fixed values in a compact summary with edit controls and a visible **Use Solve route** import. Start new studies with Delay selected, preserve loaded selections, and let users add metrics. Put routes, plotted points, cache estimate, elapsed time, and skips beside **Run sweep** and keep run/cancel visible. Show the actual fixed plane and over layer and the resolution of any relative rules. Mark concrete incompatible combinations skipped. If a fallback is offered, it must be an explicit option visible in the plan and output.
- [x] Index the solve-history records by settings and route. Calculate any history-based preview off the UI thread. Store the run inputs with its plots and label a separate draft when configuration changes. Use a width-based plot column count, remove empty legend space, and provide an explicit **Enlarge** action while preserving named outputs. Export the run snapshot, including partial output on cancellation and provenance. Keep completed valid exports coherent if a later run fails.
- [x] Rerun the targeted command. Check 1000×650 and 1200×760, including a live run, a skipped combination, completed plots, and export after editing the draft. Commit Sweep's redesign.

### Task 12 — Make Optimize usable from setup through applying a result

**Files** `src/longhaul/gui/{optimize_tab,widgets}.py`, `tests/test_gui_optimize.py`, `README.md`, `docs/images/optimize-tab.png` when available

**Interface** Use the problem snapshot from Task 3, the job lifecycle from Task 2, and scored candidate view and IDs from Task 7. Apply a selected candidate with the exact route and limit via `show_route`.

- [x] Add GUI checks for always-visible Run and Cancel controls at 1000×650, choosing **Minimize delay**, entering optional caps, separate numeric list and range editors, and **Apply selected** after a sort. Check a cancelled run retains completed rows, capped rows expose the rejection reason, selected rows and points agree, and a newer table batch does not reset selection. Benchmark a representative study view and check that UI events can interleave with wave updates.
- [x] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_gui_optimize.py -q` and verify the new checks detect the current layout and update behavior.
- [x] Keep the action row and progress visible. Open with **Minimize delay** and optional caps, with expandable controls for weighted objectives and search tuning. Display the imported or loaded base geometry. Use a typed **Locked / Search** field for each knob, including transition limit, and an explicit list or range mode. Show a best-candidate summary with base deltas and units above the table. Add **Apply selected** beside the table and keep named **Apply best** available when a best candidate exists. Pair selection and plot highlights by candidate ID. Use visible reasons or filters to inspect rejected and failed candidates.
- [x] Coalesce updates across waves, keep stable selection and sort state, and compute Pareto flags once per displayed update. Render the chart and table at a bounded rate. Preserve the accepted study snapshot while a new draft is edited. Rerun the Qt signals, sorting, load, cancel, and apply tests. Inspect a populated run at 1000×650 and 1440×900 in both themes, then commit.

### Task 13 — Document installation and verify the product through its normal entry points

**Files** `README.md`, `docs/images/`, `pyproject.toml`, `uv.lock` when dependency resolution changes, focused smoke coverage in `tests/`

- [x] Establish a clean installation smoke check in a separate environment. Check that the command can find a compatible `open-eda-file-tools` dependency, that sample configs are obtainable, and that the reducer can be built or located. Report the dependency source in the instructions. Use an available pinned distribution or a reproducible installation from paired pinned sources. Keep the existing editable sibling workflow available for development.
- [x] Keep basic CLI setup and solve paths free of eager Qt and plotting imports. Separate installation extras where supported by the dependency distribution. Update the GUI section, supported input and output examples, progress and budget terminology, and config path rules. Replace the obsolete Stage transitions documentation with the schematic and current GUI captures. Keep the model and per-stage export documentation.
- [ ] Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q -m 'not slow'`, followed by `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q` with the full prerequisites. Run `git diff --check`. Verify each smoke scenario below using the real CLI and the desktop entry point. Commit the documentation and installation changes when these checks pass.

## Handoff acceptance checklist

- [ ] Start from `longhaul check --config configs/sg13cmos5l_slow.toml` and `longhaul gui --config configs/sg13cmos5l_slow.toml`. Use a temporary XDG cache. Exercise the screen at 1000×650 and 1440×900 in light and dark palettes, with keyboard-only access to the primary controls.
- [ ] Solve the 5 mm buffer route. Verify the measured route ends at the dashed line before the load, every shown gate has the correct name, the per-span wire data matches the result, and the summary shows the worst transition against its limit. Toggle the end load off and rerun to see the open end. Use a disposable config with the restorer policy for the 1.5 mm inverter example and verify the boundary after the restorer and before its fanout. Keep the regular config and local user working files intact.
- [ ] Modify the route during a solve, fail a subsequent solve, and cancel during cold preparation. Inspect the result, clipboard, waveform, and diagram throughout. Start a study and switch tabs. Confirm the run remains owned by its originating mode and can be cancelled or closed cleanly.
- [ ] Run a Sweep with four selected metrics and a concrete layer conflict. Check the preview, responsive plots, skipped reason, and export. Change the draft after the run and verify export still identifies the completed run. Load a saved study with changed stage-scan settings and check strict replay.
- [ ] Open Solve at 3 mm, then load the shipped 5 mm problem in Optimize. Verify the study uses 5 mm, a capped candidate appears with its rejection reason, the selected candidate's score matches export, and **Apply selected** submits precisely its values. Confirm a narrow allowed drive range, budget exhaustion, and JSON-only CLI output.
- [ ] Verify a real spaced-path solve from outside the repository, a warm cache hit, and a fresh result after a model dependency changes. Record the targeted and full-suite results, the real PDK scenarios exercised, and the screenshots. Identify any acceptance step that an unavailable external dependency prevented.

## Final review notes

- The clean-install smoke builds both pinned projects, runs the bare CLI from outside the checkout with a spaced cache path, checks JSON and Pareto CSV, and starts the installed Qt application after adding the extras.
- A real offscreen Qt session exercised the 5 mm buffer with and without its load, the 1.5 mm inverter with a restorer, the layer sweep and its exported snapshot, and the capped and uncapped optimizer. The optimizer applied the winning candidate with Auto update disabled. The refreshed screenshots in `docs/images/` show the implemented application.
- The final regression pass also covers speculative solver cleanup, cancelled reruns, tool wrappers with descendant processes, replaced extraction inputs, spaced asset names, exact numeric input, and cached candidates later in a wave after the budget is spent.
- The full pytest suite passed 960 tests, including the real simulator cases. The focused GUI run passed 194 tests. A keyboard-driven 1000×650 Solve submitted a typed `0.47 ns` transition limit unchanged. The staged changes passed `git diff --cached --check`.

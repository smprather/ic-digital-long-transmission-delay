# Plane Prechecks and Sparse Plane Pairs (#19) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Once a sweep or optimizer run starts, the wire-RC backend raises nothing, in any case (the user, 2026-12-13: "when the sweep or opt runs, there should be NO rc backend errors under any circumstances"). Every rejection happens at plan time. The pieces:
- The optimizer drops candidate layers that cannot use the locked below/above rule before searching.
- A backend can say which (below, above) pairs exist for a layer, and every path refuses a missing pair up front.

**Architecture:**
- One optional hook, `WireRCBackend.supports_plane_pair`, defaulting to True.
- One model helper, `plane_pair_supported`, which `validate_route`, `sweep.layer_rules`, `Problem._layers_matching_neighbors`, the Solve tab combos and the load-time `_check_planes` all ask.
- The optimizer filter resolves relative rules per candidate layer, using the same functions the route builder uses.

**Tech Stack:** Python 3.14+, PyQt6, pytest (at most `-n 8`), ty, ruff.

**Spec:** GitHub issue #19 (`gh issue view 19`). The hook's name and signature are adopted as written. The Solve tab and the load-time check are my additions, for the reason in decision 4.

## Global Constraints

- The hook is exactly `supports_plane_pair(self, stack: LayerStack, layer: str, below_layer: str, above_layer: str) -> bool`, defaulting to `True`. It receives resolved planes: `"FOX"` or a metal below, `"none"` or a metal above.
- A backend without the hook, or one with no plane hooks at all, behaves exactly as today: messages, grids, golden decks.
- Spaces only, never tabs. Use `uv run`. No new ty findings. ruff clean on touched lines.

## Decisions (mine, final)

1. **Model helpers** in `model.py`:
   - `plane_pair_supported(stack, layer, below, above, wire_rc_backend=None) -> bool` returns True when there is no backend, or when `supports_over_under_planes()` is False. Otherwise it returns `bool(backend.supports_plane_pair(...))`.
   - `paired_above_choices(stack, layer, below, wire_rc_backend=None) -> tuple[str, ...]` returns the `above_choices` that pair with `below`, in their order.
   - `paired_below_choices(stack, layer, wire_rc_backend=None) -> tuple[str, ...]` returns the `below_choices` that pair with at least one above choice.
2. **`validate_route`.** The pair check runs after both single-plane checks pass, with two messages:
   - the below plane pairs with nothing: `below_layer: 'Metal2' pairs with no above plane on Metal3 in the <name> backend`;
   - otherwise: `above_layer: 'Metal5' does not pair with below_layer 'Metal2' on Metal3 in the <name> backend; with Metal2 below it offers Metal4, none`.
3. **Sweep.** `layer_rules`: when both of a layer's rules resolve but the pair is unsupported, the layer gets the decision 2 message as its above reason. It is skipped and reported the way an unusable rule is today. Swept below/above axes stay per-route: `validate_route` skips the point with the decision 2 reason.
4. **Optimizer.** `_layers_matching_neighbors` keeps a candidate layer only when all three hold:
   - its resolved below is in `below_choices`;
   - its resolved above is in `above_choices`;
   - the pair is supported.

   Resolution:
   - relative rules go through `resolve_below` / `resolve_above`;
   - `"fox"` normalizes to `"FOX"`;
   - a concrete metal is used as is.

   The `PlanError` for an empty grid names the rules and the first two dropped layers with their reasons. Drop the docstring claim that relative rules drop nothing.
5. **Solve tab** (my addition: a sparse table otherwise lets the GUI offer pairs it then refuses):
   - The below combo lists `paired_below_choices`, and the above combo lists `paired_above_choices` for the current below.
   - Changing the below or the layer re-filters the above combo. The current above is kept if offered; otherwise it falls back to the first offered (nearest).
6. **Load-time check** (`tech._check_planes`): for each layer, a below choice that pairs with no above, or an above choice that pairs with no below, is a `ConfigError` naming the backend, the layer and the dead choice. A dead choice can only come from inconsistent backend tables, and it would otherwise show up as an empty combo.

## Review Focus

- An optimizer run with `below_layer = "fox"` and a free layer on a backend without FOX on upper metals: those layers are dropped before the search, and the search runs on the rest.
- The same with every candidate dropped: a `PlanError` naming why, not an empty search.
- The Solve tab on a sparse layer: switching below to a plane with a single paired above selects that above.
- A sweep over `layer` where one layer's pair is missing: that layer is skipped with the decision 2 reason and the sweep runs.
- A backend with plane hooks but no pair hook: identical behavior to #17.

---

### Task 1: Hook, model helpers, validate_route, load check

**Files:**
- Modify: `src/longhaul/wire_rc.py` (hook and docstring)
- Modify: `src/longhaul/model.py` (decisions 1–2)
- Modify: `src/longhaul/tech.py` (`_check_planes`, decision 6)
- Modify: `tests/helpers.py`: extend `PlaneChoiceBackend` with an optional `pairs: dict[str, set[tuple[str, str]]]`. A layer missing from the dict allows every pair.
- Test: `tests/test_model.py`, `tests/test_tech.py`

**Interfaces:**
- Produces: `plane_pair_supported`, `paired_above_choices`, `paired_below_choices` (decision 1 signatures). Tasks 2 and 3 use them.

- [ ] **Step 1: Write the failing tests.** Use the issue's example: Metal3 offers belows `Metal2, Metal1` and aboves `Metal4, Metal5`, and only the pairs `(Metal2, Metal5)` and `(Metal1, Metal4)` exist. Assert:
  - each helper's output;
  - `validate_route` accepts both existing pairs and refuses `(Metal2, Metal4)` with the decision 2 message;
  - a below that pairs with nothing gives the other message;
  - a backend without the pair hook accepts every combination of offered planes;
  - `load_tech` refuses a backend whose below choice pairs with nothing.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** The tests pass.

### Task 2: Sweep and optimizer prechecks

**Files:**
- Modify: `src/longhaul/sweep.py` (`layer_rules`, decision 3)
- Modify: `src/longhaul/optimize_spec.py` (`_layers_matching_neighbors`, decision 4)
- Test: `tests/test_sweep_plan.py`, `tests/test_optimize_search.py`

- [ ] **Step 1: Write the failing tests:**
  - An optimizer `fox` rule with a free layer on a backend without FOX on the upper layers: the layer grid excludes them before any search, so a counting search function sees none of their points.
  - A relative `one_above` rule with a pair-restricted layer: that layer is dropped.
  - Every candidate dropped: a `PlanError` naming the rules and reasons.
  - A sweep over layer with one pair missing: that layer is in `skipped` with the decision 2 reason.
  - The default backend: grids and skips identical to today. Use existing tests unchanged.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full suite on the staged tree (`-n 8`), golden decks unchanged.

### Task 3: Solve tab combos and docs

**Files:**
- Modify: `src/longhaul/gui/main_window.py` (`_refresh_layer_choices` and the below combo's change handler, decision 5)
- Test: `tests/test_gui.py`
- Modify: `README.md`: extend the site-backend `below_layer_choices` bullet with one or two sentences on `supports_plane_pair`, covering the default, what it receives, and where a missing pair is refused or filtered.

- [ ] **Step 1: Write the failing GUI test** with the Task 1 backend:
  - on Metal3 the below combo lists `Metal1, Metal2`;
  - selecting `Metal2` makes the above combo list only `Metal5` and select it;
  - selecting `Metal1` lists only `Metal4`.
- [ ] **Step 2:** Run and see it fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** The full suite passes. Report to `<scratchpad>/muse/plane-pairs-report.md`. Do not commit.

### Task 4: RC precheck by evaluation (the guarantee)

Tasks 1–3 catch the structural cases: offered planes, and pairs. Task 4 catches everything else a backend can refuse: a width or spacing outside its table, a density it lacks, a value that is not positive and finite.

**Decisions (mine, final):**

7. **Geometry key.** A wire's RC depends only on `(layer, width_um, spacing_um, below_layer, above_layer, below_density, above_density)`, where a density is normalized to 1.0 when its plane is FOX/none or the backend does not support density. PVT and cfg are fixed per Tech.
8. **What gets evaluated.**
   - Every **tool-free** backend (`requires_tools == False`: site lookups, analytical) is evaluated: `rc_per_um` plus today's first-use value checks, for every distinct geometry the plan can reach.
     - Sweep: every planned route.
     - Optimizer: the product of the RC-relevant knob grids (layer, width_factor, spacing_factor, below/above density), with locked values and the resolved plane rules. Every knob's `Grid.values` is explicit, so the set is finite.
   - **Magic** (`requires_tools`) is not evaluated. Each check would be an extraction, and Magic models any geometry that passes the LEF and plane checks. Its failures are tool failures, which the run reports as today.
9. **Memo.**
   - A thread-safe memo on `Tech`, keyed by geometry, holds an `RCPerUm` or a refusal reason.
   - It is shared by `for_run` copies and cleared when `begin_run` moves the revision.
   - `wire_from_backend` takes the memoized RC, so a run never calls a tool-free backend for a geometry the precheck didn't already answer. The guarantee holds by construction.
10. **Refusals.**
    - Sweep: the route is skipped at plan time with `wire RC: <backend name>: <exception type>: <message>`, reported with the other skips; the GUI's live plan view shows it before Run. If every route is refused, it is a `PlanError`.
    - Optimizer: a refused geometry makes its candidates infeasible before the search. The candidate evaluator looks the key up and records it infeasible with the reason, never calling the backend. A layer with no usable geometry is dropped from the layer grid. If nothing is left, it is a `PlanError` with the first reasons.
11. **When.** It runs inside planning (`plan_sweep`, and the optimizer's problem and grid build), so the GUI previews show refusals. The memo makes repeat previews free.

**Files:**
- `src/longhaul/tech.py` (memo)
- `src/longhaul/model.py` (`wire_from_backend` consults it; a `rc_precheck(tech, geometries) -> dict[key, str]` helper)
- `src/longhaul/sweep.py`, `src/longhaul/optimize_spec.py` / `optimize.py` (decision 10)
- Tests next to the Task 2 ones.

**Tests:** use a `PlaneChoiceBackend` variant whose `rc_per_um` raises `KeyError` for `width_um` above a limit on one layer, and counts its calls.
- A sweep over width_factor crossing the limit: the points above it are skipped at plan time with the reason. During the run the counting backend gets no new calls, and the run completes.
- An optimizer with width free across the limit: those candidates are infeasible before the search, the search completes, and the backend gets no calls during the search.
- A backend returning NaN capacitance for one geometry: refused at plan time the same way.
- A Magic tech: no precheck calls, behavior unchanged (existing tests).
- Measure and report the first-plan cost for a 100k-geometry optimizer grid on the test backend. I'll decide on a cap from that number.

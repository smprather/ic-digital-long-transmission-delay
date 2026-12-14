# Backend Plane Choices (#17) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A wire-RC backend can say which below/above reference planes each routing layer offers (no FOX on upper metals, non-adjacent metals), and every place that offers or validates a plane honors it.

**Architecture:** Two optional hooks on `WireRCBackend` return `None` (today's adjacent choices) or the layer's own tuple. `model.below_choices` / `model.above_choices` gain a `wire_rc_backend=None` argument and become the single source of truth; the Solve tab, `validate_route`, the sweep's per-layer rules and the optimizer's knob checks all ask them.

**Tech Stack:** Python 3.14+, PySide6, pytest (xdist, at most `-n 8`), ty, ruff.

**Spec:** GitHub issue #17 (`gh issue view 17`). Its proposed API is adopted as written. This plan extends it to the sweep and optimizer paths, which the issue does not name.

## Global Constraints

- Hook names and signatures exactly as in #17: `below_layer_choices(self, stack: LayerStack, layer: str) -> tuple[str, ...] | None` and `above_layer_choices(...)`, both returning `None` by default.
- A backend that does not override them behaves exactly as today: messages, choices, sweep and optimizer behavior, golden decks.
- A `supports_over_under_planes() == False` backend keeps its FOX/none-only path; the hooks are not consulted for it.
- Spaces only, never tabs. Every Python run goes through `uv run`. No new ty findings. ruff clean on touched lines.

## Decisions (mine, final)

1. **Normalize, then validate.** `below_choices` / `above_choices` put a backend's tuple into stack order: below is `FOX` first (if offered), then metals from lowest to highest; above is metals from lowest to highest, then `none` last (if offered). So `belows[-1]` and `aboves[0]` are always the nearest planes. A backend tuple is refused with `ConfigError` naming the backend and the layer when it is empty, names a layer not in the stack, names a layer on the wrong side (at or above the route for below, at or below it for above), or spells `FOX`/`none` any other way.
2. **Relative rules are unchanged.** `one_below` is still the adjacent layer and `fox` is still FOX. What changes is that the resolved plane must be one of the layer's choices. A rule the backend does not offer on a layer is unusable on that layer, exactly as an explicit non-adjacent layer name is today.
3. **Messages.** The default (no hook) keeps today's wording, because tests pin it. When a backend supplies the tuple, the message is `below_layer: 'Metal3' is not offered below Metal7 by the <name> backend; choose one of Metal4, Metal5, Metal6`, and the same for above.
4. **Solve tab fallback** (#17's last bullet): when the current value is not offered, keep `FOX`/`none` only if they are offered; otherwise take `belows[-1]` / `aboves[0]`.
5. **No load-time change.** `_check_defaults` stays backend-free, because the backend is built after `_metadata`. A config default the backend refuses surfaces where it does today: the GUI falls back, the CLI refuses with the message from decision 3.
6. **Magic and analytical are untouched.** Non-adjacent planes on Magic are out of scope.

## Review Focus

- A backend offering no FOX on the top metal: the Solve tab opens on that layer without an error, and the below combo shows only metals.
- A sweep over `layer` with `below = "fox"` on that backend: the upper layers report their reason the way today's unusable rules do; the sweep does not crash.
- An optimizer `free.below_layer = "all"` on that backend: FOX is infeasible on the upper layers and the search goes on.
- A backend returning `("Metal3", "FOX")` (unordered): it still works, in stack order.
- A backend returning `("Metal9",)` as a below choice for Metal4: `ConfigError` naming the backend, not a KeyError.

---

### Task 1: Hooks, model, validate_route, Solve tab

**Files:**
- Modify: `src/longhaul/wire_rc.py`: the two hooks on `WireRCBackend`. Update the class docstring and the `below_layer`/`above_layer` arg docs, which say "adjacent".
- Modify: `src/longhaul/model.py`: `below_choices(stack, layer, wire_rc_backend=None)`, `above_choices(...)`, `validate_route`.
- Modify: `src/longhaul/gui/main_window.py`: `_refresh_layer_choices`.
- Test: `tests/test_model.py`, plus the GUI test file that covers `_refresh_layer_choices` (find it with grep).

**Interfaces:**
- Produces: `below_choices(stack: LayerStack, layer: str, wire_rc_backend: WireRCBackend | None = None) -> tuple[str, ...]` and `above_choices(...)` with the same signature. Task 2 calls these.

- [ ] **Step 1: Write the failing tests.** Add a fake backend in tests (reuse the site-backend helper in `tests/helpers.py` if one fits) whose hooks return per-layer tuples. Assert:
  - an unordered tuple comes back in stack order (decision 1);
  - each invalid tuple raises `ConfigError` (decision 1);
  - `validate_route` accepts a non-adjacent offered plane and refuses FOX on a layer that does not offer it, with the decision 3 message;
  - a backend with no hooks gives exactly today's tuples and messages.

  GUI tests:
  - the below combo lists only metals on a no-FOX layer;
  - switching to that layer from a FOX route selects `belows[-1]`;
  - switching back keeps FOX.
- [ ] **Step 2:** Run the tests and see them fail.
- [ ] **Step 3:** Implement. `validate_route` passes its `wire_rc_backend` to both choice functions. The Solve tab passes `self.tech.wire_rc_backend`.
- [ ] **Step 4:** `uv run python -m pytest -q -n 8 tests/test_model.py tests/test_layer_density.py <gui test file>` passes.

### Task 2: Sweep and optimizer honor the choices

**Files:**
- Modify: `src/longhaul/sweep.py`:
  - `_below`, `_above` and `layer_rules`, to take the backend;
  - `_full_list` for `below_layer`/`above_layer` when a single layer is fixed;
  - the callers in `plan_sweep` and `_check_rules`.
- Modify: `src/longhaul/optimize_spec.py`: `_domain_check` for `below_layer`/`above_layer`, and the `"all"` grids.
- Test: `tests/test_sweep*.py` and `tests/test_optimize*.py` (wherever today's rule and plane tests live).

**Interfaces:**
- Consumes: `below_choices` / `above_choices` from Task 1.

- [ ] **Step 1: Write the failing tests** with the Task 1 fake backend:
  - Sweep over `layer` with `below = "fox"`: the no-FOX layers carry a reason, surfaced the way an unusable rule is today.
  - Sweep with `below = "<non-adjacent offered metal>"` on a fixed layer: accepted.
  - Sweeping `below_layer` as an axis on a fixed layer: its values are that layer's choices.
  - Optimizer `free.below_layer = "all"`: points with FOX on a no-FOX layer are infeasible, not an exception.
  - Optimizer explicit `"Metal3"` on a layer that does not offer it: infeasible on that layer.

  First read how today's code treats an unusable rule and an invalid route in each path, then pin the same treatment.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement. Where a layer is known, ask `below_choices(stack, layer, backend)`. Where only a rule or name is checked without a layer (`_domain_check`), keep today's spelling check: a name must be FOX, a stack layer or a rule. The per-layer check then happens when the route is built.
- [ ] **Step 4:** The full suite passes on the staged tree: `uv run --quiet --project <staged> python -m pytest -q -n 8 -p no:cacheprovider -rfs`. Golden decks are unchanged.

### Task 3: Docs

- [ ] README, in the section on site wire-RC backends (`rc.backend = "module:callable"`): one short paragraph on the two hooks, the None default, the stack-order normalization, and what the GUI, sweeps and the optimizer do with a plane that is not offered.
- [ ] Report to `<scratchpad>/muse/plane-choices-report.md`: what changed, each test added, suite result, ty/ruff status. Do not commit.

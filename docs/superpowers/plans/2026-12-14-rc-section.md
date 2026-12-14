# RC Section in the Solve Results Implementation Plan

**Goal:** The Solve results (GUI panel and CLI summary) get an **RC** section showing
the route's raw and effective wire capacitance, for the whole route and per stage, with
the over/under/coupling/substrate composition, and the resistance per stage.

**Architecture:** Every number is a registry entry in `outputs.py`, so the panel, CLI,
JSON and sweep CSV agree. The facts come from `RouteFacts`, which gains the raw per-um
cap components. Wire-RC backends may report how their ground cap splits into under,
over and substrate through three new optional `RCPerUm` fields. Magic and the analytic
backend fill them; a site backend that doesn't gets one "over + under" row.

**Tech stack:** Python, PySide6 panel (existing), pytest. Run everything with `uv run`.
Indent with spaces. No new ty or ruff findings against HEAD. Do not commit.

## Definitions (exact; use this wording in labels and tooltips)

- **Raw C:** the wire capacitance as extracted at the route's geometry and densities,
  before the cap multiplier. It is coupling + under + over + substrate.
- **Effective C:** what the simulation uses.
  - Lumped probe: raw x cap multiplier, on every component (that is what `model.py`
    does today).
  - Active probe (`result.probe.mode == "active"`): ground components x cap
    multiplier, plus coupling as extracted. The deck couples to explicit neighbor
    wires, unscaled (see `active_deck.py` `couple_half`).
- **Under:**
  - below layer is a metal: the cap to that layer's stripes at its density (Magic
    `down_af`);
  - below layer is FOX: everything below, i.e. down + substrate, labeled as FOX.
- **Over:** the cap to the above layer's stripes at its density (Magic `up_af`). Zero
  and hidden when the above layer is "none".
- **Substrate:** only when the below layer is a metal: the cap that reaches the
  substrate through the gaps between that layer's stripes (Magic `sub_af`).
- **Per stage:** route value x (1 / n_stages) for the solved N.

## Task 1: the split reaches RouteFacts

**Files:** `src/longhaul/wire_rc.py`, `src/longhaul/model.py`, tests in
`tests/test_wire_rc.py` / `tests/test_model.py` (whichever hold the existing tests).

- `RCPerUm` gains `c_below_f_per_um: float | None = None`,
  `c_above_f_per_um: float | None = None` and `c_sub_f_per_um: float | None = None`.
  Either all three are None, or all are set and sum to `c_ground_f_per_um`.
  - Magic backend: below = down, above = up, sub = sub, each x the scale it already
    applies.
  - Analytic backend: below = ground, above = 0, sub = 0. It only allows FOX below.
- `wire_from_backend` validates the split:
  - some set and some None, or a sum off by more than 1e-6 relative, raises
    `ConfigError(f"wire RC backend {name}: under + over + substrate cap must equal the ground cap")`.
- `WireModel` gains the three fields scaled by the cap multiplier, like
  `c_ground_f_per_um`, plus `cap_multiplier: float`. Defaults: None and 1.0, so other
  constructors keep working. Set them in both `wire_model` and `wire_from_backend`.
- `RouteFacts` gains:
  - `cap_multiplier: float`;
  - `c_couple_raw_f_per_um: float`;
  - `c_ground_raw_f_per_um: float`;
  - `c_below_raw_f_per_um`, `c_above_raw_f_per_um`, `c_sub_raw_f_per_um`
    (`float | None`);
  - `via_down_ohm: float` (middle stages);
  - `n_stages: int`;
  - `stage_input_cap_f: float` (the repeated cell's input pin cap);
  - `end_kind: str`.
  - Raw = scaled / multiplier, except coupling, which comes from
    `c_couple_unscaled_f_per_um`. Give every new field a default, so `asdict` JSON
    gains keys and loses none.
- Tests:
  - `test_magic_split_sums_to_ground` (demo config, Magic backend);
  - `test_analytic_split_is_all_under`;
  - `test_a_partial_or_inconsistent_split_is_refused` (fake backend);
  - `test_a_backend_without_a_split_still_works` (all None, facts' split None).
- **Probe keys must not change:** compute the demo probe key (lumped, rise) on HEAD
  and after the change; they must be equal. Report both.

## Task 2: the RC registry group

**Files:** `src/longhaul/outputs.py`, `tests/test_outputs.py`.

Add a group `"rc"`, placed right before `"wire"`. Group headings are
`group.capitalize()` today; add `GROUP_TITLES = {"rc": "RC"}` with a
`group_title(group)` used everywhere a heading is printed (panel and CLI).

Entries, in this order. All are `unit="F"` or `"ohm"`. Plottable only where marked P.

| name | label | value |
|---|---|---|
| `c_raw_total_f` (P) | `Raw C, route` | raw per um x length |
| `c_total_f` (P, existing name, moved here) | `Effective C, route` | effective per um x length |
| `c_raw_stage_f` (P) | `Raw C / stage` | raw route / N |
| `c_stage_f` (P) | `Effective C / stage` | effective route / N |
| `c_couple_stage_f` | `  Coupling, both sides` | effective coupling / stage |
| `c_below_stage_f` | `  Under: {below} at {d}%` or `  Under: FOX` | effective under / stage |
| `c_above_stage_f` | `  Over: {above} at {d}%` | effective over / stage; None when above is none |
| `c_sub_stage_f` | `  Substrate, through the gaps below` | effective substrate / stage; None when below is FOX |
| `c_ground_stage_f` | `  Over + under` | effective ground / stage; only when the backend gives no split (else None) |
| `load_stage_f` (P) | `Load / stage` | effective C / stage + `stage_input_cap_f` |
| `r_stage_ohm` (P) | `Wire R / stage` | R per um x length / N |
| `via_r_stage_ohm` | `Via R / stage` | `via_up_ohm + via_down_ohm` |

- Labels with layer names and densities come through `label(output, result)`, like
  `_ACTIVE_LABELS`, from `result.route`. Densities print as `{100*d:g}%`. The static
  `Output.label` is the generic form (`Under`, `Over`) for CSV headers and plot titles.
  The two-space indent marks the four component rows as parts of `Effective C / stage`.
  If the panel strips leading spaces, keep the indent anyway; the test pins it.
- Tooltips (`detail`):
  - each of the four C rows lists its own components, in the same order and wording
    as the rows, at its own scale (raw or effective, route or stage);
  - effective rows add the line `x {m:g} cap multiplier on every component` (lumped),
    or `ground x {m:g} cap multiplier; coupling as extracted: the active deck
    simulates the neighbors` (active);
  - `Load / stage`: `wire {x} + next cell input pin {y}; the last stage drives
    {end description}`, using the end facts. Open end: `the last stage drives no
    pin`;
  - `Wire R / stage`: `{R/um} ohm/um x {stage length} um, at {T} C`;
  - `Via R / stage`: `up {a} + down {b}`, then
    `last stage: up {a} + down {c} to the {end cell}` or
    `last stage: up {a} only (open end)`.
  - Format values with the registry's own number formatting (3 significant digits,
    SI prefix).
- The `wire` group:
  - loses `c_total_f` (moved to rc);
  - `r_total_ohm` stays in the registry (CSV/JSON/sweep compatibility) but is not
    listed in the panel or CLI. Add `listed: bool = True` to `Output`, and have
    `shown()` return False when it is False. The user asked for resistance per stage
    only;
  - relabel `c_f_per_um` from `Total C` to `C / um (effective)`, and the ground and
    coupling per-um rows with `(effective)` too.
- No existing registry name is renamed or removed.
- Tests in `tests/test_outputs.py`, with a hand-built `SolveResult` and `RouteFacts`
  using round numbers: m = 1.1, N = 4, L = 4000 um; raw per um couple 0.5, below 0.03,
  above 0.01, sub 0.004 fF; R 0.7 ohm/um; vias 60/60/50.
  - `test_rc_totals_and_per_stage`: raw route 0.544 fF/um x 4000; effective x 1.1;
    per stage / 4.
  - `test_rc_components_sum_to_the_stage_total`.
  - `test_rc_labels_name_layers_and_densities`: `  Under: Metal3 at 30%`,
    `  Over: TopMetal1 at 30%`.
  - `test_rc_fox_below_folds_substrate_into_under`: under = below + sub, labeled
    `  Under: FOX`; the substrate row is hidden.
  - `test_rc_without_a_split_shows_over_plus_under`: the split rows are hidden.
  - `test_rc_active_effective_coupling_is_unscaled`.
  - `test_rc_via_detail_names_the_open_end`.
  - `test_total_wire_r_is_not_listed_but_stays_in_values`.
  - `test_rc_group_title_is_upper_case`.

## Task 3: the panel agrees with the deck it simulated

The RC rows and the deck are built from the same in-memory `WireModel`: the solve's
`fact_wire`. Pin that with tests that read the numbers back out of the rendered deck
text. These are test-only helpers in the test file, never product code.

- `test_lumped_deck_elements_sum_to_the_rc_rows` (demo config, lumped, N = 3, an
  end load), checked against the solve's facts:
  - every wire C element: `c_total_f` (Effective C, route), within 1e-9 relative;
  - stage k's wire C elements: `c_stage_f`;
  - stage k's wire R elements: `r_stage_ohm`;
  - `Rup<k> + Rdn<k>`: `via_r_stage_ohm` for a middle stage.
- `test_active_deck_victim_caps_sum_to_the_rc_rows` (the demo-variation active
  setup):
  - the victim mesh's ground caps: the effective ground (ground x multiplier);
  - the lateral caps touching the victim: the unscaled coupling over the route.

If a sum disagrees, the row is wrong, not the test: fix the row's arithmetic.

## Task 4: panel, CLI, README, real check

- **Panel:** the heading uses `group_title`. The tooltips come for free through
  `detail`. Add a GUI test that solves nothing: feed `_build_panel` a hand-built
  result and assert the `RC` heading and the `Effective C / stage` row with its
  tooltip.
- **CLI:** the summary prints the `RC` heading and rows. Extend or add one CLI test.
- **README:** in the results panel / outputs documentation, a short RC subsection.
  - Give the two definitions verbatim from this plan, the component rows, and the
    per-stage note.
  - In the wire-RC backend section, document the three optional `RCPerUm` fields and
    the sum rule.
- **Real check:** `longhaul solve --config src/longhaul/demo/demo.toml --json` on the
  demo.
  - Check the JSON `facts` against hand arithmetic: raw x 1.1 = effective, and
    components sum to the totals.
  - Render the panel offscreen to a PNG
    (`/tmp/claude-1000/s/493897740780/scratchpad/muse/rc-panel.png`) and look at it:
    nothing clipped, both columns balanced.

## Verification and report

- Full suite: `uv run python -m pytest -q -n 8`, green.
- ty and ruff on the changed files: no new findings against HEAD.
- Write the report to `/tmp/claude-1000/s/493897740780/scratchpad/muse/rc-report.md`:
  - files, tests, suite, ty and ruff results;
  - the probe keys before and after;
  - the demo's RC rows exactly as the CLI prints them;
  - the PNG path.
- Then reply `worker: rc done`. If blocked, write
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/rc-question.md` and stop.

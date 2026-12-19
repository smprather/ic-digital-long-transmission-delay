# LEF/DEF conformance plan

Goal: verify the LEF/DEF readers against an independent reference parser
(OpenROAD's LEF/DEF, and Si2's canonical parser where it is reachable), fix the
gaps, and make the checks repeatable.

## Progress

- [x] **Finish issue #19.** Landed all six fixes and their regressions on
  `main`; GitHub closed #19 as completed at commit `4de0df9`. Local
  verification: 126 Rust tests, 464 Python tests (8 skips); formatting, Ruff
  and type checks passed. Tests workflow and vendored build green.
  [Issue #19](https://github.com/smprather/open-eda-file-tools/issues/19) ·
  [Commit](https://github.com/smprather/open-eda-file-tools/commit/4de0df973d8e399d88c7c72588a04ecb1445462a)
- [x] **Establish the baseline.** The #18 fixtures exercised geometry and
  throughput with hand-written inputs and a generated Sky130 OpenROAD design
  (one record per special net, integer voltage, bare `TAPERRULE`,
  `SPECIALNETS` before `NETS`), but never compared parsing or extracted
  geometry with a reference implementation. An independent fixture revealed
  legal syntax variants (parenthesized `RECT` points, two-layer generated
  rules, macros without `SIZE`, nested `TIMING` groups) and producer behavior
  differences (stale DEF section counts; the 5.8 reference parser rejects
  scientific-notation special-net voltage while our reader accepts it for
  interoperability).
- [x] **Pin independent fixtures.** OpenROAD revision
  `95c00ae6cde8dc2b63fa5a1663c2de5c103f478a`; Cadence `complete.5.8` LEF and
  DEF, and `gcd_pdn.def` with the Nangate45 LEFs. Revisions, sha256 hashes
  and license notices recorded in `docs/test-collateral.md`. Nangate45 LEFs
  stay in the opt-in external corpus; the reference inputs are not committed.
  [LEF fixture](https://github.com/The-OpenROAD-Project/OpenROAD/blob/95c00ae6cde8dc2b63fa5a1663c2de5c103f478a/openroad/odb/src/lef/TEST/complete.5.8.lef) ·
  [DEF fixture](https://github.com/The-OpenROAD-Project/OpenROAD/blob/95c00ae6cde8dc2b63fa5a1663c2de5c103f478a/openroad/odb/src/def/TEST/complete.5.8.def)
- [x] **Close the 5.8 gaps.** Parenthesized points accepted in every LEF point
  position (ports, OBS, VIA geometry, generated rules, polygons); two-layer
  generated `VIARULE`s parse with `cut_layer = None`; macros without `SIZE`
  parse with `has_size = false` and zero dimensions; nested macro `TIMING`
  groups are skipped without ending the macro; DEF section record counts are
  advisory (`COMPONENTS`, `PINS`, `VIAS`, `NETS`, `SPECIALNETS`,
  `NONDEFAULTRULES`). `complete.5.8.lef` and `complete.5.8.def` parse fully.
- [x] **Add the differential PDN test.** `core/tests/reference_pdn.rs`
  compares sorted `(net, layer, bbox)` wire tuples (64) and `(net, master, x,
  y)` via tuples (276) against OpenDB for `gcd_pdn.def`, plus the upstream
  FOLLOWPIN, STRIPE and via-cut checkpoints, under `LEFDEF_TOOLS_COLLATERAL`.
  Reduced always-on regressions live in `core/tests/lef_def_conformance.rs` and
  the issue19 suites.
  [PDN fixture](https://github.com/The-OpenROAD-Project/OpenROAD/blob/95c00ae6cde8dc2b63fa5a1663c2de5c103f478a/openroad/odb/test/data/gcd/gcd_pdn.def) ·
  [OpenDB assertions](https://github.com/The-OpenROAD-Project/OpenROAD/blob/95c00ae6cde8dc2b63fa5a1663c2de5c103f478a/openroad/odb/test/gcd_pdn_def_access.tcl)
- [ ] **Verify the current release.** Si2 distributes LEF/DEF 6.0, the 6.0
  specification and parser release `v6.0_63-p001` through a download request
  form (email + expiring link) — the spec and parser are not directly
  fetchable. Once obtained, map 5.8/6.0 syntax onto the existing extraction
  APIs and re-run the matrix. Track producer extensions in the test inventory
  with minimized reproductions. [Si2 releases](https://si2.org/lef-def-downloads/)
- [ ] **Make conformance repeatable / ship.** Land this work (tests, docs,
  plan), verify the full suites, push, and close the tracking issue.

## Repro and resume steps

- Parenthesized RECT gap: `/tmp/issue19-parenthesized-viarule.lef` (no longer
  a gap; covered by `generated_rule_accepts_parenthesized_rect_points`).
- Full corpus opt-in run:
  ```bash
  LEFDEF_TOOLS_COLLATERAL=/tmp/issue19-sources \
    cargo test -p open-eda-file-tools-core --test reference_pdn
  ```
- Comparison probes (scratch): `/tmp/issue19-geometry-audit.rs` (Rust) and
  `/tmp/issue19-geometry-audit.tcl` (OpenDB via `openroad`).

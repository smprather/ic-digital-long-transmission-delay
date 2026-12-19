"""Node regression tests for the Liberty viewer's source and plot handling."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_frontend(body: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for viewer frontend tests")
    script = r"""
    const fs = require("node:fs");
    const vm = require("node:vm");
    const assert = require("node:assert/strict");
    const source = fs.readFileSync("viewer/static/app.js", "utf8")
      .split('document.addEventListener("keydown", _treeKey);')[0];
    const context = { assert, console, setTimeout, URLSearchParams, window: {} };
    vm.runInNewContext(source + "\n(async () => {\n" + BODY + String.raw`
    })().catch((error) => {
      console.error(error);
      throw error;
    });`, context);
    """.replace("BODY", json.dumps(body))
    result = subprocess.run(
        [node, "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def test_source_annotation_uses_innermost_closed_template():
    run_frontend(r"""
      const templates = {outer: ["slew", "cap"], inner: ["time"]};
      const input = [
        "output_current_rise (outer) {",
        '  index_2 ("1");',
        '  note : "escaped \\" and } {";',
        "  function : A';",
        "  /*",
        "  vector (inner) {",
        '    index_1 ("3");',
        "  }",
        "  */",
        "  vector (inner) {",
        '    index_1 ("4");',
        '    values ("6");',
        "  }",
        "  vector (outer) {",
        '    values ("7");',
        "  }",
        "  // }",
        "  vector (unrecognized) {",
        '    index_1 ("5");',
        "  }",
        "}",
        "vector (inner) {",
        '  index_1 ("8");',
      ];
      const expected = [...input];
      expected[1] += "  // cap";
      expected[10] += "  // time";
      expected[11] += "  // ------> time ----->";
      expected[14] += "  // ------> slew ----->";
      expected[18] += "  // slew";
      assert.equal(_annotateIndices(input.join("\n"), templates), expected.join("\n"));
    """)


def test_source_cache_reuses_recent_cells_and_evicts_by_text_size():
    run_frontend(r"""
      let requests = [];
      globalThis.fetch = async (path) => {
        requests.push(path);
        return {ok: true, json: async () => ({text: "x".repeat(1_000_000), length: 1_000_025, truncated: true})};
      };
      const data = await cellSource("one");
      assert.equal(data.text.length, 1_000_000);
      assert.equal(data.length, 1_000_025);
      assert.equal(await cellSource("one"), data);
      await cellSource("two");
      await cellSource("one");
      assert.equal(requests.length, 2);
      await cellSource("three");
      await cellSource("four");
      assert.equal(await cellSource("one"), data);
      await cellSource("two");
      assert.equal(requests.length, 5);
    """)


def test_plotly_is_lazy_shared_retryable_and_skips_obsolete_render():
    assert "/plotly.min.js" not in (ROOT / "viewer/static/index.html").read_text()
    run_frontend(r"""
      const scripts = [];
      const drawn = [];
      const target = {isConnected: true, textContent: ""};
      globalThis.document = {
        head: {appendChild(script) { scripts.push(script); }},
        createElement() { return {remove() { this.removed = true; }}; },
      };
      assert.equal(scripts.length, 0);
      const first = drawPlot("newPlot", target, [1]);
      const obsolete = drawPlot("newPlot", target, [2]);
      assert.equal(scripts.length, 1);
      scripts[0].onerror();
      await Promise.all([first, obsolete]);
      assert.equal(scripts[0].removed, true);
      assert.match(target.textContent, /Plotly/);
      const priorSelection = drawPlot("newPlot", target, [3]);
      selectionVersion++;
      const current = drawPlot("newPlot", target, [4]);
      const other = {isConnected: true};
      const detached = drawPlot("react", other, [5]);
      other.isConnected = false;
      assert.equal(scripts.length, 2);
      assert.equal(scripts[1].src, "/plotly.min.js");
      window.Plotly = {
        newPlot(element, traces) { drawn.push(traces[0]); },
        react() { assert.fail("obsolete chart drew into a detached view"); },
      };
      scripts[1].onload();
      await Promise.all([priorSelection, current, detached]);
      assert.equal(String(drawn), "4");
    """)


def test_obsolete_source_and_filter_responses_leave_current_view_intact():
    run_frontend(r"""
      const requests = new Map();
      globalThis.fetch = (path) => new Promise((resolve) => {
        requests.set(path, (data) => resolve({ok: true, json: async () => data}));
      });
      const fields = {
        "source-section": {classList: {remove() {}}},
        "source-title": {},
        source: {},
        "cell-count": {},
        "cells-more": {},
        tree: {replaceChildren() {}, append() {}},
      };
      globalThis.document = {getElementById(id) { return fields[id]; }};

      const oldestFilter = loadCells("old");
      const latestFilter = loadCells("new");
      requests.get("/api/cells?filter=new")({cells: [], total: 1});
      await latestFilter;
      requests.get("/api/cells?filter=old")({cells: [], total: 17});
      await oldestFilter;
      assert.equal(fields["cell-count"].textContent, "0 / 1 cells");

      const oldestSource = showSource("old", {path: []});
      selectionVersion++;
      const latestSource = showSource("new", {path: []});
      requests.get("/api/cells/new/source")({text: "cell (new) { area : 2; }", length: 26});
      await latestSource;
      const current = fields.source.innerHTML;
      assert.match(current, /new/);
      requests.get("/api/cells/old/source")({text: "cell (old) { area : 1; }", length: 26});
      await oldestSource;
      assert.equal(fields.source.innerHTML, current);
    """)


def test_cells_append_later_pages_and_ignore_old_page_after_filter_change():
    run_frontend(r"""
      const requests = new Map();
      globalThis.fetch = (path) => new Promise((resolve) => {
        requests.set(path, (data) => resolve({ok: true, json: async () => data}));
      });
      const names = Array.from({length: 550}, (_, i) => "A" + i);
      const makeElement = () => ({
        children: [],
        classList: {add() {}, remove() {}},
        appendChild(el) { this.children.push(el); },
        append(...items) { this.children.push(...items); },
        replaceChildren(...items) { this.children = items; },
        querySelector() { return {}; },
      });
      const fields = Object.fromEntries(
        ["cell-count", "cells-more", "tree", "wave", "wave-section", "crumb"]
          .map((name) => [name, makeElement()])
      );
      globalThis.document = {
        getElementById(id) { return fields[id]; },
        createElement: makeElement,
        querySelectorAll() { return []; },
      };
      showSource = () => {};
      renderAttrs = () => {};
      showCellSymbolFor = () => {};

      function reply(path, value) {
        assert.ok(requests.has(path), path);
        requests.get(path)(value);
        requests.delete(path);
      }

      const first = loadCells("A");
      reply("/api/cells?filter=A", {cells: names.slice(0, 500), total: 550});
      await first;
      assert.equal(fields.tree.children.length, 500);
      assert.equal(fields["cells-more"].hidden, false);
      const second = loadMoreCells();
      assert.equal(fields["cells-more"].disabled, true);
      reply("/api/cells?filter=A&offset=500", {cells: names.slice(500), total: 550});
      await second;
      assert.equal(String([...visibleCells.keys()]), String(names));
      assert.equal(fields.tree.children.length, 550);
      assert.equal(fields["cells-more"].hidden, true);
      const select = fields.tree.children[549].children[0].onclick();
      reply("/api/cells/A549", {children: []});
      await select;
      assert.equal(selectedCell.name, "A549");

      const fresh = loadCells("A");
      reply("/api/cells?filter=A", {cells: names.slice(0, 500), total: 550});
      await fresh;
      const obsolete = loadMoreCells();
      const newFilter = loadCells("B");
      assert.equal(fields.tree.children.length, 0);
      reply("/api/cells?filter=B", {cells: ["B0"], total: 1});
      await newFilter;
      reply("/api/cells?filter=A&offset=500", {cells: names.slice(500), total: 550});
      await obsolete;
      assert.equal(String([...visibleCells.keys()]), "B0");
      assert.equal(fields.tree.children.length, 1);
      assert.equal(fields["cell-count"].textContent, "1 / 1 cells");
      assert.equal(fields["cells-more"].hidden, true);
    """)


def test_source_paths_use_lexical_child_groups_and_quoted_names():
    run_frontend(r"""
      const alpha = String.raw`pin ("Y") { note : "ignored } and \"char\""; nested () { timing () { a: 0; } } timing () { a: 1; } timing () { a: 2; } }`;
      const beta = String.raw`pin ('Z\'1') { note : 'not a brace }'; a: 3; }`;
      const comment = '/* pin ("Y") { a: 0; } */';
      const cell = `cell (c) { label : "α"; function : A'; ${comment} ${alpha} ${beta} pin (D[0]) { a: 4; } }`;
      const named = (name) => ({group: "pin", name});
      assert.equal(_walkPath(cell, [named("Y")]), alpha);
      assert.equal(_walkPath(cell, [named("Z'1")]), beta);
      assert.equal(_walkPath(cell, [named("D[0]")]), "pin (D[0]) { a: 4; }");
      assert.equal(_walkPath(cell, [named("Y"), {group: "timing", indices: [1]}]), "timing () { a: 2; }");
      assert.equal(_stripNavGroups(cell, new Set(["pin"])).trim(),
        `cell (c) { label : "α"; function : A'; ${comment}}`);

      const truncated = 'cell (c) { wrapper () { pin ("Q") { a: 1; } } pin ("Q") { a:';
      assert.equal(_walkPath(truncated, [named("Q")]), truncated);
    """)


def test_source_paths_from_the_tree_select_nested_bus_and_bundle_pins(tmp_path):
    from viewer.data import LibertyData

    path = tmp_path / "nested.lib"
    path.write_text("""library (lib) { cell (C) {
      pin (B[0]) { note : "direct"; }
      bus (B) { pin (B[0]) { note : "bus bit"; timing () { related_pin : A;
        cell_rise (scalar) { values ("13"); }
      } } }
      bundle (G) { members (D); pin (D) { note : "bundle member";
        internal_power () { related_pin : A; rise_power (scalar) { values ("19"); } }
      } }
    } }""")
    data = LibertyData.load(str(path))
    children = data.cell_tree("C")["children"]
    bus_pin = next(node for node in children if node["type"] == "bus")["children"][0]
    bundle_pin = next(node for node in children if node["type"] == "bundle")["children"][0]
    cell = json.dumps(data.doc.cell_source("C"))
    paths = json.dumps([
        bus_pin["src"]["path"], bus_pin["children"][0]["children"][0]["src"]["path"],
        bundle_pin["src"]["path"], bundle_pin["children"][0]["children"][0]["src"]["path"],
    ])
    run_frontend(rf"""
      const [busPin, busTable, bundlePin, bundleTable] = {paths}.map(path => _walkPath({cell}, path));
      assert.match(busPin, /^pin \(B\[0\]\) .*bus bit/);
      assert.equal(busTable, 'cell_rise (scalar) {{ values ("13"); }}');
      assert.match(bundlePin, /^pin \(D\) .*bundle member/);
      assert.equal(bundleTable, 'rise_power (scalar) {{ values ("19"); }}');
    """)


def test_plot_rendering_keeps_missing_samples_and_finite_ranges():
    run_frontend(r"""
      globalThis.document = {
        getElementById() { return null; },
        createElement() { return {}; },
      };
      const plots = [];
      drawPlot = (_method, _element, traces, layout) => plots.push({traces, layout});
      const view = {appendChild(el) { this.child = el; }};
      renderLine(view, {index_1: [1, 2, 3], values: [1, null, 3]}, {});
      assert.equal(JSON.stringify(plots[0].traces[0].y), "[1,null,3]");
      assert.equal(plots[0].traces[0].connectgaps, false);
      renderScalar(view, {scalar: null});
      assert.match(view.child.innerHTML, /<td>·<\/td>/);
      assert.equal(activeXMax([1, 2, null], [null, null, null]), 2);

      renderSurfacePlot({}, {
        index_1: [1, 2], index_2: [3, 4], values: [[null, null], [null, null]],
      }, {}, "");
      assert.ok(plots[1].layout.scene.zaxis.range.every(Number.isFinite));
      assert.equal(JSON.stringify(plots[1].traces[0].z), "[[null,null],[null,null]]");
      assert.equal(plots[1].traces[0].connectgaps, false);
    """)

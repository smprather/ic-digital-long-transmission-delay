/* Longhaul Solve HTML Report: Theme switcher, SVG exporter, and SPICE Netlist Viewer.
 * Zero external dependencies; works completely offline (including file:// URLs).
 */
(function () {
  "use strict";

  function escapeHtml(text) {
    return text
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function downloadBlob(text, filename, mime) {
    var blob = new Blob([text], { type: mime });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 1000);
  }

  function copyText(text, onDone) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        function () { onDone(true); },
        function () { fallbackCopy(text, onDone); }
      );
      return;
    }
    fallbackCopy(text, onDone);
  }

  function fallbackCopy(text, onDone) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    document.body.removeChild(ta);
    onDone(ok);
  }

  /* ---- Theme toggle & SVG downloads ---- */

  function initHeaderControls() {
    var root = document.documentElement;
    var themeBtn = document.getElementById("theme-toggle");
    var printBtn = document.getElementById("print-btn");

    function syncThemeLabel() {
      if (!themeBtn) return;
      var dark = root.getAttribute("data-theme") !== "light";
      themeBtn.textContent = dark ? "Light theme" : "Dark theme";
      themeBtn.setAttribute("aria-pressed", String(!dark));
    }

    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        var next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
        root.setAttribute("data-theme", next);
        syncThemeLabel();
      });
      syncThemeLabel();
    }

    if (printBtn) {
      printBtn.addEventListener("click", function () {
        window.print();
      });
    }

    var svgButtons = document.querySelectorAll("[data-download-svg]");
    for (var i = 0; i < svgButtons.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          var targetId = btn.getAttribute("data-download-svg");
          var baseName = btn.getAttribute("data-filename") || "figure.svg";
          var container = document.getElementById(targetId);
          if (!container) return;
          var isLight = root.getAttribute("data-theme") === "light";
          var selector = isLight ? ".svg-light svg" : ".svg-dark svg";
          var svg = container.querySelector(selector) || container.querySelector("svg");
          if (!svg) return;
          var clone = svg.cloneNode(true);
          if (!clone.getAttribute("xmlns")) {
            clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
          }
          var xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + new XMLSerializer().serializeToString(clone);
          downloadBlob(xml, baseName, "image/svg+xml;charset=utf-8");
        });
      })(svgButtons[i]);
    }
  }

  /* ---- SPICE Syntax Tokenizer ---- */

  var SPICE_KEYWORDS = new Set([
    "trig", "targ", "val", "rise", "fall", "cross", "td", "from", "to",
    "when", "find", "min", "max", "avg", "integ", "rms", "pp", "param",
    "pwl", "pulse", "sin", "exp", "dc", "ac", "tran", "op", "uic",
    "simulator", "lang", "parameters", "include", "ahdl_include", "section",
    "subckt", "ends", "ic", "nodeset", "options", "save", "meas", "measure",
    "run", "wrdata", "quit", "set", "let", "alter", "stop", "step", "maxstep",
    "pre_osdi", "echo"
  ]);

  var TOKEN_RE = new RegExp(
    [
      '("(?:[^"\\\\]|\\\\.)*"|\'(?:[^\'\\\\]|\\\\.)*\')',   // 1: quoted string
      "((?:^|\\s)(?:~?\\/|\\.\\.?\\/)[^\\s\"']+)",            // 2: unquoted path
      "(\\b[A-Za-z_][A-Za-z0-9_.]*)(=)",                     // 3,4: param=
      "(^|\\s)(\\.[A-Za-z_][A-Za-z0-9_]*)",                  // 5,6: .directive
      "(^|[\\s(=,+\\-*/])((?:\\d+\\.?\\d*|\\.\\d+)(?:[eE][+-]?\\d+)?(?:meg|mil|kohm|mohm|ohm|ff|pf|nf|uf|fs|ps|ns|us|ms|mv|kv|ma|ua|na|pa|t|g|k|m|u|n|p|f|a|v|s|h)?)(?![A-Za-z0-9_])", // 7,8: number+suffix
      "(\\b[A-Za-z_][A-Za-z0-9_]*\\b)"                       // 9: identifier/keyword
    ].join("|"),
    "gi"
  );

  function splitInlineComment(line) {
    // Full-line SPICE comments: * ... or // ... or ; ...
    if (/^\s*(\*|\/\/|;)/.test(line)) {
      return { code: "", comment: line };
    }
    var inSingle = false;
    var inDouble = false;
    for (var i = 0; i < line.length; i++) {
      var ch = line[i];
      if (ch === "\\" && (inSingle || inDouble)) {
        i += 1;
        continue;
      }
      if (ch === '"' && !inSingle) inDouble = !inDouble;
      else if (ch === "'" && !inDouble) inSingle = !inSingle;
      else if (!inSingle && !inDouble) {
        if (ch === ";" || (ch === "/" && line[i + 1] === "/")) {
          return { code: line.slice(0, i), comment: line.slice(i) };
        }
        if (ch === "$" && line[i + 1] !== "&" && (i === 0 || /\s/.test(line[i - 1]))) {
          return { code: line.slice(0, i), comment: line.slice(i) };
        }
      }
    }
    return { code: line, comment: "" };
  }

  function highlightSpiceLine(line) {
    var parts = splitInlineComment(line);
    var code = parts.code;
    var comment = parts.comment;
    var out = "";

    if (code.length > 0) {
      var firstNonWs = code.search(/\S/);
      var firstTokenEnd = -1;
      if (firstNonWs >= 0) {
        var wsRel = code.slice(firstNonWs).search(/\s/);
        firstTokenEnd = wsRel >= 0 ? firstNonWs + wsRel : code.length;
      }
      var firstWord = firstNonWs >= 0 ? code.slice(firstNonWs, firstTokenEnd) : "";
      var isContinuation = firstWord.startsWith("+");
      var isElement = !isContinuation && !firstWord.startsWith(".") &&
        /^[XRCLVIMQDEGBHF][A-Za-z0-9_.:-]*$/i.test(firstWord) &&
        !SPICE_KEYWORDS.has(firstWord.toLowerCase()) &&
        firstWord.indexOf("=") < 0;

      var cursor = 0;
      if (isElement) {
        out += escapeHtml(code.slice(0, firstNonWs));
        out += '<span class="sp-element">' + escapeHtml(firstWord) + "</span>";
        cursor = firstTokenEnd;
      }

      TOKEN_RE.lastIndex = cursor;
      var match;
      while ((match = TOKEN_RE.exec(code)) !== null) {
        var idx = match.index;
        if (idx > cursor) {
          out += escapeHtml(code.slice(cursor, idx));
        }
        var full = match[0];
        if (match[1]) {
          out += '<span class="sp-string">' + escapeHtml(match[1]) + "</span>";
        } else if (match[2]) {
          var leadSpace = match[2].match(/^\s*/)[0];
          var pathText = match[2].slice(leadSpace.length);
          out += escapeHtml(leadSpace) + '<span class="sp-string">' + escapeHtml(pathText) + "</span>";
        } else if (match[3]) {
          out += '<span class="sp-param">' + escapeHtml(match[3]) + "</span>=";
        } else if (match[6]) {
          out += escapeHtml(match[5] || "") + '<span class="sp-directive">' + escapeHtml(match[6]) + "</span>";
        } else if (match[8]) {
          out += escapeHtml(match[7] || "") + '<span class="sp-number">' + escapeHtml(match[8]) + "</span>";
        } else if (match[9]) {
          var word = match[9];
          if (SPICE_KEYWORDS.has(word.toLowerCase())) {
            var cls = (idx === firstNonWs && /^(simulator|parameters|include|ahdl_include|subckt|ends|tran|ic|nodeset|options|pre_osdi)$/i.test(word))
              ? "sp-directive"
              : "sp-keyword";
            out += '<span class="' + cls + '">' + escapeHtml(word) + "</span>";
          } else {
            out += escapeHtml(word);
          }
        } else {
          out += escapeHtml(full);
        }
        cursor = idx + full.length;
      }
      if (cursor < code.length) {
        out += escapeHtml(code.slice(cursor));
      }
    }

    if (comment.length > 0) {
      out += '<span class="sp-comment">' + escapeHtml(comment) + "</span>";
    }
    return out || " ";
  }

  function highlightFromTokens(line, entries, roles) {
    if (!entries || entries.length === 0) {
      return escapeHtml(line) || " ";
    }
    var out = "";
    var cursor = 0;
    for (var i = 0; i < entries.length; i++) {
      var col = entries[i][0];
      var len = entries[i][1];
      var role = roles[entries[i][2]];
      var end = Math.min(line.length, col + len);
      if (col < cursor || end <= col) continue;
      if (col > cursor) {
        out += escapeHtml(line.slice(cursor, col));
      }
      if (role) {
        out += '<span class="sp-' + role + '">' + escapeHtml(line.slice(col, end)) + "</span>";
      } else {
        out += escapeHtml(line.slice(col, end));
      }
      cursor = end;
    }
    if (cursor < line.length) {
      out += escapeHtml(line.slice(cursor));
    }
    return out || " ";
  }

  /* ---- Section outline parser ---- */

  function extractSections(lines) {
    var sections = [];
    var seenMeas = false;
    var seenStage = false;
    for (var i = 0; i < lines.length; i++) {
      var trimmed = lines[i].trim();
      var lineNo = i + 1;
      if (i === 0 && trimmed.startsWith("*")) {
        sections.push({ line: 1, label: "1: " + trimmed.replace(/^\*+\s*/, "").slice(0, 56) });
        continue;
      }
      // Banner comments like "* --- Wire & stages ---" or "* === ... ==="
      var banner = trimmed.match(/^(?:\*|\/\/)\s*[-=]{2,}\s*(.+?)\s*[-=]*$/);
      if (banner && banner[1]) {
        sections.push({ line: lineNo, label: lineNo + ": " + banner[1].slice(0, 52) });
        continue;
      }
      // Distinct capitalised section headers emitted by Longhaul decks
      var heading = trimmed.match(/^(?:\*|\/\/)\s*(Includes|Models|Suppl(?:y|ies)|Route|Wire|Vias|Stimulus|Active input|Neighbors|Side routes|Victim|End load|Restorer|Measurements|Transient|Control)\b(.*)$/);
      if (heading) {
        var text = (heading[1] + heading[2]).replace(/[-=:.]+$/, "").trim();
        sections.push({ line: lineNo, label: lineNo + ": " + text.slice(0, 52) });
        continue;
      }
      if (!seenStage && /^(?:\*|\/\/)\s*Stage\s+1\b/i.test(trimmed)) {
        seenStage = true;
        sections.push({ line: lineNo, label: lineNo + ": " + trimmed.replace(/^(?:\*|\/\/)\s*/, "").slice(0, 52) });
        continue;
      }
      var subckt = trimmed.match(/^\.?subckt\s+(\S+)/i);
      if (subckt) {
        sections.push({ line: lineNo, label: lineNo + ": .subckt " + subckt[1] });
        continue;
      }
      if (/^\.control\b/i.test(trimmed)) {
        sections.push({ line: lineNo, label: lineNo + ": .control" });
        continue;
      }
      if (/^(\.tran\b|[A-Za-z_][A-Za-z0-9_]*\s+tran\b)/i.test(trimmed)) {
        sections.push({ line: lineNo, label: lineNo + ": transient analysis" });
        continue;
      }
      if (!seenMeas && /^(\.?meas(ure)?\b)/i.test(trimmed)) {
        seenMeas = true;
        sections.push({ line: lineNo, label: lineNo + ": measurements" });
      }
    }
    return sections;
  }

  /* ---- Search highlighting across syntax-highlighted DOM spans ---- */

  function buildSearchRegex(query, caseSensitive, isRegex) {
    if (!query) return { regex: null, error: null };
    var flags = caseSensitive ? "g" : "gi";
    try {
      var pattern = isRegex ? query : query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      var re = new RegExp(pattern, flags);
      return { regex: re, error: null };
    } catch (err) {
      return { regex: null, error: String(err.message || err) };
    }
  }

  function findMatchRanges(text, regex) {
    var ranges = [];
    regex.lastIndex = 0;
    var m;
    while ((m = regex.exec(text)) !== null) {
      if (m[0].length === 0) {
        regex.lastIndex += 1;
        if (regex.lastIndex > text.length) break;
        continue;
      }
      ranges.push({ start: m.index, end: m.index + m[0].length });
    }
    return ranges;
  }

  function highlightMatchesInRow(codeCell, baseHtml, ranges, matchRecords) {
    codeCell.innerHTML = baseHtml;
    if (!ranges || ranges.length === 0) return 0;

    // Walk text nodes with their cumulative character offsets so matches that
    // cross syntax <span> boundaries (e.g. "rise=1", ".tran 10p", "X1 o1") are
    // wrapped cleanly without breaking existing syntax highlighting.
    var walker = document.createTreeWalker(codeCell, NodeFilter.SHOW_TEXT, null);
    var nodes = [];
    var offset = 0;
    var node;
    while ((node = walker.nextNode())) {
      var len = node.nodeValue ? node.nodeValue.length : 0;
      if (len > 0) {
        nodes.push({ node: node, start: offset, end: offset + len });
        offset += len;
      }
    }

    // Track the primary <mark> per logical match so Prev/Next steps by match.
    var firstMarks = new Array(ranges.length);

    for (var n = 0; n < nodes.length; n++) {
      var info = nodes[n];
      var text = info.node.nodeValue;
      var frag = null;
      var localCursor = 0;

      for (var r = 0; r < ranges.length; r++) {
        var rng = ranges[r];
        if (rng.end <= info.start) continue;
        if (rng.start >= info.end) break;

        var ovStart = Math.max(rng.start, info.start) - info.start;
        var ovEnd = Math.min(rng.end, info.end) - info.start;
        if (ovEnd <= ovStart) continue;

        if (!frag) frag = document.createDocumentFragment();
        if (ovStart > localCursor) {
          frag.appendChild(document.createTextNode(text.slice(localCursor, ovStart)));
        }
        var mark = document.createElement("mark");
        mark.className = "nl-hit";
        mark.setAttribute("data-match-id", String(r));
        mark.textContent = text.slice(ovStart, ovEnd);
        frag.appendChild(mark);
        if (!firstMarks[r]) {
          firstMarks[r] = [mark];
        } else {
          firstMarks[r].push(mark);
        }
        localCursor = ovEnd;
      }

      if (frag) {
        if (localCursor < text.length) {
          frag.appendChild(document.createTextNode(text.slice(localCursor)));
        }
        info.node.parentNode.replaceChild(frag, info.node);
      }
    }

    var hits = 0;
    for (var k = 0; k < firstMarks.length; k++) {
      if (firstMarks[k] && firstMarks[k].length > 0) {
        matchRecords.push(firstMarks[k]);
        hits += 1;
      }
    }
    return hits;
  }

  /* ---- Netlist Widget Controller ---- */

  function initNetlistViewer() {
    var payloadEl = document.getElementById("netlist-payload");
    var mountEl = document.getElementById("netlist-mount");
    if (!payloadEl || !mountEl) return;

    var payload;
    try {
      payload = JSON.parse(payloadEl.textContent || "{}");
    } catch (_err) {
      return;
    }

    var rawText = typeof payload.text === "string" ? payload.text : "";
    var filename = payload.filename || "netlist.sp";
    var lines = rawText.replace(/\r\n/g, "\n").split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") {
      lines.pop();
    }

    var searchInput = document.getElementById("nl-search");
    var clearBtn = document.getElementById("nl-clear");
    var matchCountEl = document.getElementById("nl-match-count");
    var prevBtn = document.getElementById("nl-prev");
    var nextBtn = document.getElementById("nl-next");
    var caseBtn = document.getElementById("nl-case");
    var regexBtn = document.getElementById("nl-regex");
    var filterBtn = document.getElementById("nl-filter");
    var sectionSelect = document.getElementById("nl-sections");
    var wrapBtn = document.getElementById("nl-wrap");
    var expandBtn = document.getElementById("nl-expand");
    var copyBtn = document.getElementById("nl-copy");
    var downloadBtn = document.getElementById("nl-download");
    var viewport = document.getElementById("nl-viewport");

    // Pre-highlight every line once so search/filter is instant.
    var table = document.createElement("table");
    table.className = "nl-table";
    var tbody = document.createElement("tbody");
    var rowRefs = new Array(lines.length);
    var baseHtmls = new Array(lines.length);

    var tokenRoles = Array.isArray(payload.token_roles) ? payload.token_roles : null;
    var lineTokens = Array.isArray(payload.line_tokens) ? payload.line_tokens : null;

    for (var i = 0; i < lines.length; i++) {
      var tr = document.createElement("tr");
      tr.className = "nl-row";
      tr.setAttribute("data-line", String(i + 1));

      var tdLn = document.createElement("td");
      tdLn.className = "nl-ln";
      tdLn.textContent = String(i + 1);

      var tdCode = document.createElement("td");
      tdCode.className = "nl-code";
      var html = (tokenRoles && lineTokens && i < lineTokens.length)
        ? highlightFromTokens(lines[i], lineTokens[i], tokenRoles)
        : highlightSpiceLine(lines[i]);
      baseHtmls[i] = html;
      tdCode.innerHTML = html;

      tr.appendChild(tdLn);
      tr.appendChild(tdCode);
      tbody.appendChild(tr);
      rowRefs[i] = { tr: tr, ln: tdLn, code: tdCode, raw: lines[i] };
    }
    table.appendChild(tbody);
    mountEl.innerHTML = "";
    mountEl.appendChild(table);

    // Populate sections dropdown
    if (sectionSelect) {
      var sections = extractSections(lines);
      for (var s = 0; s < sections.length; s++) {
        var opt = document.createElement("option");
        opt.value = String(sections[s].line);
        opt.textContent = sections[s].label;
        sectionSelect.appendChild(opt);
      }
      if (sections.length === 0) {
        sectionSelect.style.display = "none";
      }
      sectionSelect.addEventListener("change", function () {
        var lineNo = parseInt(sectionSelect.value, 10);
        if (!isNaN(lineNo)) {
          jumpToLine(lineNo);
        }
        sectionSelect.selectedIndex = 0;
      });
    }

    // Line selection (click or Shift-click range)
    var lastSelected = null;
    tbody.addEventListener("click", function (ev) {
      var cell = ev.target.closest(".nl-ln");
      if (!cell) return;
      var tr = cell.parentElement;
      var idx = parseInt(tr.getAttribute("data-line"), 10) - 1;
      if (isNaN(idx) || idx < 0 || idx >= rowRefs.length) return;

      if (ev.shiftKey && lastSelected !== null) {
        var lo = Math.min(lastSelected, idx);
        var hi = Math.max(lastSelected, idx);
        for (var r = 0; r < rowRefs.length; r++) {
          rowRefs[r].tr.classList.toggle("nl-selected", r >= lo && r <= hi);
        }
      } else {
        var already = tr.classList.contains("nl-selected");
        for (var k = 0; k < rowRefs.length; k++) {
          rowRefs[k].tr.classList.remove("nl-selected");
        }
        if (!already) {
          tr.classList.add("nl-selected");
          lastSelected = idx;
        } else {
          lastSelected = null;
        }
      }
    });

    function jumpToLine(lineNo) {
      var idx = Math.max(0, Math.min(rowRefs.length - 1, lineNo - 1));
      var ref = rowRefs[idx];
      if (!ref) return;
      ref.tr.classList.remove("nl-hidden");
      ref.tr.scrollIntoView({ behavior: "smooth", block: "center" });
      ref.tr.classList.add("nl-pulse");
      setTimeout(function () {
        ref.tr.classList.remove("nl-pulse");
      }, 900);
    }

    // Search & filter state
    var state = {
      caseSensitive: false,
      useRegex: false,
      filterOnly: false,
      matches: [],
      activeIdx: -1
    };

    function activateMatch(index) {
      if (state.matches.length === 0) {
        state.activeIdx = -1;
        return;
      }
      if (state.activeIdx >= 0 && state.activeIdx < state.matches.length) {
        var prevGroup = state.matches[state.activeIdx];
        for (var p = 0; p < prevGroup.length; p++) {
          prevGroup[p].classList.remove("nl-hit-active");
        }
      }
      var wrapped = ((index % state.matches.length) + state.matches.length) % state.matches.length;
      state.activeIdx = wrapped;
      var activeGroup = state.matches[wrapped];
      for (var a = 0; a < activeGroup.length; a++) {
        activeGroup[a].classList.add("nl-hit-active");
      }
      activeGroup[0].scrollIntoView({ behavior: "smooth", block: "center" });
      if (matchCountEl) {
        matchCountEl.textContent = (wrapped + 1) + " / " + state.matches.length;
        matchCountEl.classList.remove("no-match");
      }
    }

    function runSearch(jumpFirst) {
      if (!searchInput) return;
      var query = searchInput.value;
      if (clearBtn) {
        clearBtn.classList.toggle("visible", query.length > 0);
      }

      // Support ":123" go-to-line syntax
      var gotoMatch = query.match(/^:(\d+)$/);
      if (gotoMatch) {
        searchInput.classList.remove("invalid");
        searchInput.title = "";
        for (var g = 0; g < rowRefs.length; g++) {
          rowRefs[g].tr.classList.remove("nl-hidden");
          if (rowRefs[g].code.querySelector("mark.nl-hit")) {
            rowRefs[g].code.innerHTML = baseHtmls[g];
          }
        }
        state.matches = [];
        state.activeIdx = -1;
        var targetLine = parseInt(gotoMatch[1], 10);
        if (matchCountEl) {
          matchCountEl.textContent = "line " + Math.min(Math.max(1, targetLine), rowRefs.length);
          matchCountEl.classList.remove("no-match");
        }
        if (jumpFirst) jumpToLine(targetLine);
        return;
      }

      var built = buildSearchRegex(query, state.caseSensitive, state.useRegex);
      if (built.error) {
        searchInput.classList.add("invalid");
        searchInput.title = "Invalid regex: " + built.error;
        if (matchCountEl) {
          matchCountEl.textContent = "bad regex";
          matchCountEl.classList.add("no-match");
        }
        return;
      }
      searchInput.classList.remove("invalid");
      searchInput.title = "";

      var regex = built.regex;
      var allMarks = [];
      var matchedLines = 0;

      for (var i = 0; i < rowRefs.length; i++) {
        var ref = rowRefs[i];
        if (!regex) {
          if (ref.code.querySelector("mark.nl-hit")) {
            ref.code.innerHTML = baseHtmls[i];
          }
          ref.tr.classList.remove("nl-hidden");
          continue;
        }
        var ranges = findMatchRanges(ref.raw, regex);
        if (ranges.length > 0) {
          matchedLines += 1;
          ref.tr.classList.remove("nl-hidden");
          highlightMatchesInRow(ref.code, baseHtmls[i], ranges, allMarks);
        } else {
          if (ref.code.querySelector("mark.nl-hit")) {
            ref.code.innerHTML = baseHtmls[i];
          }
          ref.tr.classList.toggle("nl-hidden", state.filterOnly);
        }
      }

      state.matches = allMarks;
      state.activeIdx = -1;

      if (!regex) {
        if (matchCountEl) {
          matchCountEl.textContent = "";
          matchCountEl.classList.remove("no-match");
        }
        return;
      }

      if (allMarks.length === 0) {
        if (matchCountEl) {
          matchCountEl.textContent = "0 matches";
          matchCountEl.classList.add("no-match");
        }
        return;
      }

      if (jumpFirst) {
        activateMatch(0);
      } else if (matchCountEl) {
        matchCountEl.textContent = allMarks.length + " (" + matchedLines + " lines)";
        matchCountEl.classList.remove("no-match");
      }
    }

    var debounceTimer = null;
    if (searchInput) {
      searchInput.addEventListener("input", function () {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(function () {
          runSearch(false);
        }, 70);
      });
      searchInput.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          var gotoMatch = searchInput.value.match(/^:(\d+)$/);
          if (gotoMatch) {
            jumpToLine(parseInt(gotoMatch[1], 10));
            return;
          }
          if (state.matches.length === 0) {
            runSearch(true);
          } else {
            activateMatch(ev.shiftKey ? state.activeIdx - 1 : state.activeIdx + 1);
          }
        } else if (ev.key === "Escape") {
          searchInput.value = "";
          runSearch(false);
        }
      });
    }

    if (clearBtn && searchInput) {
      clearBtn.addEventListener("click", function () {
        searchInput.value = "";
        runSearch(false);
        searchInput.focus();
      });
    }

    if (prevBtn) {
      prevBtn.addEventListener("click", function () {
        if (state.matches.length === 0) runSearch(true);
        else activateMatch(state.activeIdx - 1);
      });
    }

    if (nextBtn) {
      nextBtn.addEventListener("click", function () {
        if (state.matches.length === 0) runSearch(true);
        else activateMatch(state.activeIdx + 1);
      });
    }

    function bindToggle(btn, prop) {
      if (!btn) return;
      btn.addEventListener("click", function () {
        state[prop] = !state[prop];
        btn.setAttribute("aria-pressed", String(state[prop]));
        runSearch(false);
      });
    }

    bindToggle(caseBtn, "caseSensitive");
    bindToggle(regexBtn, "useRegex");
    bindToggle(filterBtn, "filterOnly");

    if (wrapBtn && viewport) {
      wrapBtn.addEventListener("click", function () {
        var on = viewport.classList.toggle("wrap");
        wrapBtn.setAttribute("aria-pressed", String(on));
      });
    }

    if (expandBtn && viewport) {
      expandBtn.addEventListener("click", function () {
        var on = viewport.classList.toggle("expanded");
        expandBtn.setAttribute("aria-pressed", String(on));
        expandBtn.textContent = on ? "Compact" : "Expand";
      });
    }

    if (copyBtn) {
      copyBtn.addEventListener("click", function () {
        var orig = copyBtn.textContent;
        copyText(rawText, function (ok) {
          copyBtn.textContent = ok ? "Copied!" : "Copy failed";
          setTimeout(function () {
            copyBtn.textContent = orig;
          }, 1400);
        });
      });
    }

    if (downloadBtn) {
      downloadBtn.addEventListener("click", function () {
        downloadBlob(rawText, filename, "text/plain;charset=utf-8");
      });
    }

    // Pressing "/" focuses netlist search when not typing in another field
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "/" && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
        var tag = document.activeElement ? document.activeElement.tagName : "";
        if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT" && searchInput) {
          ev.preventDefault();
          searchInput.focus();
          searchInput.select();
        }
      }
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initHeaderControls();
    initNetlistViewer();
  });
})();

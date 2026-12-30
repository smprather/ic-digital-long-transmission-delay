"""Self-contained Solve HTML report generation, desktop browser launch, and MainWindow integration."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import canned, fake_tech, keep_alive
from helpers import route as make_route
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QCheckBox, QFileDialog

from longhaul import outputs
from longhaul.active_deck import CycleTiming
from longhaul.deck import QUIET_S
from longhaul.errors import ConfigError
from longhaul.gui import desktop
from longhaul.gui.main_window import MainWindow
from longhaul.gui.solve_report import (
    build_solve_report_html,
    default_report_filename,
    export_solve_report,
)
from longhaul.model import end_spec, route_facts, track_geometry
from longhaul.probe import ProbeDecks, ProbeResult, probe_decks
from longhaul.sides import SideRoutes
from longhaul.solve import SolveResult
from longhaul.tech import Tech

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ramp(t: float, t_start: float, t_end: float, v0: float, v1: float) -> float:
    if t <= t_start:
        return v0
    if t >= t_end:
        return v1
    frac = (t - t_start) / (t_end - t_start)
    return v0 + frac * (v1 - v0)


def _write_cycle_wave(run_dir: Path, period_ns: float, vdd: float) -> Path:
    """Write a synthetic 9-column cycle_wave.dat covering rise and fall windows."""
    run_dir.mkdir(parents=True, exist_ok=True)
    period_s = period_ns * 1e-9
    timing = CycleTiming(QUIET_S, period_s)
    rise_start, _rise_end = timing.window("rise")
    fall_start, _fall_end = timing.window("fall")
    t_stop = timing.tstop_s

    n_samples = 160
    lines: list[str] = []
    for i in range(n_samples + 1):
        t = t_stop * i / n_samples
        # Victim input at A: rises in rise window, falls in fall window.
        if t < fall_start:
            v_a = _ramp(t, rise_start + 0.10 * period_s, rise_start + 0.16 * period_s, 0.0, vdd)
            v_b = _ramp(t, rise_start + 0.22 * period_s, rise_start + 0.30 * period_s, 0.0, vdd)
            # Opposite left neighbor falls while victim rises; slightly leads victim B.
            l_a = _ramp(t, rise_start + 0.08 * period_s, rise_start + 0.14 * period_s, vdd, 0.0)
            l_b = _ramp(t, rise_start + 0.19 * period_s, rise_start + 0.27 * period_s, vdd, 0.0)
            # Outer left secondary copies victim, slightly trailing.
            lx_b = _ramp(t, rise_start + 0.24 * period_s, rise_start + 0.32 * period_s, 0.0, vdd)
        else:
            v_a = _ramp(t, fall_start + 0.10 * period_s, fall_start + 0.16 * period_s, vdd, 0.0)
            v_b = _ramp(t, fall_start + 0.22 * period_s, fall_start + 0.30 * period_s, vdd, 0.0)
            l_a = _ramp(t, fall_start + 0.08 * period_s, fall_start + 0.14 * period_s, 0.0, vdd)
            l_b = _ramp(t, fall_start + 0.19 * period_s, fall_start + 0.27 * period_s, 0.0, vdd)
            lx_b = _ramp(t, fall_start + 0.24 * period_s, fall_start + 0.32 * period_s, vdd, 0.0)
        # Both sides carry the same symmetric neighbor waveform.
        r_a = l_a
        r_b = l_b
        rx_b = lx_b
        lines.append(
            f"{t:.9e} {v_a:.6f} {v_b:.6f} {l_a:.6f} {l_b:.6f} "
            f"{r_a:.6f} {r_b:.6f} {lx_b:.6f} {rx_b:.6f}"
        )

    wave_path = run_dir / "cycle_wave.dat"
    wave_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wave_path


def _rich_met_solve(
    pdk,
    tmp_path: Path,
    *,
    n_stages: int = 4,
    max_tran_ns: float = 0.5,
    sigma: float = 3.0,
) -> tuple[Tech, SolveResult, ProbeDecks]:
    """Build a realistic met SolveResult with wave data, facts, IR drop, variation, and decks."""
    tech = fake_tech(pdk, tmp_path / "cache")
    sides = SideRoutes(
        mode="opposite", phase_deg=15.0, stagger=0.5,
        timing="launched", period_ns=20.0,
    )
    route = make_route(
        pdk,
        length_um=4000.0,
        supply_pin_ohms=5.0,
        vdd_boost_pct=5.0,
        end_load=True,
        sides=sides,
    )
    end = end_spec(tech.cfg, tech.catalog, route, "end_load")
    wire = tech.wire(route, end_cell=end.cell)
    facts = route_facts(tech.cfg, tech.pvt, tech.catalog, route, wire, end, n_stages, 1000.0)
    geom = track_geometry(tech.stack, route)
    built = probe_decks(
        tech, route, n_stages, end_kind="end_load", max_tran_ns=max_tran_ns,
    )

    run_dir = tmp_path / "probe_run"
    _write_cycle_wave(run_dir, route.sides.period_ns, facts.vdd)

    probe = ProbeResult(
        key=built.key,
        n_stages=n_stages,
        stage_length_um=route.length_um / n_stages,
        delay_rise_s=1.20e-9,
        delay_fall_s=1.35e-9,
        tran_rise_s=(0.24e-9, 0.31e-9, 0.28e-9, 0.36e-9),
        tran_fall_s=(0.22e-9, 0.29e-9, 0.27e-9, 0.33e-9),
        run_dir=run_dir,
        seconds=0.42,
        ngspice_runs=1,
        cached=False,
        end_kind="end_load",
        end_cell=end.cell.name if end.cell is not None else None,
        end_fanout=1,
        energy_rise_j=2.1e-12,
        energy_fall_j=1.9e-12,
        i_init_rise_a=1.2e-6,
        i_init_fall_a=1.1e-6,
        tran_step_ps=2.5,
        stage_delay_rise_s=(0.28e-9, 0.33e-9, 0.29e-9, 0.30e-9),
        stage_delay_fall_s=(0.31e-9, 0.38e-9, 0.32e-9, 0.34e-9),
        stage_sigma_rise_early_s=(5.0e-12, 6.0e-12, 5.5e-12, 6.0e-12),
        stage_sigma_rise_late_s=(7.0e-12, 8.0e-12, 7.5e-12, 8.0e-12),
        stage_sigma_fall_early_s=(5.5e-12, 6.5e-12, 6.0e-12, 6.5e-12),
        stage_sigma_fall_late_s=(7.5e-12, 8.5e-12, 8.0e-12, 8.5e-12),
        stage_ir_out_rise_v=(0.012, 0.018, 0.015, 0.016),
        stage_ir_out_fall_v=(0.011, 0.016, 0.014, 0.015),
    )
    result = SolveResult(
        route=route,
        max_tran_s=max_tran_ns * 1e-9,
        status="met",
        n_stages=n_stages,
        probe=probe,
        best_n=n_stages,
        best_worst_tran_s=0.36e-9,
        probe_keys=({"n": n_stages, "key": built.key, "cached": False},),
        simulated=2,
        cached=1,
        ngspice_runs=2,
        seconds=1.25,
        cell_count=n_stages + 1,
        cell_area_um2=facts.cell_width_um * facts.cell_height_um * (n_stages + 1),
        error=None,
        settings={
            "technology_revision": "abcdef1234567890",
            "files_sha256": "1234567890abcdef",
        },
        facts=facts,
        geometry=geom,
        sigma_multiplier=sigma,
        start_n=2,
    )
    return tech, result, built


def _extract_section(doc: str, section_id: str) -> str:
    match = re.search(
        rf'<section\b[^>]*\bid="{re.escape(section_id)}"[^>]*>(.*?)</section>',
        doc,
        re.DOTALL,
    )
    assert match is not None, f"missing section #{section_id}"
    return match.group(1)


def _extract_netlist_payload(doc: str) -> dict:
    match = re.search(
        r'<script\s+type="application/json"\s+id="netlist-payload">(.*?)</script>',
        doc,
        re.DOTALL,
    )
    assert match is not None, "missing #netlist-payload script element"
    return json.loads(match.group(1))


def _window(qtbot, tech, solve_fn):
    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=600000)
    qtbot.addWidget(keep_alive(w))
    return w


# ---------------------------------------------------------------------------
# (1) Full met solve report
# ---------------------------------------------------------------------------


def test_met_solve_report_sections_inputs_results_svgs_and_netlist(qapp, pdk, tmp_path):
    tech, result, built = _rich_met_solve(pdk, tmp_path)

    doc = build_solve_report_html(
        tech, result, selected_stage=3, decks=built, theme_mode="dark",
    )
    assert doc.startswith("<!DOCTYPE html>\n")
    assert '<html lang="en" data-theme="dark">' in doc
    assert "max-tran 0.5 ns" in doc

    # export_solve_report writes a matching self-contained HTML file (and creates parents).
    out_path = tmp_path / "nested" / default_report_filename(result)
    written = export_solve_report(
        out_path, tech, result, selected_stage=3, decks=built, theme_mode="light",
    )
    assert written == out_path
    assert out_path.is_file()
    light_doc = out_path.read_text(encoding="utf-8")
    assert '<html lang="en" data-theme="light">' in light_doc

    # Exact section order: #schematic -> #inputs -> #results -> #waveform -> #netlist.
    section_ids = re.findall(r'<section\b[^>]*\bid="([^"]+)"', doc)
    assert section_ids == ["schematic", "inputs", "results", "waveform", "netlist"]
    nav_hrefs = re.findall(r'<nav\b[^>]*>.*?</nav>', doc, re.DOTALL)[0]
    assert re.findall(r'href="(#[^"]+)"', nav_hrefs) == [
        "#schematic", "#inputs", "#results", "#waveform", "#netlist",
    ]

    # All 6 input setup groups and key input values present.
    inputs_html = _extract_section(doc, "inputs")
    expected_input_groups = [
        "Route &amp; Cell",
        "Wire, Stack &amp; Geometry",
        "Same-Layer Side Routes",
        "Supply &amp; Operating Point",
        "Simulator &amp; Extraction",
        "Provenance &amp; Thresholds",
    ]
    for group_title in expected_input_groups:
        assert f'<th colspan="2">{group_title}</th>' in inputs_html, group_title
    assert result.route.layer in inputs_html
    assert "4000 µm" in inputs_html or "4 mm" in inputs_html
    assert inputs_html.count("opposite, phase 15°, stagger 0.5 (+500 µm)") == 2
    assert "Signal pitch" in inputs_html and "µm/bit" in inputs_html
    assert "Tracks / bit" in inputs_html
    assert "launched" in inputs_html
    assert "20 ns" in inputs_html
    assert "+5 %" in inputs_html
    assert "5 Ω" in inputs_html
    assert "3 σ" in inputs_html
    assert "ran 2.5 ps" in inputs_html
    assert built.key[:12] in inputs_html
    assert "abcdef123456" in inputs_html
    assert "1234567890ab" in inputs_html

    # Results: KPI strip, output registry groups, breakdown notes, per-stage table with zoom badge.
    results_html = _extract_section(doc, "results")
    assert 'class="kpi-strip"' in results_html
    assert results_html.count('class="kpi-card"') >= 5
    for group in outputs.groups():
        if any(outputs.shown(o, result) for o in outputs.in_group(group)):
            title_esc = outputs.group_title(group).replace("&", "&amp;")
            assert f'<th colspan="2">{title_esc}</th>' in results_html
    assert 'class="notes-block"' in results_html
    assert "Metric notes &amp; breakdowns" in results_html
    assert 'class="stage-block"' in results_html
    assert "Rise delay" in results_html and "Fall delay" in results_html
    assert "Rise tran" in results_html and "Fall tran" in results_html
    assert "IR drop (out rise)" in results_html
    assert "Rise 1σ (E / L)" in results_html
    assert 'Stage 3<span class="stage-badge">zoom</span>' in results_html
    assert 'Stage 1<span class="stage-badge">zoom</span>' not in results_html
    assert 'Stage 2<span class="stage-badge">zoom</span>' not in results_html
    assert 'Stage 4<span class="stage-badge">zoom</span>' not in results_html

    # Both dark and light SVGs embedded for both waveform and schematic.
    wave_html = _extract_section(doc, "waveform")
    schem_html = _extract_section(doc, "schematic")
    for name, sec in (("waveform", wave_html), ("schematic", schem_html)):
        assert '<div class="svg-dark"><svg' in sec, f"{name} missing dark svg"
        assert '<div class="svg-light"><svg' in sec, f"{name} missing light svg"
    assert "zoom stage 3" in schem_html

    # Zero external HTTP/HTTPS asset references (100% self-contained offline).
    doc_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", doc, flags=re.DOTALL)
    assert not re.search(r"<script\b[^>]*\bsrc=", doc, re.IGNORECASE)
    assert not re.search(r"<link\b[^>]*\bhref=", doc, re.IGNORECASE)
    assert not re.search(r"<img\b[^>]*\bsrc=", doc, re.IGNORECASE)
    assert not re.search(r'url\(\s*["\']?https?://', doc, re.IGNORECASE)
    # No HTML tags with http:// or https:// href/src/action attributes (XML xmlns is allowed).
    assert not re.search(
        r'\b(?:href|src|action|poster|data)\s*=\s*["\']https?://',
        doc_no_scripts,
        re.IGNORECASE,
    )
    # Strip SVG blocks and scripts to also verify no stray http(s):// in HTML tags.
    doc_no_svgs = re.sub(r"<svg\b[^>]*>.*?</svg>", "", doc_no_scripts, flags=re.DOTALL)
    for tag in re.findall(r"<[^>]+>", doc_no_svgs):
        assert "http://" not in tag.lower() and "https://" not in tag.lower(), tag

    # SPICE netlist payload decodes byte-for-byte to built.decks["cycle"].text.
    netlist_html = _extract_section(doc, "netlist")
    payload = _extract_netlist_payload(netlist_html)
    assert payload["text"] == built.decks["cycle"].text
    assert payload["edge"] == "cycle"
    assert payload["key"] == built.key
    assert payload["simulator"] == built.simulator_name

    # All interactive netlist viewer toolbar controls exist.
    for control_id in (
        "nl-search", "nl-prev", "nl-next", "nl-case", "nl-regex",
        "nl-filter", "nl-sections", "nl-wrap", "nl-expand",
        "nl-copy", "nl-download",
    ):
        assert f'id="{control_id}"' in netlist_html, f"missing control {control_id}"


def test_met_solve_report_all_html_and_svg_ids_are_unique(qapp, pdk, tmp_path):
    tech, result, built = _rich_met_solve(pdk, tmp_path)
    doc = build_solve_report_html(tech, result, selected_stage=3, decks=built)

    # EVERY id="..." across the entire HTML document (outside <script>) must be unique.
    doc_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", doc, flags=re.DOTALL)
    all_ids = re.findall(r'\bid="([^"]+)"', doc_no_scripts)
    assert all_ids
    duplicates = {k: v for k, v in Counter(all_ids).items() if v > 1}
    assert not duplicates, f"Duplicate HTML/SVG id attributes found: {duplicates}"


def test_netlist_script_tag_escaping_and_roundtrip(qapp, pdk, tmp_path):
    tech, result, built = _rich_met_solve(pdk, tmp_path)
    tricky_text = (
        "* tricky netlist with HTML/script breakouts\n"
        "* </script><script>alert(1)</script>\n"
        "* <!-- HTML comment marker -->\n"
        "* line sep \u2028 para sep \u2029\n"
        ".end\n"
    )
    cycle_deck = replace(built.decks["cycle"], text=tricky_text)
    tricky_decks = replace(built, decks={"cycle": cycle_deck})

    doc = build_solve_report_html(tech, result, decks=tricky_decks)
    netlist_html = _extract_section(doc, "netlist")

    # The raw <script id="netlist-payload"> block must not contain an unescaped
    # </script> or <!-- sequence that could prematurely close or corrupt parsing.
    match = re.search(
        r'<script\s+type="application/json"\s+id="netlist-payload">(.*?)</script>',
        netlist_html,
        re.DOTALL,
    )
    assert match is not None
    raw_json = match.group(1)
    assert "</script>" not in raw_json.lower()
    assert "<!--" not in raw_json
    assert "\u2028" not in raw_json
    assert "\u2029" not in raw_json

    # And the embedded JSON must still parse cleanly back to the exact text.
    decoded = json.loads(raw_json)
    assert decoded["text"] == tricky_text
    assert decoded["token_roles"] == [
        "variable", "type", "function", "keyword", "property",
        "string", "number", "comment", "operator",
    ]
    assert isinstance(decoded["line_tokens"], list)
    assert any(decoded["line_tokens"])


def test_technology_changed_key_mismatch_warning(qapp, pdk, tmp_path):
    tech, result, built = _rich_met_solve(pdk, tmp_path)
    mismatched_decks = replace(built, key="99998888777766665555444433332222")
    assert mismatched_decks.key != result.probe.key

    doc = build_solve_report_html(tech, result, decks=mismatched_decks)
    netlist_html = _extract_section(doc, "netlist")
    assert "The technology has changed since this solve" in netlist_html
    assert f"probe {mismatched_decks.key[:12]}" in netlist_html
    assert f"solved {result.probe.key[:12]}" in netlist_html


# ---------------------------------------------------------------------------
# (2) Non-met solve (cannot_meet with best_n, warnings, no probe)
# ---------------------------------------------------------------------------


def test_cannot_meet_solve_report_renders_best_attempt_and_placeholders(
    qapp, pdk, tmp_path,
):
    tech = fake_tech(pdk, tmp_path / "cache")
    route = make_route(pdk, length_um=5000.0)
    result = SolveResult(
        route=route,
        max_tran_s=0.15e-9,
        status="cannot_meet",
        n_stages=None,
        probe=None,
        best_n=6,
        best_worst_tran_s=0.22e-9,
        probe_keys=(),
        simulated=4,
        cached=0,
        ngspice_runs=4,
        seconds=0.8,
        cell_count=None,
        cell_area_um2=None,
        error=None,
        warnings=("Transition limit 0.15 ns could not be met at N=6",),
    )

    doc = build_solve_report_html(tech, result)

    assert "banner-warning" in doc
    assert "Transition limit 0.15 ns could not be met at N=6" in doc
    assert 'class="status-pill status-cannot_meet">Cannot meet</span>' in doc

    inputs_html = _extract_section(doc, "inputs")
    assert '<th colspan="2">Route &amp; Cell</th>' in inputs_html

    results_html = _extract_section(doc, "results")
    assert "Best stages tried" in results_html
    assert "6 stages" in results_html
    assert "Best worst transition" in results_html

    # Best-attempt schematic is still rendered in both themes.
    schem_html = _extract_section(doc, "schematic")
    assert '<div class="svg-dark"><svg' in schem_html
    assert '<div class="svg-light"><svg' in schem_html

    # Waveform and netlist show clean empty placeholders.
    wave_html = _extract_section(doc, "waveform")
    assert 'class="empty-box"' in wave_html
    assert "No end-of-line waveform recorded" in wave_html
    assert "<svg" not in wave_html

    netlist_html = _extract_section(doc, "netlist")
    assert 'class="empty-box"' in netlist_html
    assert "No SPICE netlist included" in netlist_html
    assert "Cannot meet" in netlist_html
    assert "netlist-payload" not in netlist_html


# ---------------------------------------------------------------------------
# (3) Netlist rebuild error handling
# ---------------------------------------------------------------------------


def test_netlist_rebuild_error_still_generates_clean_report(
    qapp, pdk, tmp_path, monkeypatch,
):
    tech, result, _built = _rich_met_solve(pdk, tmp_path)

    def boom(*args, **kwargs):
        raise ConfigError("missing model file for corner")

    monkeypatch.setattr("longhaul.gui.solve_report.probe_decks", boom)

    doc = build_solve_report_html(tech, result)
    assert '<section class="section" id="inputs">' in doc
    assert '<section class="section" id="results">' in doc
    assert '<section class="section" id="waveform">' in doc
    assert '<section class="section" id="schematic">' in doc

    netlist_html = _extract_section(doc, "netlist")
    assert 'class="empty-box"' in netlist_html
    assert "SPICE netlist could not be rebuilt: missing model file for corner" in netlist_html
    assert "netlist-payload" not in netlist_html


# ---------------------------------------------------------------------------
# (4) desktop.open_in_desktop_browser & _desktop_launch_env
# ---------------------------------------------------------------------------


def test_desktop_launch_env_restores_or_removes_no_bus_without_mutating_os_environ(
    monkeypatch,
):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", desktop.NO_BUS)

    # Case 1: Original address was saved before isolation -> restored in child env only.
    monkeypatch.setattr(desktop, "_ORIGINAL_DBUS_ADDRESS", "unix:path=/run/user/1000/bus")
    env_restored = desktop._desktop_launch_env()
    assert env_restored["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == desktop.NO_BUS

    # Case 2: No original address -> NO_BUS removed in child env only.
    monkeypatch.setattr(desktop, "_ORIGINAL_DBUS_ADDRESS", None)
    env_removed = desktop._desktop_launch_env()
    assert "DBUS_SESSION_BUS_ADDRESS" not in env_removed
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == desktop.NO_BUS

    # Case 3: Real address already present -> preserved verbatim.
    custom = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/custom-bus", "PATH": "/usr/bin"}
    assert desktop._desktop_launch_env(custom)["DBUS_SESSION_BUS_ADDRESS"] == (
        "unix:path=/tmp/custom-bus"
    )


def test_open_in_desktop_browser_uses_xdg_open_and_falls_back_to_webbrowser(
    tmp_path, monkeypatch,
):
    report = tmp_path / "report.html"
    report.write_text("<html></html>", encoding="utf-8")
    expected_uri = report.resolve().as_uri()

    monkeypatch.setattr(desktop.sys, "platform", "linux")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", desktop.NO_BUS)
    monkeypatch.setattr(desktop, "_ORIGINAL_DBUS_ADDRESS", "unix:path=/run/user/42/bus")

    popen_calls: list[tuple[list[str], dict]] = []
    wb_calls: list[str] = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append((cmd, kwargs))
        return object()

    monkeypatch.setattr(desktop.shutil, "which", lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None)
    monkeypatch.setattr(desktop.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(desktop.webbrowser, "open_new_tab", lambda uri: wb_calls.append(uri) or True)

    assert desktop.open_in_desktop_browser(report) is True
    assert len(popen_calls) == 1
    cmd, kwargs = popen_calls[0]
    assert cmd == ["/usr/bin/xdg-open", expected_uri]
    assert kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/42/bus"
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == desktop.NO_BUS
    assert wb_calls == []

    # Fallback when xdg-open is missing.
    popen_calls.clear()
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: None)
    assert desktop.open_in_desktop_browser(report) is True
    assert popen_calls == []
    assert wb_calls == [expected_uri]

    # Fallback when xdg-open raises OSError.
    wb_calls.clear()
    monkeypatch.setattr(desktop.shutil, "which", lambda _name: "/usr/bin/xdg-open")

    def boom_popen(*args, **kwargs):
        raise OSError("exec failed")

    monkeypatch.setattr(desktop.subprocess, "Popen", boom_popen)
    assert desktop.open_in_desktop_browser(report) is True
    assert wb_calls == [expected_uri]


# ---------------------------------------------------------------------------
# (5) MainWindow GUI integration
# ---------------------------------------------------------------------------


def test_export_report_button_enabled_state(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    state = {"status": "met", "block": False}
    started, release = threading.Event(), threading.Event()

    def solve_fn(tech_, route, max_tran_ns, cancel=None, progress=None):
        if state["block"]:
            started.set()
            release.wait(5)
        return canned(route, max_tran_ns, state["status"])

    w = _window(qtbot, tech, solve_fn)
    assert w.export_report_button.text() == "Export HTML report…"
    assert not w.export_report_button.isEnabled()  # before solve

    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.export_report_button.isEnabled()

    # Disabled while a solve is running.
    state["block"] = True
    w.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    assert w.solve_state == "running"
    assert not w.export_report_button.isEnabled()
    state["block"] = False
    release.set()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.export_report_button.isEnabled()

    # Enabled on cannot_meet too.
    state["status"] = "cannot_meet"
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "cannot_meet", timeout=5000)
    assert w.export_report_button.isEnabled()


def test_export_report_to_reflects_selected_stage(qtbot, pdk, tmp_path):
    tech, base_result, _built = _rich_met_solve(pdk, tmp_path, n_stages=4)

    def solve_fn(tech_, route, max_tran_ns, cancel=None, progress=None):
        decks = probe_decks(
            tech_, route, 4, end_kind="end_load", max_tran_ns=max_tran_ns,
        )
        probe = replace(
            base_result.probe,
            key=decks.key,
            stage_length_um=route.length_um / 4,
        )
        return replace(
            base_result,
            route=route,
            max_tran_s=max_tran_ns * 1e-9,
            probe=probe,
        )

    w = _window(qtbot, tech, solve_fn)
    with pytest.raises(ValueError, match="no current solve result"):
        w.export_report_to(tmp_path / "none.html")

    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.diagram.data is not None

    # Change diagram selected stage explicitly and export.
    w.diagram.select_stage(2)
    assert w.diagram.selected_stage == 2

    dest = tmp_path / "from_window.html"
    written = w.export_report_to(dest)
    assert written == dest
    doc = dest.read_text(encoding="utf-8")
    assert 'Stage 2<span class="stage-badge">zoom</span>' in doc
    assert "zoom stage 2" in doc
    assert 'Stage 3<span class="stage-badge">zoom</span>' not in doc


def test_make_export_report_dialog_configuration(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    w = _window(qtbot, tech, lambda *a, **kw: canned(a[1], a[2]))

    dialog, open_check = w._make_export_report_dialog("demo_report.html")
    try:
        assert isinstance(dialog, QFileDialog)
        assert isinstance(open_check, QCheckBox)
        assert dialog.testOption(QFileDialog.Option.DontUseNativeDialog)
        assert dialog.acceptMode() == QFileDialog.AcceptMode.AcceptSave
        assert dialog.defaultSuffix() == "html"
        assert open_check.text() == "Open in browser after saving"
        assert open_check.isChecked() is True
    finally:
        dialog.deleteLater()


def test_export_report_dialog_open_after_and_persistence(
    qtbot, pdk, tmp_path, monkeypatch,
):
    tech, base_result, _built = _rich_met_solve(pdk, tmp_path, n_stages=4)

    def solve_fn(tech_, route, max_tran_ns, cancel=None, progress=None):
        decks = probe_decks(
            tech_, route, 4, end_kind="end_load", max_tran_ns=max_tran_ns,
        )
        probe = replace(
            base_result.probe,
            key=decks.key,
            stage_length_um=route.length_um / 4,
        )
        return replace(
            base_result,
            route=route,
            max_tran_s=max_tran_ns * 1e-9,
            probe=probe,
        )

    w = _window(qtbot, tech, solve_fn)
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)

    opened: list[Path] = []
    monkeypatch.setattr(
        "longhaul.gui.main_window.open_in_desktop_browser",
        lambda p: opened.append(Path(p)) or True,
    )

    # 1. open_after=True -> calls open_in_desktop_browser and sets clickable file:// status link.
    dark_dest = tmp_path / "dark_report.html"
    monkeypatch.setattr(
        w,
        "_ask_report_export",
        lambda default: (str(dark_dest), "HTML report — dark theme (*.html)", True),
    )
    w._export_report_dialog()

    assert dark_dest.is_file()
    assert '<html lang="en" data-theme="dark">' in dark_dest.read_text(encoding="utf-8")
    assert opened == [dark_dest.resolve()]
    assert w.status_label.textFormat() == Qt.TextFormat.RichText
    assert f'href="{dark_dest.resolve().as_uri()}"' in w.status_label.text()

    # 2. open_after=False -> does NOT call open_in_desktop_browser, remembers unchecked state,
    #    honours light theme filter, and appends .html when suffix is missing.
    opened.clear()
    light_base = tmp_path / "light_report"  # no .html suffix
    monkeypatch.setattr(
        w,
        "_ask_report_export",
        lambda default: (str(light_base), "HTML report — light theme (*.html)", False),
    )
    w._export_report_dialog()

    expected_light = tmp_path / "light_report.html"
    assert expected_light.is_file()
    assert not light_base.exists()
    assert '<html lang="en" data-theme="light">' in expected_light.read_text(encoding="utf-8")
    assert opened == []

    # Subsequent dialog remembers the unchecked state.
    dialog, open_check = w._make_export_report_dialog("again.html")
    try:
        assert open_check.isChecked() is False
    finally:
        dialog.deleteLater()


def test_make_export_schematic_dialog_configuration(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    w = _window(qtbot, tech, lambda *a, **kw: canned(a[1], a[2]))

    dialog, open_check = w._make_export_schematic_dialog("demo_schematic.svg")
    try:
        assert isinstance(dialog, QFileDialog)
        assert isinstance(open_check, QCheckBox)
        assert dialog.testOption(QFileDialog.Option.DontUseNativeDialog)
        assert dialog.acceptMode() == QFileDialog.AcceptMode.AcceptSave
        assert open_check.text() == "Open after saving"
        assert open_check.isChecked() is True
    finally:
        dialog.deleteLater()


def test_export_schematic_dialog_open_after_and_clickable_status(
    qtbot, pdk, tmp_path, monkeypatch,
):
    tech, base_result, _built = _rich_met_solve(pdk, tmp_path, n_stages=4)
    w = _window(qtbot, tech, lambda *a, **kw: base_result)
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.export_schematic_button.isEnabled()

    opened: list[Path] = []
    monkeypatch.setattr(
        "longhaul.gui.main_window.open_with_desktop_handler",
        lambda p: opened.append(Path(p)) or True,
    )

    # 1. open_after=True -> launches default viewer and sets clickable file:// status link.
    svg_dest = tmp_path / "schem_dark.svg"
    monkeypatch.setattr(
        w,
        "_ask_schematic_export",
        lambda default: (str(svg_dest), "SVG — dark theme (*.svg)", True),
    )
    w._export_schematic_dialog()

    assert svg_dest.is_file()
    assert "<svg" in svg_dest.read_text(encoding="utf-8")
    assert opened == [svg_dest.resolve()]
    assert w.status_label.textFormat() == Qt.TextFormat.RichText
    assert f'href="{svg_dest.resolve().as_uri()}"' in w.status_label.text()

    # 2. open_after=False -> skips launcher, remembers unchecked state, appends .png for PNG filter.
    opened.clear()
    png_base = tmp_path / "schem_light"
    monkeypatch.setattr(
        w,
        "_ask_schematic_export",
        lambda default: (str(png_base), "PNG — light theme (*.png)", False),
    )
    w._export_schematic_dialog()

    expected_png = tmp_path / "schem_light.png"
    assert expected_png.is_file()
    assert expected_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert opened == []
    assert w.status_label.textFormat() == Qt.TextFormat.RichText
    assert f'href="{expected_png.resolve().as_uri()}"' in w.status_label.text()

    dialog, open_check = w._make_export_schematic_dialog("again.svg")
    try:
        assert open_check.isChecked() is False
    finally:
        dialog.deleteLater()


def test_shielded_solve_report_shows_both_sides_the_same_and_signal_pitch(qapp, pdk, tmp_path):
    tech, result, _built = _rich_met_solve(pdk, tmp_path)
    route = replace(result.route, shielded=True)
    result = replace(result, route=route, geometry=track_geometry(tech.stack, route))
    doc = build_solve_report_html(
        tech, result, selected_stage=2, theme_mode="dark", include_netlist=False,
    )
    inputs_html = _extract_section(doc, "inputs")
    # Both neighbor rows carry the same shield text; no switching settings apply.
    assert inputs_html.count(">Left neighbor</td>") == 1
    assert inputs_html.count(">Right neighbor</td>") == 1
    shield_rows = re.findall(r"<td class=\"k\">(Left|Right) neighbor</td><td[^>]*>(.*?)<",
                             inputs_html)
    assert len(shield_rows) == 2
    assert shield_rows[0][1] == shield_rows[1][1]
    # Shielded text includes shield mode and grounded-shield detail on both sides.
    assert inputs_html.count("Grounded shield wire with periodic taps") == 2
    assert "Signal pitch" in inputs_html and "µm/bit" in inputs_html
    assert "Tracks / bit" in inputs_html
    assert "20 ns" in inputs_html
    # The schematic shows shield wires on both neighbor lanes.
    schem_html = _extract_section(doc, "schematic")
    assert schem_html.count("grounded shield") >= 2

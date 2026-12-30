"""Self-contained HTML report generator for the Solve tab.

Produces a single offline HTML file containing:
  1. Symbolic route schematic (Overview + Zoom, dark + light SVGs)
  2. Everything that goes into the shown result (multi-column dense tables)
  3. Results (KPI summary strip, full output-registry tables, per-stage breakdown)
  4. End-of-line waveform (scalable dark + light SVGs)
  5. SPICE netlist in an interactive syntax-highlighted code viewer with search,
     regex, line filtering, section jump-to, copy, and .sp download.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import longhaul
from longhaul import outputs
from longhaul.config import resolve_models
from longhaul.gui import format as gui_format
from longhaul.gui.netlist_window import STOP_TIME_NOTE
from longhaul.gui.route_diagram import RouteDiagramData, render_schematic_svg
from longhaul.gui.solve_waveform import render_waveform_svg
from longhaul.model import applied_vdd, end_spec, track_geometry, wire_geometry
from longhaul.sides import Aggressor
from longhaul.probe import ProbeDecks, probe_decks
from longhaul.solve import SolveResult
from longhaul.tech import Tech

_ASSETS_DIR = Path(__file__).parent / "report_assets"

_SUMMARY_METRICS = (
    ("Base delay", "delay_base_s"),
    ("Late variation delay", "delay_late_s"),
    ("Arrival window", "window_s"),
    ("Late variation delay / length", "delay_per_um_s"),
    ("Stages", "n_stages"),
    ("Energy / cycle", "energy_cycle_j"),
    ("Total cell area", "area_um2"),
    ("Signal pitch", "um_per_bit"),
)

_STATUS_LABELS = {
    "met": "Met",
    "cannot_meet": "Cannot meet",
    "failed": "Failed",
    "cancelled": "Cancelled",
}

_SVG_OPEN_RE = re.compile(r"<svg\b[^>]*>", re.DOTALL)
_SVG_ID_RE = re.compile(r'\bid="([^"]+)"')


@lru_cache(maxsize=4)
def _read_asset(name: str) -> str:
    return (_ASSETS_DIR / name).read_text(encoding="utf-8")


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def _safe_json_for_script(data: Any) -> str:
    """Serialize JSON safely for embedding inside a <script> element."""
    raw = json.dumps(data, ensure_ascii=False)
    return (raw.replace("</", "\\u003c/")
               .replace("<!--", "\\u003c!--")
               .replace("\u2028", "\\u2028")
               .replace("\u2029", "\\u2029"))


def _inline_svg(svg_text: str, id_prefix: str) -> str:
    """Prepare a standalone SVG document for safe inline HTML5 embedding.

    Strips the XML prolog/DOCTYPE, removes fixed physical width/height when a
    viewBox is present so CSS controls responsive sizing, and prefixes every
    internal SVG id so multiple embedded SVGs never collide.
    """
    start = svg_text.find("<svg")
    if start < 0:
        return svg_text
    body = svg_text[start:]

    def _strip_fixed_dims(match: re.Match[str]) -> str:
        tag = match.group(0)
        if "viewBox=" not in tag:
            return tag
        tag = re.sub(r'\s+width="[^"]*"', "", tag)
        tag = re.sub(r'\s+height="[^"]*"', "", tag)
        return tag

    body = _SVG_OPEN_RE.sub(_strip_fixed_dims, body, count=1)

    # Scope matplotlib's global `<style type="text/css">*{...}</style>` so it
    # never leaks outside this inline SVG into the surrounding HTML document.
    svg_scope_id = f"{id_prefix}svg"
    body = re.sub(
        r"<svg\b",
        f'<svg id="{svg_scope_id}"',
        body,
        count=1,
    )
    body = re.sub(
        r"(<style\b[^>]*>)\s*\*\s*\{",
        rf"\1#{svg_scope_id} *{{",
        body,
    )

    seen_counts: dict[str, int] = {}
    id_map: dict[str, str] = {}

    def _replace_id(match: re.Match[str]) -> str:
        old = match.group(1)
        if old == svg_scope_id:
            return match.group(0)
        count = seen_counts.get(old, 0) + 1
        seen_counts[old] = count
        if count == 1:
            new_id = f"{id_prefix}{old}"
            id_map[old] = new_id
        else:
            new_id = f"{id_prefix}{old}-{count}"
        return f'id="{new_id}"'

    body = _SVG_ID_RE.sub(_replace_id, body)
    if id_map:
        body = re.sub(
            r'url\(#([^)]+)\)',
            lambda m: f"url(#{id_map[m.group(1)]})" if m.group(1) in id_map else m.group(0),
            body,
        )
        body = re.sub(
            r'((?:xlink:)?href=")#([^"]+)(")',
            lambda m: (f"{m.group(1)}#{id_map[m.group(2)]}{m.group(3)}"
                       if m.group(2) in id_map else m.group(0)),
            body,
        )
    return body


def _stem_base(result: SolveResult) -> str:
    r = result.route
    if result.n_stages is not None:
        return f"{r.layer}_{r.family}{r.drive}_L{r.length_um:g}_N{result.n_stages}"
    return f"{r.layer}_{r.family}{r.drive}_L{r.length_um:g}"


def default_report_filename(result: SolveResult) -> str:
    """Default `.html` filename for a Solve report save dialog."""
    return f"{_stem_base(result)}_report.html"


def _fmt_neighbor(agg, stage_um: float | None) -> tuple[str, str | None]:
    mode = agg.mode
    parts = [mode]
    if mode in ("same", "opposite"):
        parts.append(f"phase {agg.phase_deg:g}°")
        if agg.stagger != 0:
            if stage_um is not None:
                shift = agg.stagger * stage_um
                parts.append(
                    f"stagger {agg.stagger:g} "
                    f"({gui_format.format_route_length(shift, signed=True, sig=3)})")
            else:
                parts.append(f"stagger {agg.stagger:g}")
        else:
            parts.append("no stagger")
        detail = "Secondary (outer) aggressor active in cycle deck"
    elif mode == "static0":
        detail = "Driver held at 0 V; no outer aggressor"
    else:
        detail = "Grounded shield wire with periodic taps; no repeaters or outer aggressor"
    return ", ".join(parts), detail


def _input_groups(
    tech: Tech,
    result: SolveResult,
    *,
    max_tran_s: float,
    sigma: float,
) -> list[tuple[str, list[tuple[str, str, str | None]]]]:
    """Every input, technology setting, and provenance fact behind `result`."""
    cfg = tech.cfg
    pvt = tech.pvt
    th = tech.th
    route = result.route
    facts = result.facts
    probe = result.probe
    settings = result.settings or {}

    try:
        cell = tech.catalog.get(route.vth, route.family, route.drive)
    except Exception:  # noqa: BLE001
        cell = None

    try:
        width_um, spacing_um, actual_cuts = wire_geometry(tech.stack, route)
    except Exception:  # noqa: BLE001
        width_um = spacing_um = None
        actual_cuts = route.via_cuts

    geom = result.geometry
    if geom is None:
        try:
            geom = track_geometry(tech.stack, route)
        except Exception:  # noqa: BLE001
            geom = None

    vdd_applied = (facts.vdd if facts is not None
                   else applied_vdd(pvt.voltage, route.vdd_boost_pct))
    stage_um = probe.stage_length_um if probe is not None else (
        route.length_um / result.n_stages if result.n_stages else None
    )

    # 1. Route & Cell
    route_rows: list[tuple[str, str, str | None]] = [
        ("Length", gui_format.format_route_length(route.length_um), None),
        ("Vth", route.vth, None),
        ("Family / Drive", f"{route.family} · drive {route.drive}", None),
    ]
    cell_name = facts.cell_name if facts is not None else (cell.name if cell else None)
    if cell_name:
        polarity = ""
        if cell is not None:
            polarity = " (inverting)" if cell.inverting else " (non-inverting)"
        route_rows.append(("Resolved cell", f"{cell_name}{polarity}", None))
    if facts is not None:
        area = facts.cell_width_um * facts.cell_height_um
        route_rows.append((
            "Cell footprint",
            f"{facts.cell_width_um:.3g} × {facts.cell_height_um:.3g} µm ({area:.3g} µm²)",
            None,
        ))
    elif cell is not None:
        area = cell.width_um * cell.height_um
        route_rows.append((
            "Cell footprint",
            f"{cell.width_um:.3g} × {cell.height_um:.3g} µm ({area:.3g} µm²)",
            None,
        ))
    route_rows.append(("Max transition", gui_format.format_limit_ns(max_tran_s), None))
    route_rows.append((
        "Variation (N sigma)",
        f"{sigma:g} σ" if sigma > 0 else "0 (disabled)",
        "LVF OCV sigma multiplier applied to delay bounds",
    ))
    predriver_name = route.predriver or cfg.predriver
    try:
        pd_cell = tech.catalog.resolve_predriver(
            predriver_name, route.vth, cfg.end_load_family, cfg.end_load_drive)
        pd_desc = pd_cell.name + (" (inverting)" if pd_cell.inverting else " (buffer)")
    except Exception:  # noqa: BLE001
        pd_desc = predriver_name or f"{cfg.end_load_family}_{cfg.end_load_drive}"
    route_rows.append(("Pre-driver", pd_desc, "Drives stage 1 input and active neighbor sources"))
    end_cfg_str = f"{cfg.end_load_family}_{cfg.end_load_drive}"
    route_rows.append(("End load setting", end_cfg_str, "Always enabled"))
    end_kind = probe.end_kind if probe is not None else (
        facts.end_kind if facts is not None and facts.end_kind else None
    )
    if end_kind:
        end_cell = probe.end_cell if probe is not None else (facts.restorer_cell if facts else None)
        if not end_cell and end_kind != "open":
            try:
                spec = end_spec(cfg, tech.catalog, route, end_kind)
                end_cell = spec.cell.name if spec.cell is not None else None
            except Exception:  # noqa: BLE001
                end_cell = None
        if end_kind == "restorer":
            fanout = probe.end_fanout if probe is not None else cfg.restore_fanout
            end_desc = f"restorer ({end_cell or cfg.restore_family} × {fanout})"
        elif end_kind == "end_load":
            end_desc = f"end load ({end_cell})" if end_cell else "end load"
        else:
            end_desc = "open"
        route_rows.append(("Actual end structure", end_desc, None))
    pol_text = cfg.polarity_policy
    if cfg.polarity_policy != "allow_invert":
        pol_text += f" (restorer {cfg.restore_family}_{cfg.restore_drive} × {cfg.restore_fanout})"
    route_rows.append(("Polarity policy", pol_text, None))

    # 2. Wire, Stack & Geometry
    wire_rows: list[tuple[str, str, str | None]] = [
        ("Routing layer", route.layer, None),
    ]
    if width_um is not None:
        wire_rows.append((
            "Width",
            f"{gui_format.format_multiplier(route.width_factor)} ({width_um:.4g} µm)",
            None,
        ))
    else:
        wire_rows.append(("Width", gui_format.format_multiplier(route.width_factor), None))
    if geom is not None:
        snap = "exact" if geom.exact else f"snapped from {geom.min_space_um:.4g} µm"
        wire_rows.append((
            "Spacing",
            f"{gui_format.format_multiplier(route.spacing_factor)} ({geom.space_um:.4g} µm, {snap})",
            f"Requested space {geom.min_space_um:.4g} µm; track-snapped space {geom.space_um:.4g} µm",
        ))
        skip_note = (f", {geom.skipped} track(s) skipped" if geom.skipped else "")
        wire_rows.append(("Track pitch", f"{geom.pitch_um:.4g} µm{skip_note}", None))
        if geom.um_per_bit is not None:
            wire_rows.append((
                "Signal pitch", f"{geom.um_per_bit:.4g} µm/bit",
                ("Shielded: 2 × k × pitch (shield shared by two bits)"
                 if route.shielded else "k × pitch (one victim per bit)")))
        wire_rows.append((
            "Tracks / bit", str(geom.tracks_per_bit),
            ("Shielded: 2 × k tracks per bit (shield shared by two bits)"
             if route.shielded else "k tracks per bit (one victim per bit)")))
        wire_rows.append((
            "Shielded", "yes (minimum-width ground shield on both sides)"
            if route.shielded else "no", None))
    elif spacing_um is not None:
        wire_rows.append((
            "Spacing",
            f"{gui_format.format_multiplier(route.spacing_factor)} ({spacing_um:.4g} µm)",
            None,
        ))
    else:
        wire_rows.append(("Spacing", gui_format.format_multiplier(route.spacing_factor), None))
    via_text = (f"{route.via_cuts} (promoted to {actual_cuts})"
                if actual_cuts != route.via_cuts else str(route.via_cuts))
    wire_rows.append(("Via cuts", via_text, None))
    if route.below_layer == "FOX":
        wire_rows.append(("Layer below", "FOX (substrate)", None))
    else:
        wire_rows.append((
            "Layer below",
            f"{route.below_layer} · density {route.below_density * 100:g}% · scale {route.below_scale:g}×",
            None,
        ))
    if route.above_layer == "none":
        wire_rows.append(("Layer above", "None", None))
    else:
        wire_rows.append((
            "Layer above",
            f"{route.above_layer} · density {route.above_density * 100:g}% · scale {route.above_scale:g}×",
            None,
        ))

    # 3. Same-Layer Side Routes (symmetric: both sides are the same)
    sides = route.sides
    aggressor = Aggressor("shield") if route.shielded else sides.aggressor
    neighbor_val, neighbor_det = _fmt_neighbor(aggressor, stage_um)
    outer_sides = (["left", "right"]
                   if not route.shielded and aggressor.mode in ("same", "opposite")
                   else [])
    side_rows: list[tuple[str, str, str | None]] = [
        ("Shielded", "yes" if route.shielded else "no",
         "Both neighbors are minimum-width grounded shield wires"),
        ("Timing mode",
         "n/a (shielded)" if route.shielded else sides.timing,
         "launched = driven at stage 1 input; aligned = phase aligned at victim"),
        ("Cycle period", gui_format.format_period_ns(sides.period_ns), None),
        ("Left neighbor", neighbor_val, neighbor_det),
        ("Right neighbor", neighbor_val, neighbor_det),
        ("Outer aggressors", ", ".join(outer_sides) if outer_sides else "None",
         "Secondary outer routes simulated beyond switching neighbors"),
        ("Shield tap pitch", f"{cfg.shield_tap_um:g} µm",
         "Ground tap spacing along shielded neighbor routes"),
    ]

    # 4. Supply & Operating Point
    boost_text = (f"{route.vdd_boost_pct:+g} %" if route.vdd_boost_pct != 0 else "0 %")
    supply_rows: list[tuple[str, str, str | None]] = [
        ("PVT corner", pvt.corner, None),
        ("Temperature", f"{pvt.temperature:g} °C", None),
        ("Liberty nominal VDD", f"{pvt.voltage:.4g} V", None),
        ("VDD boost", boost_text, None),
        ("Applied source VDD", f"{vdd_applied:.4g} V", None),
        ("Supply R", f"{route.supply_pin_ohms:g} Ω",
         "Series resistance per repeater supply rail for self-IR-drop measurement"),
        ("IR drop window", f"{cfg.ir_window_start_pct:g}% – {cfg.ir_window_end_pct:g}%",
         "Output-voltage transition window over which cell-pin VDD drop is sampled"),
    ]
    decap_obj = tech.catalog.resolve_decap(route.decap_cell) if route.decap_count > 0 else None
    decap_name = (facts.decap_cell if facts is not None and facts.decap_cell
                  else (decap_obj.name if decap_obj is not None else route.decap_cell))
    decap_area = (facts.decap_area_um2 if facts is not None else 0.0)
    if route.decap_count > 0:
        supply_rows.append(("Decap cell", decap_name or "—", None))
        driver_count = (
            facts.n_stages + (1 if facts.end_kind == "restorer" else 0)
            if facts is not None and facts.n_stages > 0 else 0
        )
        if decap_area > 0 and driver_count > 0:
            decap_val = (
                f"{route.decap_count} "
                f"({decap_area / driver_count:.3g} µm² / stage, {decap_area:.3g} µm² total)"
            )
        elif decap_area > 0:
            decap_val = f"{route.decap_count} ({decap_area:.3g} µm² total)"
        else:
            decap_val = str(route.decap_count)
        supply_rows.append((
            "Decaps / stage", decap_val,
            "Per-stage decoupling capacitors on all stage drivers (excluding pre-drivers and end loads)"))
        supply_rows.append(("Decap R", f"{route.decap_pin_ohms:g} Ω",
                            "VDD/VSS series resistance between the driver and each decap instance"))
    else:
        supply_rows.append(("Decaps / stage", "0 (none)", None))

    # 5. Simulator & Extraction
    sim_id = getattr(getattr(tech, "transient_backend", None), "identity", None) or ""
    sim_first = sim_id.splitlines()[0].strip() if sim_id else ""
    if cfg.tran_step_auto:
        divisor = cfg.tran_step_divisor.for_layer(route.layer)
        step_cfg = f"auto (÷ {divisor:g}, × {cfg.tran_step_scale:g})"
    else:
        step_cfg = f"{cfg.tran_step_ps:g} ps"
    if probe is not None and probe.tran_step_ps is not None:
        step_cfg += f" · ran {probe.tran_step_ps:g} ps"

    rc_backend_id = getattr(getattr(tech, "wire_rc_backend", None), "identity", None)
    rc_desc = cfg.rc_backend
    if cfg.rc_corner:
        rc_desc += f" ({cfg.rc_corner})"
    if cfg.magic_style:
        rc_desc += f" · style {cfg.magic_style}"

    lpe_sources: list[str] = []
    if cfg.lpe_prebuilt_libraries:
        lpe_sources.append(f"{len(cfg.lpe_prebuilt_libraries)} prebuilt lib(s)")
    if cfg.lpe_prebuilt:
        lpe_sources.append(f"{len(cfg.lpe_prebuilt)} prebuilt dir(s)")
    if cfg.lpe_gds is not None:
        lpe_sources.append(f"GDS ({cfg.lpe_gds.name})")
    if lpe_sources:
        lpe_text = f"{', '.join(lpe_sources)}; reduce={cfg.reduce_algorithm}"
        lpe_detail = (f"algorithm={cfg.reduce_algorithm}, tau={cfg.reduce_tau:g} s, "
                      f"max_fill={cfg.reduce_max_fill}, r_threshold={cfg.reduce_r_threshold:g} Ω, "
                      f"short_body_to_rail={cfg.reduce_short_body_to_rail}")
    else:
        lpe_text = "Schematic netlists (no LPE)"
        lpe_detail = None

    mesh_text = ("auto" if cfg.mesh == "auto"
                 else f"{cfg.mesh:g} um max piece")
    mesh_detail = (f"RC fraction {cfg.mesh_rc_fraction.for_layer(route.layer):g} "
                   f"of the coarse worst transition")
    sim_rows: list[tuple[str, str, str | None]] = [
        ("Simulator", cfg.simulator, sim_id or None),
        ("Wire mesh", mesh_text, mesh_detail),
        ("Transient step", step_cfg, None),
        ("Delay target swing", f"{cfg.delay_target_swing_pct:g} %", None),
        ("RC backend", rc_desc, str(rc_backend_id) if rc_backend_id else None),
    ]
    if cfg.tc_reference_c is not None:
        sim_rows.append(("Metal TC reference", f"{cfg.tc_reference_c:g} °C", None))
    sim_rows.append(("Cell parasitics / LPE", lpe_text, lpe_detail))
    if cfg.simulator_args:
        sim_rows.append(("Simulator args", " ".join(cfg.simulator_args), None))
    if cfg.deck_lines:
        sim_rows.append((
            "Extra deck lines",
            f"{len(cfg.deck_lines)} line(s)",
            "\n".join(cfg.deck_lines),
        ))
    if sim_first and sim_first != cfg.simulator:
        sim_rows.append(("Simulator banner", sim_first[:64], sim_id))

    # 6. Provenance & Thresholds
    try:
        resolved_models = resolve_models(cfg.models, pvt.corner, (route.vth,))
        models_val = ", ".join(
            f"{m.path.name}:{m.section}" if m.section else m.path.name
            for m in resolved_models
        ) or "None"
        models_det = "\n".join(
            f"{m.path} ({m.section})" if m.section else str(m.path)
            for m in resolved_models
        ) or None
    except Exception:  # noqa: BLE001
        models_val = f"{len(cfg.models)} configured"
        models_det = None

    prov_rows: list[tuple[str, str, str | None]] = [
        ("Config file", cfg.path.name, str(Path(cfg.path).resolve())),
        ("Device models", models_val, models_det),
        ("Input thresholds", f"rise {th.input_rise:g}%, fall {th.input_fall:g}%", None),
        ("Slew thresholds",
         (f"rise {th.slew_lower_rise:g}–{th.slew_upper_rise:g}%, "
          f"fall {th.slew_lower_fall:g}–{th.slew_upper_fall:g}%"), None),
    ]
    if cfg.osdi:
        prov_rows.append((
            "OSDI modules",
            ", ".join(p.name for p in cfg.osdi),
            "\n".join(str(p) for p in cfg.osdi),
        ))
    if probe is not None:
        prov_rows.append(("Probe key", probe.key[:12], probe.key))
    tech_rev = getattr(tech, "revision", None) or settings.get("technology_revision")
    if tech_rev:
        prov_rows.append(("Tech revision", str(tech_rev)[:12], str(tech_rev)))
    files_sha = settings.get("files_sha256")
    if files_sha:
        prov_rows.append(("Input files SHA-256", str(files_sha)[:12], str(files_sha)))
    prov_rows.append((
        "Solve effort",
        (f"{result.simulated} sim · {result.cached} cached · {result.ngspice_runs} runs · "
         f"{result.seconds:.2f} s"),
        f"Configured scan started at N={result.start_n}",
    ))
    prov_rows.append(("Longhaul version", longhaul.__version__, None))

    return [
        ("Route & Cell", route_rows),
        ("Wire, Stack & Geometry", wire_rows),
        ("Same-Layer Side Routes", side_rows),
        ("Supply & Operating Point", supply_rows),
        ("Simulator & Extraction", sim_rows),
        ("Provenance & Thresholds", prov_rows),
    ]


def _render_kv_grid(
    groups: list[tuple[str, list[tuple[str, str, str | None]]]],
    *,
    cols_class: str = "",
) -> str:
    cards: list[str] = []
    for title, rows in groups:
        if not rows:
            continue
        trs: list[str] = []
        for label, value, detail in rows:
            indent_cls = " indent" if label.startswith("  ") else ""
            clean_label = label.lstrip()
            if detail:
                v_cell = (
                    f'<td class="v has-detail" title="{_esc(detail)}">'
                    f'{_esc(value)}<span class="detail-hint" aria-hidden="true">&#9432;</span></td>'
                )
            else:
                v_cell = f'<td class="v">{_esc(value)}</td>'
            trs.append(f'<tr><td class="k{indent_cls}">{_esc(clean_label)}</td>{v_cell}</tr>')
        cards.append(
            '<div class="kv-group">'
            '<table class="kv-table">'
            f'<thead><tr><th colspan="2">{_esc(title)}</th></tr></thead>'
            f'<tbody>{"".join(trs)}</tbody>'
            '</table></div>'
        )
    grid_cls = f"kv-grid {cols_class}".strip()
    return f'<div class="{grid_cls}">{"".join(cards)}</div>'


def _results_section_html(
    result: SolveResult,
    *,
    selected_stage: int | None,
) -> str:
    """KPI strip, full output-registry tables, breakdown notes, and per-stage table."""
    parts: list[str] = []
    vals = outputs.values(result)

    # 1. KPI Summary strip
    kpis: list[tuple[str, str]] = []
    if result.probe is not None:
        for _lbl, name in _SUMMARY_METRICS:
            val = vals[name]
            if val is None:
                continue
            out = outputs.by_name(name)
            kpis.append((gui_format.output_label(out, result),
                         gui_format.format_output(out, val, result)))
    else:
        kpis.append(("Status", _STATUS_LABELS.get(result.status, result.status)))
        kpis.append(("Max transition limit", gui_format.format_limit_ns(result.max_tran_s)))
        if result.best_n is not None:
            kpis.append(("Best stages tried", gui_format.count_noun(result.best_n, "stage")))
        if result.best_worst_tran_s is not None:
            kpis.append(("Best worst transition", gui_format.format_time(result.best_worst_tran_s)))

    if kpis:
        kpi_cards = "".join(
            f'<div class="kpi-card"><div class="kpi-label">{_esc(k)}</div>'
            f'<div class="kpi-value">{_esc(v)}</div></div>'
            for k, v in kpis
        )
        parts.append(f'<div class="kpi-strip">{kpi_cards}</div>')

    # 2. Full output-registry groups
    result_groups: list[tuple[str, list[tuple[str, str, str | None]]]] = []
    detail_notes: list[tuple[str, str]] = []
    for group in outputs.groups():
        entries = [o for o in outputs.in_group(group) if outputs.shown(o, result)]
        if not entries:
            continue
        rows: list[tuple[str, str, str | None]] = []
        for out in entries:
            lbl = gui_format.output_label(out, result)
            shown = gui_format.format_output(out, vals[out.name], result)
            raw_detail = out.detail(result) if out.detail is not None else None
            detail = gui_format.unit_text(raw_detail) if raw_detail else None
            rows.append((lbl, shown, detail))
            if detail:
                detail_notes.append((f"{outputs.group_title(group)} · {lbl.strip()}", detail))
        result_groups.append((outputs.group_title(group), rows))

    if result_groups:
        parts.append(_render_kv_grid(result_groups))
    else:
        parts.append('<div class="empty-box">No simulated metrics recorded for this solve.</div>')

    # 3. Per-stage breakdown table
    probe = result.probe
    if probe is not None:
        stage_html = _per_stage_table_html(result, probe, selected_stage=selected_stage)
        if stage_html:
            parts.append(stage_html)

    # 4. Calculation / breakdown notes
    if detail_notes:
        note_cards = "".join(
            f'<div class="note-item"><div class="note-item-title">{_esc(title)}</div>'
            f'<pre>{_esc(text)}</pre></div>'
            for title, text in detail_notes
        )
        parts.append(
            '<details class="notes-block">'
            f'<summary>Metric notes &amp; breakdowns ({len(detail_notes)})</summary>'
            f'<div class="notes-list">{note_cards}</div>'
            '</details>'
        )

    return "".join(parts)


def _per_stage_table_html(
    result: SolveResult,
    probe,
    *,
    selected_stage: int | None,
) -> str:
    n_rows = max(
        probe.n_stages,
        len(probe.stage_delay_rise_s),
        len(probe.stage_delay_fall_s),
        len(probe.tran_rise_s),
        len(probe.tran_fall_s),
        len(probe.stage_ir_out_rise_v),
        len(probe.stage_ir_out_fall_v),
    )
    if n_rows <= 0:
        return ""

    has_delay = bool(probe.stage_delay_rise_s or probe.stage_delay_fall_s)
    has_tran = bool(probe.tran_rise_s or probe.tran_fall_s)
    has_ir = bool(
        any(v is not None for v in probe.stage_ir_out_rise_v)
        or any(v is not None for v in probe.stage_ir_out_fall_v)
    )
    has_var = (
        result.sigma_multiplier > 0
        and bool(
            probe.stage_sigma_rise_early_s
            or probe.stage_sigma_rise_late_s
            or probe.stage_sigma_fall_early_s
            or probe.stage_sigma_fall_late_s
        )
    )
    if not (has_delay or has_tran or has_ir or has_var):
        return ""

    vdd = result.facts.vdd if result.facts is not None else None

    def _at(seq, idx):
        return seq[idx] if idx < len(seq) else None

    worst_delay = max(
        (v for v in (*probe.stage_delay_rise_s, *probe.stage_delay_fall_s) if v is not None),
        default=None,
    )
    worst_tran = max(
        (v for v in (*probe.tran_rise_s, *probe.tran_fall_s) if v is not None),
        default=None,
    )
    worst_ir = max(
        (v for v in (*probe.stage_ir_out_rise_v, *probe.stage_ir_out_fall_v) if v is not None),
        default=None,
    )

    headers = ["Stage"]
    if has_delay:
        headers.extend(["Rise delay", "Fall delay"])
    if has_tran:
        headers.extend(["Rise tran", "Fall tran"])
    if has_ir:
        headers.extend(["IR drop (out rise)", "IR drop (out fall)"])
    if has_var:
        headers.extend(["Rise 1σ (E / L)", "Fall 1σ (E / L)"])

    def _fmt_ir_cell(volts: float | None) -> str:
        if volts is None:
            return gui_format.EM_DASH
        mv = f"{volts * 1e3:.2f} mV"
        if vdd and vdd > 0:
            pct = 100.0 * volts / vdd
            return f"{pct:.2f} % ({mv})"
        return mv

    def _is_worst(val: float | None, target: float | None) -> bool:
        return val is not None and target is not None and abs(val - target) <= 1e-18

    body_rows: list[str] = []
    for idx in range(n_rows):
        stage_no = idx + 1
        if stage_no <= probe.n_stages:
            name = f"Stage {stage_no}"
            if selected_stage == stage_no:
                name_html = f'{_esc(name)}<span class="stage-badge">zoom</span>'
            else:
                name_html = _esc(name)
        else:
            name_html = _esc("Restorer" if probe.end_kind == "restorer" else f"End {stage_no}")

        cells = [f"<td>{name_html}</td>"]
        if has_delay:
            dr = _at(probe.stage_delay_rise_s, idx)
            df = _at(probe.stage_delay_fall_s, idx)
            cls_r = ' class="worst-cell"' if _is_worst(dr, worst_delay) else ""
            cls_f = ' class="worst-cell"' if _is_worst(df, worst_delay) else ""
            cells.append(f"<td{cls_r}>{_esc(gui_format.format_time(dr))}</td>")
            cells.append(f"<td{cls_f}>{_esc(gui_format.format_time(df))}</td>")
        if has_tran:
            tr = _at(probe.tran_rise_s, idx)
            tf = _at(probe.tran_fall_s, idx)
            cls_r = ' class="worst-cell"' if _is_worst(tr, worst_tran) else ""
            cls_f = ' class="worst-cell"' if _is_worst(tf, worst_tran) else ""
            cells.append(f"<td{cls_r}>{_esc(gui_format.format_time(tr))}</td>")
            cells.append(f"<td{cls_f}>{_esc(gui_format.format_time(tf))}</td>")
        if has_ir:
            ir_r = _at(probe.stage_ir_out_rise_v, idx)
            ir_f = _at(probe.stage_ir_out_fall_v, idx)
            cls_r = ' class="worst-cell"' if _is_worst(ir_r, worst_ir) else ""
            cls_f = ' class="worst-cell"' if _is_worst(ir_f, worst_ir) else ""
            cells.append(f"<td{cls_r}>{_esc(_fmt_ir_cell(ir_r))}</td>")
            cells.append(f"<td{cls_f}>{_esc(_fmt_ir_cell(ir_f))}</td>")
        if has_var:
            re_ = _at(probe.stage_sigma_rise_early_s, idx)
            rl = _at(probe.stage_sigma_rise_late_s, idx)
            fe = _at(probe.stage_sigma_fall_early_s, idx)
            fl = _at(probe.stage_sigma_fall_late_s, idx)
            r_txt = (f"{gui_format.format_time(re_)} / {gui_format.format_time(rl)}"
                     if re_ is not None or rl is not None else gui_format.EM_DASH)
            f_txt = (f"{gui_format.format_time(fe)} / {gui_format.format_time(fl)}"
                     if fe is not None or fl is not None else gui_format.EM_DASH)
            cells.append(f"<td>{_esc(r_txt)}</td>")
            cells.append(f"<td>{_esc(f_txt)}</td>")
        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    open_attr = " open" if n_rows <= 16 else ""
    thead = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    return (
        f'<details class="stage-block"{open_attr}>'
        f'<summary>Per-stage breakdown ({n_rows} row{"s" if n_rows != 1 else ""})</summary>'
        '<div class="table-scroll">'
        '<table class="data-table">'
        f'<thead><tr>{thead}</tr></thead>'
        f'<tbody>{"".join(body_rows)}</tbody>'
        '</table></div></details>'
    )


def _netlist_section_html(
    result: SolveResult,
    decks: ProbeDecks | None,
    *,
    rebuild_error: str | None = None,
) -> str:
    if decks is None or not decks.decks:
        if rebuild_error:
            msg = f"SPICE netlist could not be rebuilt: {rebuild_error}"
        elif result.probe is None or result.status != "met":
            msg = (f"No SPICE netlist included (solve status: "
                   f"{_STATUS_LABELS.get(result.status, result.status)}).")
        else:
            msg = "No SPICE netlist included."
        return f'<div class="empty-box">{_esc(msg)}</div>'

    from longhaul.gui.netlist_highlight import (
        TOKEN_ROLES,
        _index_spans_by_line,
        dialect_for_simulator,
        tokenize_spice_netlist,
    )

    edge = "cycle" if "cycle" in decks.decks else next(iter(decks.decks))
    deck_text = decks.decks[edge].text
    line_count = len(deck_text.splitlines())
    byte_count = len(deck_text.encode("utf-8"))
    size_str = (f"{byte_count / 1024:.1f} KiB" if byte_count >= 1024
                else f"{byte_count} B")
    sp_filename = f"{_stem_base(result)}_{edge}.sp"

    role_index = {role: idx for idx, role in enumerate(TOKEN_ROLES)}
    spans = tokenize_spice_netlist(
        deck_text, dialect=dialect_for_simulator(decks.simulator_name))
    by_line = _index_spans_by_line(deck_text, spans)
    line_tokens: list[list[list[int]]] = [
        [[col, length, role_index[role]] for col, length, role in by_line.get(i, ())]
        for i in range(line_count)
    ] if spans else []

    payload: dict[str, Any] = {
        "text": deck_text,
        "filename": sp_filename,
        "edge": edge,
        "simulator": decks.simulator_name,
        "key": decks.key,
    }
    if line_tokens:
        payload["token_roles"] = list(TOKEN_ROLES)
        payload["line_tokens"] = line_tokens

    notes: list[str] = [f'<div class="nl-note">{_esc(STOP_TIME_NOTE)}</div>']
    if result.probe is not None and decks.key != result.probe.key:
        notes.append(
            '<div class="nl-note warn">'
            f'The technology has changed since this solve: this is the deck it would '
            f'simulate now (probe {_esc(decks.key[:12])}, solved {_esc(result.probe.key[:12])}).'
            '</div>'
        )

    return (
        '<div class="nl-widget" id="netlist-widget">'
        '  <div class="nl-toolbar">'
        '    <div class="nl-search-group">'
        '      <div class="nl-search-input-wrap">'
        '        <input type="text" id="nl-search" class="nl-search-input" '
        '               placeholder="Search netlist (/ to focus, :123 to jump to line)…" '
        '               autocomplete="off" spellcheck="false" aria-label="Search SPICE netlist">'
        '        <button type="button" id="nl-clear" class="nl-clear-btn" '
        '                title="Clear search" aria-label="Clear search">&times;</button>'
        '      </div>'
        '      <span id="nl-match-count" class="nl-match-count" aria-live="polite"></span>'
        '      <button type="button" id="nl-prev" class="btn btn-sm" title="Previous match (Shift+Enter)">&#9650;</button>'
        '      <button type="button" id="nl-next" class="btn btn-sm" title="Next match (Enter)">&#9660;</button>'
        '      <button type="button" id="nl-case" class="btn btn-sm" aria-pressed="false" title="Case-sensitive search">Aa</button>'
        '      <button type="button" id="nl-regex" class="btn btn-sm" aria-pressed="false" title="Regular expression search">.*</button>'
        '      <button type="button" id="nl-filter" class="btn btn-sm" aria-pressed="false" title="Show only matching lines">Filter</button>'
        '    </div>'
        '    <div class="nl-controls-group">'
        '      <select id="nl-sections" class="nl-select" aria-label="Jump to netlist section">'
        '        <option value="">Jump to section…</option>'
        '      </select>'
        '      <button type="button" id="nl-wrap" class="btn btn-sm" aria-pressed="false" title="Toggle line wrapping">Wrap</button>'
        '      <button type="button" id="nl-expand" class="btn btn-sm" aria-pressed="false" title="Expand or compact viewer height">Expand</button>'
        '      <button type="button" id="nl-copy" class="btn btn-sm" title="Copy raw SPICE netlist">Copy</button>'
        '      <button type="button" id="nl-download" class="btn btn-sm" title="Download SPICE deck">Download .sp</button>'
        '    </div>'
        '  </div>'
        '  <div class="nl-viewport" id="nl-viewport">'
        '    <div id="netlist-mount">'
        f'      <pre class="nl-fallback">{_esc(deck_text)}</pre>'
        '    </div>'
        '  </div>'
        '  <div class="nl-footer">'
        f'    <span title="{_esc(decks.simulator)}">'
        f'      <strong>{_esc(decks.simulator_name)}</strong> &middot; {_esc(edge)} &middot; '
        f'      probe <code>{_esc(decks.key[:12])}</code>'
        '    </span>'
        f'    <span>{line_count:,} lines &middot; {size_str} &middot; <code>{_esc(sp_filename)}</code></span>'
        '  </div>'
        '</div>'
        f'{"".join(notes)}'
        f'<script type="application/json" id="netlist-payload">{_safe_json_for_script(payload)}</script>'
    )


def build_solve_report_html(
    tech: Tech,
    result: SolveResult,
    *,
    max_tran_ns: float | None = None,
    sigma: float | None = None,
    selected_stage: int | None = None,
    decks: ProbeDecks | None = None,
    theme_mode: str = "dark",
    font=None,
    include_netlist: bool = True,
) -> str:
    """Build a complete, self-contained HTML report for a Solve result."""
    initial_theme = "light" if theme_mode == "light" else "dark"
    route = result.route
    pvt = tech.pvt
    max_tran_s = result.max_tran_s if max_tran_ns is None else max_tran_ns * 1e-9
    effective_max_tran_ns = max_tran_s * 1e9
    effective_sigma = result.sigma_multiplier if sigma is None else sigma
    status_label = _STATUS_LABELS.get(result.status, result.status)

    # 1. Inputs & setup groups
    input_groups = _input_groups(
        tech, result, max_tran_s=max_tran_s, sigma=effective_sigma)

    # 2. Waveform SVGs (both themes for seamless theme toggle + crisp print)
    wave_dark = render_waveform_svg(result, tech, theme_mode="dark")
    wave_light = (render_waveform_svg(result, tech, theme_mode="light")
                  if wave_dark is not None else None)
    if wave_dark is not None and wave_light is not None:
        wave_html = (
            '<div class="svg-frame" id="waveform-figure">'
            f'<div class="svg-dark">{_inline_svg(wave_dark, "wave-d-")}</div>'
            f'<div class="svg-light">{_inline_svg(wave_light, "wave-l-")}</div>'
            '</div>'
        )
        wave_actions = (
            f'<button type="button" class="btn btn-sm" data-download-svg="waveform-figure" '
            f'data-filename="{_esc(_stem_base(result))}_waveform.svg">Download SVG</button>'
        )
    else:
        wave_html = '<div class="empty-box">No end-of-line waveform recorded for this solve.</div>'
        wave_actions = ""

    # 3. Symbolic route schematic SVGs (both themes)
    diagram_data = RouteDiagramData.from_result(tech, result)
    effective_stage = (
        selected_stage if selected_stage is not None
        else (diagram_data.default_stage if diagram_data is not None else None)
    )
    if diagram_data is not None:
        schem_dark, _ = render_schematic_svg(
            diagram_data, selected_stage=effective_stage, theme_mode="dark", font=font)
        schem_light, _ = render_schematic_svg(
            diagram_data, selected_stage=effective_stage, theme_mode="light", font=font)
        caption_bits = [f"<span>{_esc(f)}</span>" for f in diagram_data.facts]
        cg_lines = diagram_data.cg_footnote_lines()
        if cg_lines:
            caption_bits.append(f"<span>{_esc(' '.join(cg_lines))}</span>")
        for note in diagram_data.notes:
            caption_bits.append(f'<span class="figure-note">{_esc(note)}</span>')
        schem_html = (
            '<div class="svg-frame" id="schematic-figure">'
            f'<div class="svg-dark">{_inline_svg(schem_dark, "schem-d-")}</div>'
            f'<div class="svg-light">{_inline_svg(schem_light, "schem-l-")}</div>'
            '</div>'
            f'<div class="figure-caption">{"".join(caption_bits)}</div>'
        )
        schem_meta = f"{diagram_data.title} · {diagram_data.subtitle}"
        if effective_stage is not None:
            schem_meta += f" · zoom stage {effective_stage}"
        schem_actions = (
            f'<button type="button" class="btn btn-sm" data-download-svg="schematic-figure" '
            f'data-filename="{_esc(_stem_base(result))}_schematic.svg">Download SVG</button>'
        )
    else:
        schem_html = '<div class="empty-box">No route schematic available for this solve.</div>'
        schem_meta = ""
        schem_actions = ""

    # 4. SPICE netlist
    rebuild_error: str | None = None
    built_decks = decks
    if (built_decks is None and include_netlist
            and result.status == "met" and result.probe is not None):
        try:
            coarse_tran_s = (dict(result.fast_seed.tran_worst_s)
                             if result.fast_seed is not None
                             and result.fast_seed.tran_worst_s else None)
            built_decks = probe_decks(
                tech, route, result.probe.n_stages,
                end_kind=result.probe.end_kind,
                max_tran_ns=effective_max_tran_ns,
                coarse_tran_s=coarse_tran_s,
            )
        except Exception as exc:  # noqa: BLE001
            rebuild_error = str(exc)

    netlist_html = _netlist_section_html(
        result, built_decks, rebuild_error=rebuild_error)

    # 5. Banners (errors, warnings)
    banners: list[str] = []
    if result.error:
        banners.append(
            '<div class="banner banner-error">'
            f'<strong>Error:</strong> {_esc(result.error)}'
            '</div>'
        )
    if result.warnings:
        items = "".join(f"<li>{_esc(w)}</li>" for w in result.warnings)
        banners.append(
            '<div class="banner banner-warning">'
            f'<strong>Warnings ({len(result.warnings)}):</strong><ul>{items}</ul>'
            '</div>'
        )

    # 6. Assemble document
    stage_summary = (f" · {gui_format.count_noun(result.n_stages, 'stage')}"
                     if result.n_stages is not None else "")
    title_text = (
        f"{route.layer} · {route.vth} {route.family}_{route.drive} · "
        f"{gui_format.format_route_length(route.length_um)}{stage_summary}"
    )
    generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    subtitle_text = (
        f"Corner {pvt.corner} · {pvt.voltage:g} V lib "
        f"({applied_vdd(pvt.voltage, route.vdd_boost_pct):.4g} V applied) · "
        f"{pvt.temperature:g} °C · max-tran {gui_format.format_limit_ns(max_tran_s)} · "
        f"generated {generated_at}"
    )

    css = _read_asset("report.css")
    js = _read_asset("netlist_viewer.js")

    return (
        "<!DOCTYPE html>\n"
        f'<html lang="en" data-theme="{initial_theme}">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>Longhaul Solve Report — {_esc(title_text)}</title>\n"
        f"  <style>\n{css}\n  </style>\n"
        "</head>\n"
        "<body>\n"
        '  <header class="topbar">\n'
        '    <div class="topbar-title">\n'
        "      <h1>\n"
        f"        <span>{_esc(title_text)}</span>\n"
        f'        <span class="status-pill status-{_esc(result.status)}">{_esc(status_label)}</span>\n'
        "      </h1>\n"
        f'      <div class="topbar-subtitle">{_esc(subtitle_text)}</div>\n'
        "    </div>\n"
        '    <nav class="topbar-nav" aria-label="Report sections">\n'
        '      <a href="#schematic">Schematic</a>\n'
        '      <a href="#inputs">Inputs &amp; Setup</a>\n'
        '      <a href="#results">Results</a>\n'
        '      <a href="#waveform">Waveform</a>\n'
        '      <a href="#netlist">SPICE Netlist</a>\n'
        "    </nav>\n"
        '    <div class="topbar-actions">\n'
        '      <button type="button" id="theme-toggle" class="btn">Light theme</button>\n'
        '      <button type="button" id="print-btn" class="btn">Print / PDF</button>\n'
        "    </div>\n"
        "  </header>\n"
        '  <main class="page">\n'
        f'    {"".join(banners)}\n'
        '    <section class="section" id="schematic">\n'
        '      <div class="section-header">\n'
        "        <h2>Route Schematic</h2>\n"
        f'        <span class="section-meta">{_esc(schem_meta)}</span>\n'
        f'        <div class="section-actions">{schem_actions}</div>\n'
        "      </div>\n"
        f"      {schem_html}\n"
        "    </section>\n"
        '    <section class="section" id="inputs">\n'
        '      <div class="section-header">\n'
        "        <h2>Inputs &amp; Simulation Setup</h2>\n"
        f'        <span class="section-meta">{_esc(tech.cfg.path.name)}</span>\n'
        "      </div>\n"
        f'      {_render_kv_grid(input_groups)}\n'
        "    </section>\n"
        '    <section class="section" id="results">\n'
        '      <div class="section-header">\n'
        "        <h2>Results</h2>\n"
        f'        <span class="section-meta">{_esc(status_label)}</span>\n'
        "      </div>\n"
        f'      {_results_section_html(result, selected_stage=effective_stage)}\n'
        '      <p class="section-meta">All measurements are for a single bit.</p>\n'
        "    </section>\n"
        '    <section class="section" id="waveform">\n'
        '      <div class="section-header">\n'
        "        <h2>End-of-Line Waveform</h2>\n"
        f'        <div class="section-actions">{wave_actions}</div>\n'
        "      </div>\n"
        f"      {wave_html}\n"
        "    </section>\n"
        '    <section class="section" id="netlist">\n'
        '      <div class="section-header">\n'
        "        <h2>SPICE Netlist</h2>\n"
        '        <span class="section-meta">Interactive viewer · search, regex, line filter, copy &amp; download</span>\n'
        "      </div>\n"
        f"      {netlist_html}\n"
        "    </section>\n"
        f'    <footer class="report-footer">Longhaul v{_esc(longhaul.__version__)} &middot; self-contained Solve report &middot; {_esc(generated_at)}</footer>\n'
        "  </main>\n"
        f"  <script>\n{js}\n  </script>\n"
        "</body>\n"
        "</html>\n"
    )


def export_solve_report(
    path: Path | str,
    tech: Tech,
    result: SolveResult,
    *,
    max_tran_ns: float | None = None,
    sigma: float | None = None,
    selected_stage: int | None = None,
    decks: ProbeDecks | None = None,
    theme_mode: str = "dark",
    font=None,
    include_netlist: bool = True,
) -> Path:
    """Render and write a self-contained Solve HTML report to `path`."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    document = build_solve_report_html(
        tech, result,
        max_tran_ns=max_tran_ns,
        sigma=sigma,
        selected_stage=selected_stage,
        decks=decks,
        theme_mode=theme_mode,
        font=font,
        include_netlist=include_netlist,
    )
    dest.write_text(document, encoding="utf-8")
    return dest

"""The shipped config's simulation inputs, pinned byte for byte.

These guard against *unintended* changes: a refactor that should leave the
ngspice decks or the run settings alone must leave these files alone. A change
that means to alter them regenerates the files and shows the diff for review:

    UPDATE_GOLDEN=1 uv run pytest tests/test_golden_probe_inputs.py
"""

import json
import os
from dataclasses import replace
from pathlib import Path

from helpers import fake_cap, fake_tech
from helpers import route as make_route

from longhaul.cache import _config_settings
from longhaul.deck import build_deck
from longhaul.model import end_spec, wire_model
from longhaul.spectre import build_spectre_deck
from longhaul.transient import NgspiceTransientBackend
from longhaul.wire_rc import MagicWireRCBackend

GOLDEN = Path(__file__).parent / "golden"
ROOT = Path(__file__).resolve().parent.parent


def _portable(text: str) -> str:
    """The text with this checkout's and the home directory's paths abstracted."""
    return text.replace(str(ROOT), "<ROOT>").replace(str(Path.home()), "<HOME>")


def _check(name: str, text: str) -> None:
    path = GOLDEN / name
    if os.environ.get("UPDATE_GOLDEN"):
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return
    assert path.read_text() == text, (
        f"{name} changed; if that is intended, regenerate with UPDATE_GOLDEN=1")


def _active_route(pdk):
    from longhaul.sides import SideRoutes

    route = make_route(pdk, family="buf", drive=4)
    return replace(route, sides=SideRoutes(
        20.0, mode="opposite", stagger=0.25))


def _active_netlists(pdk, cfg, route, kind):
    end = end_spec(cfg, pdk.catalog, route, kind)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg.lpe_prebuilt[0] / f"{c.name}.spice" for c in cells}
    return end, netlists


def test_the_active_deck_is_pinned(pdk):
    route = _active_route(pdk)
    end, netlists = _active_netlists(pdk, pdk.cfg, route, None)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    deck = build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, 3, "cycle",
                      end=end, netlists=netlists, max_tran_ns=0.5, drive_ohms=1000.0)
    _check("deck_active_buf4_n3.sp", _portable(deck.text))


def test_the_active_spectre_deck_is_pinned(pdk):
    cfg = replace(pdk.cfg, osdi=())
    route = _active_route(pdk)
    end, netlists = _active_netlists(pdk, cfg, route, None)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    deck = build_spectre_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, 3, "cycle",
                              end=end, netlists=netlists, max_tran_ns=0.5, drive_ohms=1000.0)
    _check("spectre_active_buf4_n3.sp", _portable(deck.text))


def test_the_drive_spectre_deck_is_pinned(pdk, tmp_path):
    from longhaul import drive

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, osdi=(), simulator="spectre")
    cell = pdk.catalog.get("std", "buf", 4)
    netlist = pdk.cfg.lpe_prebuilt[0] / f"{cell.name}.spice"
    deck = drive._build_deck(tech, cell, netlist)
    _check("spectre_drive_buf4.sp", _portable(deck.text))


def test_the_shipped_run_settings_are_unchanged(pdk, tmp_path):
    settings = _config_settings(fake_tech(pdk, tmp_path))
    settings.pop("version")  # a release is an explicit, separate decision
    _check("run_settings.json", _portable(json.dumps(settings, indent=2, sort_keys=True))
           + "\n")


def test_the_default_backend_identities_are_unchanged():
    ngspice = NgspiceTransientBackend("NGSPICE-ID")
    magic = MagicWireRCBackend(Path("/rc/magicrc"), "ngspice", "MAGIC-ID", Path("/cache"))
    assert (ngspice.name, ngspice.identity) == ("ngspice", "ngspice:NGSPICE-ID")
    assert (magic.name, magic.identity) == (
        "magic", "magic:MAGIC-ID:magicrc=/rc/magicrc:style=ngspice")

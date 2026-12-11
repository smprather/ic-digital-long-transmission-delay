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

import pytest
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


# (golden file, route changes, end kind, stages, edge, max transition, stop time)
DECKS = [
    ("deck_buf4_end_load_n3_rise.sp", {"family": "buf", "drive": 4}, None, 3, "rise",
     0.5, None),
    ("deck_inv4_restorer_n4_fall.sp", {"family": "inv", "drive": 4}, "restorer", 4,
     "fall", None, None),
    ("deck_buf8_open_n2_fall.sp", {"family": "buf", "drive": 8, "end_load": False}, None,
     2, "fall", 1.0, 5e-9),
]


@pytest.mark.parametrize(("name", "changes", "kind", "n_stages", "edge", "limit", "tstop"),
                         DECKS, ids=[d[0] for d in DECKS])
def test_the_shipped_decks_are_unchanged(pdk, name, changes, kind, n_stages, edge, limit,
                                         tstop):
    route = make_route(pdk, **changes)
    end = end_spec(pdk.cfg, pdk.catalog, route, kind)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: pdk.cfg.lpe_prebuilt[0] / f"{c.name}.spice" for c in cells}
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    deck = build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, n_stages, edge,
                      tstop, end=end, netlists=netlists, max_tran_ns=limit)
    _check(name, _portable(deck.text))


def test_the_spectre_deck_is_pinned(pdk):
    _name, changes, kind, n_stages, edge, limit, tstop = DECKS[0]
    cfg = replace(pdk.cfg, osdi=())
    route = make_route(pdk, **changes)
    end = end_spec(cfg, pdk.catalog, route, kind)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg.lpe_prebuilt[0] / f"{c.name}.spice" for c in cells}
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    deck = build_spectre_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, n_stages, edge,
                              tstop, end=end, netlists=netlists, max_tran_ns=limit)
    _check("spectre_buf4_end_load_n3_rise.sp", _portable(deck.text))


def _active_route(pdk):
    from longhaul.sides import Aggressor, SideRoutes

    route = make_route(pdk, family="buf", drive=4)
    return replace(route, sides=SideRoutes(
        True, 20.0, Aggressor("opposite", 0.0, 0.25), Aggressor("shield")))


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
                      end=end, netlists=netlists, max_tran_ns=0.5)
    _check("deck_active_buf4_n3.sp", _portable(deck.text))


def test_the_active_spectre_deck_is_pinned(pdk):
    cfg = replace(pdk.cfg, osdi=())
    route = _active_route(pdk)
    end, netlists = _active_netlists(pdk, cfg, route, None)
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    deck = build_spectre_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, 3, "cycle",
                              end=end, netlists=netlists, max_tran_ns=0.5)
    _check("spectre_active_buf4_n3.sp", _portable(deck.text))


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

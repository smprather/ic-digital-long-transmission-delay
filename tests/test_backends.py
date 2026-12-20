"""The wire-RC and transient backend contracts, and the paths that use them."""

import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from helpers import (
    FakeWireRCBackend,
    FixedTransientBackend,
    SiteWireRCBackend,
    fake_cap,
    fake_tech,
)
from helpers import route as make_route

from longhaul.cache import probe_key, technology_revision
from longhaul.deck import Deck
from longhaul.errors import (
    Cancelled,
    ConfigError,
    MeasurementMissing,
    RouteError,
    SimulationFailed,
)
from longhaul.magic_cap import CapGeometry, CapPerUm
from longhaul.model import validate_route, wire_from_backend, wire_geometry, wire_model
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.transient import NgspiceTransientBackend, SimulationOutput
from longhaul.wire_rc import AnalyticalWireRCBackend, MagicWireRCBackend


class FakeMagicBackend(MagicWireRCBackend):
    """A Magic backend whose extraction is a fixed table."""

    requires_tools = False

    def __init__(self, cap_fn=lambda geom: CapPerUm(500.0, 40.0, 0.0, 0.0)):
        super().__init__(Path("/nonexistent/magicrc"), "style", "magic-test",
                         Path("/nonexistent/cache"))
        self._fake_cap_fn = cap_fn

    @property
    def identity(self) -> str:
        sample = self._fake_cap_fn(CapGeometry("sample", 0.2, 0.2, None, None, "slow"))
        return f"fake-magic:{sample}"

    def input_files(self):
        return ()  # the fake magicrc path does not exist and is never read

    def _cap_per_um(self, cfg, layer, width_um, spacing_um, below_layer, above_layer,
                    below_density=1.0, above_density=1.0, stack=None, cancel=None,
                    neighbor_width_um=None):
        return self._fake_cap_fn(CapGeometry(
            layer=cfg.magic_layers[layer], width_um=width_um, spacing_um=spacing_um,
            below=None if below_layer in (None, "FOX", "none") else cfg.magic_layers[below_layer],
            above=None if above_layer in (None, "none") else cfg.magic_layers[above_layer],
            variant=cfg.rc_corner,
            below_density=below_density, above_density=above_density,
            neighbor_width_um=neighbor_width_um))


def test_magic_backend_matches_the_temperature_aware_wire_model(pdk):
    backend = FakeMagicBackend()
    r = make_route(pdk)
    expected = wire_model(*pdk.model_args, r, lambda g: CapPerUm(500.0, 40.0, 0.0, 0.0))
    got = backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer=r.layer, width_um=expected.width_um,
        spacing_um=expected.spacing_um, below_layer=r.below_layer,
        above_layer=r.above_layer,
        below_density=r.below_density, above_density=r.above_density,
        rules=pdk.rules, stack=pdk.stack)
    assert got.r_ohm_per_um == pytest.approx(expected.r_ohm_per_um, rel=1e-12, abs=0.0)
    assert got.c_f_per_um == pytest.approx(expected.c_f_per_um, rel=1e-12, abs=0.0)


def test_magic_backend_scales_resistance_with_temperature(pdk):
    backend = FakeMagicBackend()
    r = make_route(pdk)
    hot = backend.rc_per_um(
        cfg=pdk.cfg, pvt=replace(pdk.pvt, temperature=125.0), layer=r.layer,
        width_um=0.2, spacing_um=0.2, below_layer="FOX", above_layer="none",
        rules=pdk.rules, stack=pdk.stack)
    cold = backend.rc_per_um(
        cfg=pdk.cfg, pvt=replace(pdk.pvt, temperature=25.0), layer=r.layer,
        width_um=0.2, spacing_um=0.2, below_layer="FOX", above_layer="none",
        rules=pdk.rules, stack=pdk.stack)
    tc = pdk.cfg.tc1_ppm_per_k[r.layer] * 1e-6
    assert hot.r_ohm_per_um / cold.r_ohm_per_um == pytest.approx(
        (1 + tc * (125.0 - pdk.cfg.tc_reference_c))
        / (1 + tc * (25.0 - pdk.cfg.tc_reference_c)), rel=1e-12)


def test_analytical_backend_returns_per_micron_capacitance(pdk):
    backend = AnalyticalWireRCBackend(eps_ox=3.9, eps_air=1.0, thickness_um=0.5)
    rc = backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer="Metal4", width_um=0.2, spacing_um=0.5,
        below_layer=None, above_layer=None)
    # 3.9 * eps0 * 0.2 / 0.5 F/m = 13.8 aF/um; the fringe term is tens of aF/um.
    expected_ground = 3.9 * 8.854e-12 * 0.2 / 0.5 * 1e-6
    assert rc.c_ground_f_per_um == pytest.approx(expected_ground, rel=1e-12)
    assert 1e-17 < rc.c_couple_f_per_um < 1e-16
    assert 1e-17 < rc.c_f_per_um < 1e-15


def test_analytical_backend_identity_covers_every_output_input():
    base = AnalyticalWireRCBackend()
    variants = (
        AnalyticalWireRCBackend(sheet_ohm_per_sq=1.0),
        AnalyticalWireRCBackend(eps_ox=2.0),
        AnalyticalWireRCBackend(eps_air=2.0),
        AnalyticalWireRCBackend(thickness_um=1.0),
    )
    assert all(v.identity != base.identity for v in variants)


def test_analytical_backend_refuses_planes_it_does_not_model(pdk):
    backend = AnalyticalWireRCBackend()
    with pytest.raises(ValueError, match="below or above"):
        backend.rc_per_um(
            cfg=pdk.cfg, pvt=pdk.pvt, layer="Metal4", width_um=0.2, spacing_um=0.5,
            below_layer="Metal3", above_layer=None)


def test_validate_route_rejects_planes_a_backend_cannot_model(pdk):
    with pytest.raises(RouteError, match="below_layer"):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack, make_route(pdk),
                       wire_rc_backend=AnalyticalWireRCBackend())


class RecordingWireRCBackend(AnalyticalWireRCBackend):
    """The analytical backend, keeping the arguments wire_from_backend passes."""

    def __init__(self):
        super().__init__()
        self.seen = {}

    def rc_per_um(self, **kwargs):
        self.seen = kwargs
        return super().rc_per_um(**kwargs)


def test_wire_from_backend_forwards_geometry_pvt_and_cancel(pdk):
    backend = RecordingWireRCBackend()
    route = replace(make_route(pdk), below_layer="FOX", above_layer="none")
    token = CancelToken()
    model = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                              backend, route, cancel=token)
    width, spacing, cuts = wire_geometry(pdk.stack, route)
    assert backend.seen["width_um"] == pytest.approx(width)
    assert backend.seen["spacing_um"] == pytest.approx(spacing)
    assert backend.seen["pvt"] is pdk.pvt
    assert backend.seen["cancel"] is token
    assert "cap_multiplier" not in backend.seen
    assert backend.seen["below_layer"] is None and backend.seen["above_layer"] is None
    assert "below_density" not in backend.seen and "above_density" not in backend.seen
    assert (model.width_um, model.spacing_um, model.cuts) == (width, spacing, cuts)


def test_backend_sees_no_multiplier_and_the_model_scales(pdk):
    backend = RecordingWireRCBackend()
    route = replace(make_route(pdk), below_layer="FOX", above_layer="none")
    model = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                              backend, route)
    assert "cap_multiplier" not in backend.seen
    width, spacing, _cuts = wire_geometry(pdk.stack, route)
    rc = backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer=route.layer, width_um=width, spacing_um=spacing,
        below_layer=None, above_layer=None,
        rules=pdk.rules, stack=pdk.stack)
    assert model.c_couple_f_per_um == pytest.approx(rc.c_couple_f_per_um)
    assert model.c_ground_f_per_um == pytest.approx(rc.c_ground_f_per_um)
    assert model.c_ground_raw_f_per_um == pytest.approx(rc.c_ground_f_per_um)
    assert model.c_f_per_um == pytest.approx(
        rc.c_ground_f_per_um + rc.c_couple_f_per_um)


def test_wire_model_carries_the_extracted_coupling(pdk):
    route = replace(make_route(pdk), below_scale=1.1)
    model = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    assert model.c_couple_f_per_um == pytest.approx(500e-18)
    assert model.c_ground_raw_f_per_um == pytest.approx(40e-18)
    assert model.c_ground_f_per_um == pytest.approx(44e-18)
    assert model.c_f_per_um == pytest.approx(544e-18)


def test_extraction_uses_the_snapped_space(pdk):
    backend = RecordingWireRCBackend()
    route = replace(make_route(pdk), layer="Metal1", width_factor=1.0, spacing_factor=1.0,
                    below_layer="FOX", above_layer="none")
    wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules, backend, route)
    assert backend.seen["spacing_um"] == pytest.approx(0.26)  # not the 0.18 minimum


def test_analytical_backend_reports_both_neighbors(pdk):
    backend = AnalyticalWireRCBackend()
    rc = backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer="Metal1", width_um=0.2, spacing_um=0.5,
        below_layer=None, above_layer=None)
    pair = 8.854e-12 * 1.0 * math.pi / math.log1p(2 * 0.5 / 0.5) * 1e-6
    assert rc.c_couple_f_per_um == pytest.approx(2 * pair, rel=1e-12)
    assert "neighbors=2" in backend.identity


def _values(deck):
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None
                                 and deck.end.kind == "restorer" else 0)
    values = {"q_rise": 2e-13, "q_fall": 1.8e-13, "i_init": 1e-6}
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.08 - 0.01 * k
            values[f"irg_{k}_{edge}"] = 0.005 * k
    from helpers import orient_cycle_values

    return orient_cycle_values(deck, values)


def test_probe_builds_and_runs_through_the_backend(pdk, tmp_path, monkeypatch):
    from longhaul.probe import simulate

    tech = fake_tech(pdk, tmp_path)
    calls = []
    backend = tech.transient_backend
    real_build = backend.build_deck

    def build_deck(*args, **kwargs):
        calls.append("build")
        return real_build(*args, **kwargs)

    def run_with_retry(make_deck, workdir, cancel, retries=6):
        calls.append("run")
        deck = make_deck(None)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        return deck, SimulationOutput(_values(deck), "ok", 0.1, 1)

    monkeypatch.setattr(backend, "build_deck", build_deck)
    monkeypatch.setattr(backend, "run_with_retry", run_with_retry)
    p = simulate(tech, make_route(pdk), 1)
    assert not p.cached and p.ngspice_runs == 1
    # Both the key's deck and the probe's deck go through the backend.
    assert calls.count("build") == 2 and calls.count("run") == 1


def test_solve_rejects_a_plane_the_backend_cannot_model(pdk, tmp_path):
    from longhaul.solve import solve

    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend = AnalyticalWireRCBackend()
    with pytest.raises(RouteError, match="below_layer"):
        solve(tech, make_route(pdk), 0.5)


def test_backend_identity_changes_probe_key_and_revision(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    r = make_route(pdk)
    base_key, base_rev = probe_key(tech, r, 1), technology_revision(tech)
    tech.transient_backend.identity_value = "other"
    assert probe_key(tech, r, 1) != base_key
    assert technology_revision(tech) != base_rev

    # The wire-RC backend identity is not part of a probe key; the wire model
    # it produces is. The revision still records the backend identity.
    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend.identity_value = "other"
    assert probe_key(tech, r, 1) == base_key
    assert technology_revision(tech) != base_rev


def test_default_ngspice_backend_parses_a_written_log(tmp_path):
    backend = NgspiceTransientBackend("ngspice-test")
    deck = Deck("* x\n", "rise", 1, 1e-9, ("delay", "t_settle"), 1.0)
    (tmp_path / "rise.log").write_text("delay = 1e-9\nt_settle = 4e-10\n")
    out = backend.parse_output(tmp_path, deck)
    assert out.values == {"delay": 1e-9, "t_settle": 4e-10}
    assert out.runs == 1


def test_default_ngspice_backend_reports_a_missing_log(tmp_path):
    backend = NgspiceTransientBackend("ngspice-test")
    deck = Deck("* x\n", "rise", 1, 1e-9, ("delay",), 1.0)
    with pytest.raises(SimulationFailed, match="rise.log"):
        backend.parse_output(tmp_path, deck)


def test_default_ngspice_backend_runs_through_the_ngspice_module(tmp_path, monkeypatch):
    from longhaul import ngspice

    backend = NgspiceTransientBackend("ngspice-test")
    deck = Deck("* x\n", "rise", 1, 1e-9, ("delay",), 1.0)
    seen = []

    def run_deck(d, workdir, cancel):
        seen.append((d, workdir, cancel))
        return RunOutput({"delay": 1e-9}, "stdout", 0.25, runs=2)

    monkeypatch.setattr(ngspice, "run_deck", run_deck)
    token = CancelToken()
    out = backend.run_deck(deck, tmp_path, token)
    assert seen == [(deck, tmp_path, token)]
    assert (out.values, out.log, out.seconds, out.runs) == (
        {"delay": 1e-9}, "stdout", 0.25, 2)


def test_backend_retry_doubles_the_stop_time(tmp_path):
    backend = NgspiceTransientBackend("ngspice-test")
    deck = Deck("* x\n", "rise", 1, 1e-9, ("delay",), 1.0)
    calls = []

    def run_deck(d, workdir, cancel):
        calls.append(d.tstop_s)
        if len(calls) < 3:
            raise MeasurementMissing("short")
        return SimulationOutput({"delay": 1e-9}, "ok", 0.1, 1)

    backend.run_deck = run_deck
    got, out = backend.run_with_retry(
        lambda tstop: replace(deck, tstop_s=tstop or deck.tstop_s), tmp_path, None)
    assert calls == [1e-9, 2e-9, 4e-9]
    assert got.tstop_s == 4e-9 and out.runs == 3


def test_backend_retry_counts_decks_a_backend_ran_internally(tmp_path):
    backend = NgspiceTransientBackend("ngspice-test")
    deck = Deck("* x\n", "rise", 1, 1e-9, ("delay",), 1.0)
    calls = []

    def run_deck(d, workdir, cancel):
        calls.append(d.tstop_s)
        if len(calls) == 1:
            raise MeasurementMissing("short")
        return SimulationOutput({"delay": 1e-9}, "ok", 0.1, runs=2)

    backend.run_deck = run_deck
    got, out = backend.run_with_retry(
        lambda tstop: replace(deck, tstop_s=tstop or deck.tstop_s), tmp_path, None)
    assert got.tstop_s == 2e-9
    # One failed attempt plus the two decks the successful call reports.
    assert out.runs == 3


def test_backend_retry_stops_between_attempts_on_cancel(tmp_path):
    backend = NgspiceTransientBackend("ngspice-test")
    deck = Deck("* x\n", "rise", 1, 1e-9, ("delay",), 1.0)
    token = CancelToken()
    calls = []

    def run_deck(d, workdir, cancel):
        calls.append(d.tstop_s)
        token.cancel()
        raise MeasurementMissing("short")

    backend.run_deck = run_deck
    with pytest.raises(Cancelled):
        backend.run_with_retry(
            lambda tstop: replace(deck, tstop_s=tstop or deck.tstop_s), tmp_path, token)
    assert calls == [1e-9]


def test_load_tech_runs_tool_free_backends_without_the_tools(tmp_path, monkeypatch):
    import shutil

    from conftest import CONFIG
    from helpers import FakeWireRCBackend, FixedTransientBackend

    from longhaul.tech import load_tech

    monkeypatch.setattr(shutil, "which", lambda name: None)
    tech = load_tech(CONFIG, cache_dir=tmp_path, wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())
    assert tech.ngspice_id == "" and tech.magic_id == ""
    assert tech.transient_backend.requires_tools is False


def test_load_tech_still_requires_the_tools_for_default_backends(tmp_path, monkeypatch):
    import shutil

    from conftest import CONFIG

    from longhaul.tech import load_tech

    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ConfigError, match="ngspice"):
        load_tech(CONFIG, cache_dir=tmp_path)


def test_begin_run_refreshes_tool_backend_identities(pdk, tmp_path, monkeypatch):
    from functools import lru_cache

    from longhaul import tech as tech_module
    from longhaul.tech import Tech

    calls = {"ngspice": 0, "magic": 0}

    @lru_cache(maxsize=1)
    def fake_ngspice(cancel=None):
        calls["ngspice"] += 1
        return f"ng-{calls['ngspice']}"

    @lru_cache(maxsize=1)
    def fake_magic(cancel=None):
        calls["magic"] += 1
        return f"magic-{calls['magic']}"

    from longhaul import magic_cap as magic_cap_module

    monkeypatch.setattr(tech_module, "ngspice_identity", fake_ngspice)
    monkeypatch.setattr(magic_cap_module, "magic_identity", fake_magic)

    class ToolWireBackend(FakeMagicBackend):
        requires_tools = True

    class ToolTransientBackend(FixedTransientBackend):
        requires_tools = True

    tech = Tech(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, pdk.stack, pdk.rules, {},
                "ng-0", "magic-0", tmp_path, 1,
                ToolWireBackend(), ToolTransientBackend())
    before = tech.revision
    tech.begin_run()
    assert (tech.ngspice_id, tech.magic_id) == ("ng-1", "magic-1")
    assert tech.wire_rc_backend.magic_id == "magic-1"
    assert tech.transient_backend.ngspice_id == "ng-1"
    assert tech.revision != before


def test_wire_rc_backend_summary_defaults_to_none(pdk):
    assert SiteWireRCBackend().summary(pdk.cfg) is None
    magic = MagicWireRCBackend(Path("/x/y.magicrc"), "ngspice", "id", Path("/cache"))
    summary = magic.summary(pdk.cfg)
    assert summary is not None and "ngspice" in summary and "/x/y.magicrc" in summary


def test_wire_rc_backend_defaults_have_no_files_and_no_refresh():
    backend = SiteWireRCBackend()
    assert backend.input_files() == ()
    assert backend.refresh() is None
    assert backend.refresh(CancelToken()) is None


def test_magic_backend_declares_its_input_files_and_refreshes_its_identity(
        tmp_path, monkeypatch):
    from longhaul import magic_cap

    tech_file = tmp_path / "x.tech"
    magicrc = tmp_path / "x.magicrc"
    tech_file.write_text("* tech\n")
    magicrc.write_text("# rc\n")
    backend = MagicWireRCBackend(magicrc, "ngspice", "old-id", tmp_path / "cache",
                                 magic_tech=tech_file)
    assert backend.input_files() == [(tech_file, "rc.magic_tech"),
                                     (magicrc, "rc.magicrc")]
    unstored = MagicWireRCBackend(magicrc, "ngspice", "old-id", tmp_path / "cache")
    assert unstored.input_files() == [(magicrc, "rc.magicrc")]

    calls = []
    monkeypatch.setattr(magic_cap, "reset_magic_identity",
                        lambda: calls.append("reset"))
    monkeypatch.setattr(magic_cap, "magic_identity",
                        lambda cancel=None: calls.append(("identity", cancel)) or "new-id")
    token = CancelToken()
    backend.refresh(token)
    assert backend.magic_id == "new-id"
    assert calls == ["reset", ("identity", token)]


def test_the_magic_backend_receives_the_cancel_token(pdk):
    backend = FakeMagicBackend()
    seen = []
    real = backend._cap_per_um

    def cap(*args, cancel=None, **kwargs):
        seen.append(cancel)
        return real(*args, cancel=cancel, **kwargs)

    backend._cap_per_um = cap
    token = CancelToken()
    backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer="Metal4", width_um=0.2, spacing_um=0.2,
        below_layer="FOX", above_layer=None,
        rules=pdk.rules, stack=pdk.stack, cancel=token)
    assert seen == [token]


def test_tech_wire_honours_a_cancelled_token_before_the_backend(pdk, tmp_path):
    from longhaul.errors import Cancelled

    tech = fake_tech(pdk, tmp_path)
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        tech.wire(make_route(pdk), cancel=token)


def test_sweep_omits_planes_the_backend_cannot_model(pdk):
    from longhaul.errors import PlanError
    from longhaul.sweep import full_values, plan_sweep
    from longhaul.sweep_spec import parse_sweep

    backend = AnalyticalWireRCBackend()
    assert full_values("below_layer", pdk.cfg, pdk.catalog, pdk.stack, backend) == ("FOX",)
    assert full_values("above_layer", pdk.cfg, pdk.catalog, pdk.stack, backend) == ("none",)

    spec = parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 2000.0}, "max_points": 4}})
    plan = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                      wire_rc_backend=backend)
    assert plan.routes
    assert all(r.route.below_layer == "FOX" and r.route.above_layer == "none"
               for r in plan.routes)

    explicit = parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 2000.0}, "max_points": 4,
        "below": "Metal3"}})
    with pytest.raises(PlanError, match="models no metal layer below"):
        plan_sweep(explicit, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                   wire_rc_backend=backend)


def test_optimizer_refuses_planes_the_backend_cannot_model(pdk, tmp_path):
    from longhaul.errors import PlanError
    from longhaul.optimize_spec import Problem, check_problem

    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend = AnalyticalWireRCBackend()
    base: dict[str, Any] = {"name": "t", "free": {},
                            "weights": {"delay": 1.0, "energy": 0.0, "area": 0.0},
                            "max_tran_ns": 0.5}
    bad = Problem(locked={"below_layer": "Metal3", "above_layer": "none"}, **base)
    with pytest.raises(PlanError, match="below_layer"):
        check_problem(bad, tech)
    ok = Problem(locked={"below_layer": "FOX", "above_layer": "none"}, **base)
    check_problem(ok, tech)


def test_a_non_magic_backend_takes_via_resistance_from_the_lef(pdk):
    w = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None,
                          SiteWireRCBackend(), make_route(pdk))
    cuts = pdk.stack.vias_between("Metal1", make_route(pdk).layer)
    assert w.via_up_ohm == pytest.approx(sum(pdk.stack.cut_ohm(c) for c in cuts) / w.cuts)


def test_the_magic_backend_keeps_its_contact_rules(pdk):
    w = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                          FakeWireRCBackend(), make_route(pdk))
    assert w.via_up_ohm == wire_model(*pdk.model_args, make_route(pdk), cap_fn=fake_cap).via_up_ohm


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_a_backend_that_returns_unusable_rc_is_refused(pdk, bad):
    from longhaul.wire_rc import RCPerUm

    class BadBackend(SiteWireRCBackend):
        def rc_per_um(self, *args, **kwargs):
            return RCPerUm(bad, 1e-16, 1e-16, 0.0)

    with pytest.raises(ConfigError, match=r"wire RC backend .* returned") as excinfo:
        wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None, BadBackend(),
                          make_route(pdk))
    route = make_route(pdk)
    width, spacing, _cuts = wire_geometry(pdk.stack, route)
    message = str(excinfo.value)
    assert f"for {route.layer} w={width:g}um s={spacing:g}um" in message
    assert f"below={route.below_layer} above={route.above_layer}" in message


def test_a_backend_that_returns_zero_capacitance_is_refused(pdk):
    from longhaul.wire_rc import RCPerUm

    class ZeroCBackend(SiteWireRCBackend):
        def rc_per_um(self, *args, **kwargs):
            return RCPerUm(0.05, 0.0, 0.0, 0.0)

    with pytest.raises(ConfigError, match=r"c=0\.0"):
        wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None, ZeroCBackend(),
                          make_route(pdk))


def test_a_backend_can_supply_its_own_via_resistance(pdk):
    class Overlay(SiteWireRCBackend):
        def via_cut_ohm(self, cfg, pvt, cut_layer, stack, rules=None):
            return 7.0
    w = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None, Overlay(),
                          make_route(pdk))
    n = len(pdk.stack.vias_between("Metal1", make_route(pdk).layer))
    assert w.via_up_ohm == pytest.approx(7.0 * n / w.cuts)


def test_magic_backend_passes_the_neighbor_width_to_cap_geometry(pdk, monkeypatch):
    backend = FakeMagicBackend()
    seen = {}

    def cap(cfg, layer, width_um, spacing_um, below_layer, above_layer,
            below_density=1.0, above_density=1.0, stack=None, cancel=None,
            neighbor_width_um=None):
        seen["neighbor_width_um"] = neighbor_width_um
        return CapPerUm(500.0, 40.0, 0.0, 0.0)

    backend._cap_per_um = cap
    backend.rc_per_um(
        cfg=pdk.cfg, pvt=pdk.pvt, layer="Metal4", width_um=0.4,
        spacing_um=0.4, below_layer="FOX", above_layer="none",
        neighbor_width_um=0.2)
    assert seen["neighbor_width_um"] == pytest.approx(0.2)

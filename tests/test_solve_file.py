"""The Solve file: a route, its limit and its neighbor settings as TOML."""

import pytest

from longhaul.errors import PlanError
from longhaul.model import default_route
from longhaul.sides import SideRoutes
from longhaul.solve_file import SolveFile, dump_solve, load_solve
from longhaul.sweep_spec import PARAMS

FULL_VALUES = {
    "length_um": 5000.0, "width_factor": 1.0, "spacing_factor": 1.0,
    "below_density": 0.3, "above_density": 0.3,
    "below_scale": 1.2, "above_scale": 1.1,
    "supply_pin_ohms": 50.0, "vdd_boost_pct": 6.0, "max_tran_ns": 0.5,
    "sigma": 3.0, "vth": "std", "family": "buf", "drive": 4, "layer": "Metal4",
    "below_layer": "Metal3", "above_layer": "TopMetal1", "via_cuts": 1,
    "end_load": True, "decap_cell": "sg13cmos5l_decap_4", "decap_count": 2,
    "decap_pin_ohms": 50.0, "decap_neighbors": True, "shielded": False,
}


def _write(tmp_path, text):
    path = tmp_path / "solve.toml"
    path.write_text(text)
    return path


def test_solve_file_round_trip(tmp_path):
    assert set(FULL_VALUES) == set(PARAMS)  # the example really holds every key
    original = SolveFile(dict(FULL_VALUES),
                         SideRoutes(period_ns=5.0, mode="same",
                                    phase_deg=30.0, stagger=0.1))
    loaded = load_solve(_write(tmp_path, dump_solve(original)))
    assert loaded == original
    assert "left = " not in dump_solve(original)


def test_inactive_sides_keep_their_entered_values(tmp_path):
    entered = SideRoutes(7.0, mode="same", phase_deg=30.0, stagger=0.2)
    loaded = load_solve(_write(tmp_path, dump_solve(SolveFile({}, entered))))
    assert loaded.sides == entered  # as entered, not collapsed to the default


def test_a_file_without_sides_loads_inactive(tmp_path):
    loaded = load_solve(_write(tmp_path, "[solve]\nlength_um = 5000.0\n"))
    assert loaded.sides == SideRoutes()
    assert loaded.values == {"length_um": 5000.0}


def test_bad_values_name_their_key(tmp_path):
    with pytest.raises(PlanError, match=r"solve\.drive"):
        load_solve(_write(tmp_path, '[solve]\ndrive = "x"\n'))
    with pytest.raises(PlanError, match=r"sides\.left\.mode"):
        load_solve(_write(tmp_path,
                          '[solve]\nlength_um = 5000.0\n\n[sides]\n'
                          'left = { mode = "bogus" }\n'))


def test_the_active_key_is_refused_in_a_solve_file(tmp_path):
    with pytest.raises(PlanError, match=r"^sides\.active was removed in 0\.10\.0: "
                                       r"side routes are always simulated; "
                                       r"delete the key$"):
        load_solve(_write(tmp_path,
                          "[solve]\nlength_um = 5000.0\n\n[sides]\nactive = false\n"))


def test_unknown_solve_keys_are_refused(tmp_path):
    with pytest.raises(PlanError, match=r"solve\.bogus"):
        load_solve(_write(tmp_path, "[solve]\nbogus = 1\n"))


def test_route_applies_the_file_over_a_base(pdk):
    base = default_route(pdk.cfg, pdk.catalog, pdk.stack)
    entered = SideRoutes(period_ns=9.0, mode="same", phase_deg=90.0, stagger=0.3)
    solved = SolveFile({"length_um": 3000.0, "family": "inv", "max_tran_ns": 0.4,
                        "sigma": 2.0, "vdd_boost_pct": 6.0}, entered).route(base)

    assert solved.length_um == 3000.0 and solved.family == "inv"
    assert solved.vdd_boost_pct == 6.0
    assert solved.layer == base.layer and solved.drive == base.drive
    assert solved.width_factor == base.width_factor
    assert solved.sides == entered.effective()  # the route applies the effective value


@pytest.mark.parametrize("limit", [0.0, -1.0])
def test_solve_file_rejects_non_positive_transition(tmp_path, limit):
    with pytest.raises(PlanError, match=r"solve\.max_tran_ns"):
        load_solve(_write(tmp_path, f"[solve]\nmax_tran_ns = {limit}\n"))


def test_solve_file_old_sides_identical_loads_once_with_one_warning(tmp_path, caplog):
    import logging

    text = ("[solve]\nlength_um = 4000.0\n\n[sides]\nperiod_ns = 6.0\n"
            "left = { mode = 'same', phase_deg = 30.0, stagger = 0.1 }\n"
            "right = { mode = 'same', phase_deg = 30.0, stagger = 0.1 }\n")
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        loaded = load_solve(_write(tmp_path, text))
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "one symmetric setting" in warnings[0]
    assert loaded.sides == SideRoutes(period_ns=6.0, mode="same",
                                      phase_deg=30.0, stagger=0.1)
    dumped = dump_solve(loaded)
    assert "left = " not in dumped and 'mode = "same"' in dumped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        again = load_solve(_write(tmp_path, dumped))
    assert again.sides == loaded.sides
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_solve_file_old_sides_both_shield_loads_shielded_true(tmp_path, caplog):
    import logging

    text = ("[solve]\nlength_um = 4000.0\n\n[sides]\nperiod_ns = 6.0\n"
            "left = { mode = 'shield' }\nright = { mode = 'shield' }\n")
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        loaded = load_solve(_write(tmp_path, text))
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "shielded = true" in warnings[0]
    assert loaded.values["shielded"] is True
    dumped = dump_solve(loaded)
    assert "shielded = true" in dumped and "mode = \"shield\"" not in dumped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        again = load_solve(_write(tmp_path, dumped))
    assert again.values["shielded"] is True
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_solve_file_old_sides_conflict_and_errors(tmp_path):
    conflict = ("[solve]\nshielded = false\n\n[sides]\n"
                "left = { mode = 'shield' }\nright = { mode = 'shield' }\n")
    with pytest.raises(PlanError, match="conflicts with old \\[sides\\]"):
        load_solve(_write(tmp_path, conflict))
    different = ("[solve]\nlength_um = 1.0\n\n[sides]\n"
                 "left = { mode = 'same' }\nright = { mode = 'opposite' }\n")
    with pytest.raises(PlanError, match="old left and right neighbors differ"):
        load_solve(_write(tmp_path, different))
    one = ("[solve]\nlength_um = 1.0\n\n[sides]\n"
           "left = { mode = 'shield' }\nright = { mode = 'opposite' }\n")
    with pytest.raises(PlanError, match="one-sided shield"):
        load_solve(_write(tmp_path, one))

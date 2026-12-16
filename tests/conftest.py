import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

# Must be set before Qt is imported.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SYSFS_CPU = Path("/sys/devices/system/cpu")


def physical_cores(cpus, sysfs: Path = SYSFS_CPU) -> int:
    """The physical cores behind the logical CPUs `cpus`: SMT siblings share one
    `thread_siblings_list`, and a CPU whose topology cannot be read counts alone."""
    cores = set()
    for cpu in cpus:
        try:
            cores.add((sysfs / f"cpu{cpu}" / "topology" / "thread_siblings_list")
                      .read_text().strip())
        except OSError:
            cores.add(f"cpu{cpu}")
    return max(1, len(cores))


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config):
    """`-n auto` (the default in pyproject): one worker per physical core this
    process may run on. SMT siblings bought nothing on a 12-core, 24-thread host
    (12 workers ran the suite as fast as 16, while 24 failed a timing test), and
    the affinity mask keeps an LSF slot or taskset from being oversubscribed."""
    cpus = os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") \
        else range(os.cpu_count() or 1)
    return physical_cores(cpus)


ROOT = Path(__file__).parents[1]
# The tests run on the self-contained config: every PDK file it reads is
# vendored beside it, so no installed IHP PDK is needed.
DEMO_CONFIG = ROOT / "src/longhaul/demo/demo.toml"
CONFIG = DEMO_CONFIG
# The shipped config for a real PDK install, for the parsing tests only.
REFERENCE_CONFIG = ROOT / "configs/sg13cmos5l_slow.toml"


@pytest.fixture(autouse=True)
def _isolated_cache_home(tmp_path_factory, monkeypatch):
    """Keep every test inside an isolated LONGHAUL_ROOT under pytest's tempdir."""
    from longhaul.run_dir import reset_run_paths

    root = tmp_path_factory.mktemp("longhaul-root")
    monkeypatch.setenv("LONGHAUL_ROOT", str(root))
    monkeypatch.delenv("MPLCONFIGDIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    reset_run_paths()
    try:
        yield
    finally:
        reset_run_paths()


@pytest.fixture(autouse=True)
def _no_config_update(monkeypatch):
    """Turn the config update hooks off so no test rewrites a config file on disk.

    Yields the real hooks so the update's own tests can put them back.
    """
    from types import SimpleNamespace

    from longhaul import config_update

    hooks = SimpleNamespace(cli=config_update.report_missing_cli,
                            gui=config_update.config_notice_gui)
    monkeypatch.setattr(config_update, "report_missing_cli", lambda path: None)
    monkeypatch.setattr(config_update, "config_notice_gui", lambda path: None)
    return hooks


@pytest.fixture(autouse=True)
def _held_windows():
    """Set up before qtbot, so it is finalized after qtbot has closed the windows."""
    from helpers import HELD

    yield
    if HELD:
        HELD.clear()
        # Collect the closed windows here, not at an arbitrary later test: a cyclic
        # QWidget collected while another test is drawing can crash Qt.
        import gc
        gc.collect()


@dataclass(frozen=True)
class Pdk:
    cfg: Any
    pvt: Any
    th: Any
    catalog: Any
    stack: Any
    rules: Any

    @property
    def model_args(self):
        """Leading positional arguments of wire_model()."""
        return self.cfg, self.pvt, self.catalog, self.stack, self.rules


@pytest.fixture(scope="session")
def pdk():
    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries
    from longhaul.magic_rules import read_magic_rules
    from longhaul.techlef import read_tech_lef

    cfg = load_config(DEMO_CONFIG)
    libs, pvt, th = load_libraries(cfg)
    return Pdk(cfg, pvt, th, build_catalog(cfg, libs), read_tech_lef(cfg.lef_files[0]),
               read_magic_rules(cfg.magic_tech, cfg.magic_style))


@pytest.fixture(scope="session")
def tech(tmp_path_factory):
    from longhaul.tech import load_tech

    return load_tech(DEMO_CONFIG, cache_dir=tmp_path_factory.mktemp("cache"))


@pytest.fixture
def result():
    """A met buffer SolveResult built by hand, for tests that need no tools."""
    from longhaul.model import RouteFacts, RouteInputs
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    probe = ProbeResult(
        key="k", n_stages=3, stage_length_um=1000.0,
        delay_rise_s=3.0e-10, delay_fall_s=3.4e-10,
        tran_rise_s=(1.0e-11, 1.2e-11, 1.5e-11), tran_fall_s=(1.1e-11, 1.3e-11, 1.4e-11),
        run_dir=Path("/tmp"), seconds=1.0, ngspice_runs=2, cached=False,
        end_kind="end_load", end_cell="sg13cmos5l_buf_4", end_fanout=1,
        energy_rise_j=2.0e-14, energy_fall_j=1.8e-14,
        i_init_rise_a=1.0e-6, i_init_fall_a=3.0e-6, tran_step_ps=10e-12)
    route = RouteInputs(
        vth="std", family="buf", drive=4, length_um=3000.0, layer="Metal4",
        below_layer="Metal3", above_layer="TopMetal1", width_factor=1.0,
        spacing_factor=1.0, via_cuts=1, supply_pin_ohms=50.0,
        end_load=True)
    facts = RouteFacts(
        vdd=1.08, r_ohm_per_um=0.69, c_f_per_um=5.94e-16,
        c_ground_f_per_um=3.0e-16, c_couple_f_per_um=2.94e-16,
        r_total_ohm=2070.0, c_total_f=1.782e-12, c_sw_f=1.9e-12,
        drive_ohms=1093.0, via_up_ohm=60.0, via_down_end_ohm=60.0,
        end_input_cap_f=5.0e-15, cell_name="sg13cmos5l_buf_4",
        cell_width_um=3.84, cell_height_um=3.5, restorer_cell=None,
        c_couple_raw_f_per_um=2.94e-16,
        c_ground_raw_f_per_um=3.0e-16,
        c_below_raw_f_per_um=1.5e-16,
        c_above_raw_f_per_um=1.0e-16,
        c_sub_raw_f_per_um=0.5e-16,
        via_down_ohm=60.0, n_stages=3, stage_input_cap_f=5.0e-15,
        end_kind="end_load")
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=3, probe=probe,
        best_n=3, best_worst_tran_s=1.5e-11, probe_keys=(), simulated=1, cached=0,
        ngspice_runs=2, seconds=1.0, cell_count=3, cell_area_um2=40.32, error=None,
        facts=facts)

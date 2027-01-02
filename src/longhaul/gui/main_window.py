"""The main window: controls on the left, the schematic and results on the right,
debounced cancellable solves."""

import html
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import (
    QCoreApplication,
    QEvent,
    QEventLoop,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QColor,
    QFont,
    QGuiApplication,
    QKeySequence,
    QPalette,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenuBar,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from longhaul import config_update, outputs
from longhaul.accurate import accurate_solve, is_already_accurate
from longhaul.compute import FARM, LOCAL, window_budget
from longhaul.config import (
    ACCURATE_MESH_PIECES,
    GUI_LENGTH_UNITS,
    GUI_TIME_UNITS,
    Range,
)
from longhaul.errors import ConfigError, PlanError, RouteError, SimulationFailed
from longhaul.execution import farm_max_jobs
from longhaul.gui import format as gui_format
from longhaul.gui.accurate_window import AccurateWindow
from longhaul.gui.config_dialog import ConfigDialog
from longhaul.gui.desktop import open_in_desktop_browser, open_with_desktop_handler
from longhaul.gui.icon import app_icon
from longhaul.gui.jobs import (
    ACCURATE,
    OPTIMIZE,
    SOLVE,
    STOP_MODES,
    SWEEP,
    Job,
    JobCoordinator,
)
from longhaul.gui.labels import error_text as gui_error_text
from longhaul.gui.labels import setting_label, vdd_boost_readout, vdd_boost_tooltip
from longhaul.gui.loading import LoadProgressPanel, QtLoadProgress
from longhaul.gui.log_viewer import LogViewerWindow, bind_log_links
from longhaul.gui.netlist_window import NetlistView, NetlistWindow
from longhaul.gui.optimize_tab import OptimizeTab
from longhaul.gui.route_diagram import (
    RouteDiagramData,
    RouteDiagramWidget,
    SchematicDialog,
    make_schematic_zoom_controls,
)
from longhaul.gui.session import LoadWorker, format_log_link, study_log_dir
from longhaul.gui.side_routes import SideRoutesEditor
from longhaul.gui.solve_report import default_report_filename, export_solve_report
from longhaul.gui.solve_waveform import draw_solve_waveform, fit_legend
from longhaul.gui.sweep_tab import SweepTab
from longhaul.gui.theme import THEMES, current_theme, install_theme
from longhaul.gui.wave_hover import WaveHover
from longhaul.gui.widgets import (
    ABOVE_DENSITY_HELP,
    ABOVE_SCALE_HELP,
    BELOW_DENSITY_HELP,
    BELOW_SCALE_HELP,
    COL_NAME,
    COL_TRACK,
    DENSITY_UNSUPPORTED_HELP,
    FOX_DENSITY_HELP,
    GRID_COLUMNS,
    LAYER_ABOVE_HELP,
    LAYER_BELOW_HELP,
    NONE_ABOVE_DENSITY_HELP,
    ChoiceSlider,
    FloatSlider,
    LengthValidator,
    PlaneRow,
    SectionHeading,
    bottom_bar,
    format_input_length,
    read_input_length,
    read_length,
    set_running_indicator,
)
from longhaul.liberty import find_libraries
from longhaul.logging_setup import log_tail, logger, study_log_context
from longhaul.model import (
    ROUTE_SCALAR_FIELDS,
    RouteInputs,
    default_route,
    paired_above_choices,
    paired_below_choices,
    resolve_config_planes,
    track_geometry,
    tran_bounds_ns,
    validate_route,
)
from longhaul.ngspice import CancelToken
from longhaul.optimize import search
from longhaul.optimize_spec import Problem
from longhaul.probe import probe_decks
from longhaul.sides import SideRoutes
from longhaul.solve import SolveResult, solve
from longhaul.solve_file import SolveFile, dump_solve, load_solve
from longhaul.sweep_plot import apply_style
from longhaul.sweep_spec import SweepSpec
from longhaul.tech import Tech

# The Results panel: groups flow down one column then the next, so a label and
# its number are always side by side inside their own column.
PANEL_COLUMNS = 2
# The Results tab's minimum height: two columns of a full result need about this,
# and a shorter window scrolls the controls rather than the numbers.
PANEL_MIN_HEIGHT = 360
PANEL_ROW_PAD = 0  # px above and below the text: a dense, spreadsheet-like row
# The states one render path draws: nothing submitted, a snapshot waiting for the
# debounce, a worker running, and each outcome of a finished solve.
SOLVE_STATES = ("idle", "pending", "running", "met", "cannot_meet", "failed",
                "cancelled")
_STATUS_WORDS = {"met": "met the limit", "cannot_meet": "cannot meet the limit",
                 "failed": "failed", "cancelled": "was cancelled"}
# How long a close waits for cancelled workers to unwind before it gives up on them.
SHUTDOWN_TIMEOUT_S = 30.0
# Throttle interval for mid-run `gui_state.json` checkpoints so crashes / LSF
# kills lose at most a few seconds of study progress without hammering NFS.
STATE_SAVE_INTERVAL_MS = 10_000
ACCURATE_TIP = ("Re-solve with unreduced cell netlists and at least "
                f"{ACCURATE_MESH_PIECES} mesh pieces per stage, and compare every "
                "metric with the current settings.")
ACCURATE_ALREADY_TIP = ("The configuration is already accurate: unreduced netlists and "
                        f"at least {ACCURATE_MESH_PIECES} mesh pieces per stage.")
# The headline numbers the Solve pane leads with; every other registry entry is Details.
SUMMARY_METRICS = (("Base delay", "delay_base_s"), ("Late variation delay", "delay_late_s"),
                   ("Arrival window", "window_s"),
                   ("Late variation delay / length", "delay_per_um_s"), ("Stages", "n_stages"),
                   ("Energy / cycle", "energy_cycle_j"), ("Total cell area", "area_um2"))
SUMMARY_NAMES = frozenset(name for _label, name in SUMMARY_METRICS)
# Narrower than this the input rows cannot show a slider track wide enough to label
# every choice, so the splitter never squeezes the input pane below it.
INPUTS_MIN_WIDTH = 430


@dataclass(frozen=True)
class SolveRequest:
    """One submitted input snapshot: the route and limit that were sent, and the
    input revision they came from. A result is current only while it is bound to
    the revision the inputs still hold."""

    revision: int
    route: RouteInputs
    max_tran_ns: float
    sigma: float | None = None  # the N-sigma override, None when it is the config's


class _Rows:
    """A grid and the next free row in it."""

    def __init__(self, grid: QGridLayout) -> None:
        self.grid = grid
        self.row = 0

    def take(self) -> int:
        row = self.row
        self.row += 1
        return row


class _SummaryMetrics(QWidget):
    """The numbers a Solve is read for, grouped above the Details table."""

    def __init__(self) -> None:
        super().__init__()
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(10)
        self._grid.setVerticalSpacing(2)
        self._grid.setColumnStretch(1, 1)
        self._names: list[QLabel] = []
        self._values: list[QLabel] = []

    def set_rows(self, rows: list[tuple[str, str]]) -> None:
        for _ in range(self._grid.count()):
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._names, self._values = [], []
        for row, (label, shown) in enumerate(rows):
            name = QLabel(label)
            value = QLabel(shown)
            name.setProperty("role", "muted")
            value.setProperty("role", "heading")
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            font = QFont(value.font())
            font.setBold(True)
            value.setFont(font)
            value.setStyleSheet(f"color: {current_theme().result_value};")
            self._grid.addWidget(name, row, 0)
            self._grid.addWidget(value, row, 1)
            self._names.append(name)
            self._values.append(value)

    def text(self) -> str:
        return "\n".join(f"{name.text()}: {value.text()}"
                         for name, value in zip(self._names, self._values))


def _identity(request: SolveRequest) -> str:
    route = request.route
    return (f"{route.vth} {route.family} drive {route.drive} on {route.layer}, "
            f"{gui_format.format_route_length(route.length_um, exact=True)}, "
            f"limit {gui_format.format_limit_ns(request.max_tran_ns * 1e-9)}")


def _log_links(logs) -> str:
    """The simulator log paths as links, or as plain text when they are relative."""
    parts = []
    for raw in logs:
        path = Path(raw)
        if path.is_absolute():
            parts.append(f'<a href="{path.as_uri()}">log</a>')
        else:
            parts.append(f"log: {html.escape(str(path))}")
    return ", ".join(parts)


def _result_revision(result: SolveResult) -> object:
    """The technology revision `result` was computed under, or None if unrecorded."""
    return (result.settings or {}).get("technology_revision")


def _run_matches(section: object, key: str, revision: object, fallback: bool) -> bool:
    """Whether a saved Sweep (`points`) or Optimize (`rows`) run was computed
    under `revision`, read from its results' own settings. A run whose results
    record none falls back to the snapshot-wide comparison."""
    run = section.get("run") if isinstance(section, dict) else None
    entries = run.get(key) if isinstance(run, dict) else None
    seen = set()
    for entry in entries if isinstance(entries, list) else ():
        result = entry.get("result") if isinstance(entry, dict) else None
        settings = result.get("settings") if isinstance(result, dict) else None
        if isinstance(settings, dict) and "technology_revision" in settings:
            seen.add(settings["technology_revision"])
    return seen == {revision} if seen else fallback


class SolveWorker(QThread):
    """Runs one solve. Every exception is captured in `error`, never raised."""

    progress = pyqtSignal(str)

    def __init__(self, solve_fn, tech, request: SolveRequest, job: Job) -> None:
        super().__init__()
        self.job = job
        self.token = job.token
        self.request = request
        self.result: SolveResult | None = None
        self.error: str | None = None
        self.error_logs: tuple[str, ...] = ()
        # The technology snapshot this run actually used, kept with its result so
        # the waveform and schematic describe the same run, not later metadata.
        self.run_tech: Tech | None = None
        self.log_path: Path = (
            study_log_dir(tech) / f"solve-{job.id}-{uuid.uuid4().hex[:6]}.log"
        )
        self._solve_fn = solve_fn
        self._args = (tech, request.route, request.max_tran_ns, request.sigma)

    def run(self) -> None:
        with study_log_context(self.log_path):
            log_it = logger("gui.solve")
            tech, route, limit, sigma = self._args
            log_it.verbose("solve start route=%s max_tran_ns=%s", route, limit)
            try:
                tech = self.job.technology(tech)
                self.run_tech = tech
                # Only an override is forwarded; the default is already in the config.
                extra = {"sigma": sigma} if sigma is not None else {}
                # progress runs on pool threads; emitting a signal is the only thing it does.
                self.result = self._solve_fn(tech, route, limit, cancel=self.token,
                                             progress=self.progress.emit, **extra)
                log_it.verbose("solve finished status=%s",
                               self.result.status if self.result is not None else None)
            except Exception as e:
                log_it.info("solve failed: %s", e, exc_info=True)
                known = isinstance(e, (ConfigError, RouteError, SimulationFailed))
                self.error = str(e) if known else f"{type(e).__name__}: {e}"
                self.error_logs = tuple(str(p) for p in getattr(e, "log_paths", ()))


def _title(tech) -> str:
    libs = find_libraries(tech.cfg)
    prefix = ""
    if libs:
        stem = libs[0][0].stem
        prefix = re.sub(tech.cfg.pvt_regex, "", stem).rstrip("_-. ") or stem
    pvt = tech.pvt
    return (f"Long-haul delay · {prefix} · "
            f"{pvt.corner} {pvt.voltage:g} V {pvt.temperature:.1f} C")


class MainWindow(QMainWindow):
    def __init__(self, tech: Tech, solve_fn=solve, debounce_ms: int = 300,
                 sweep_solve_fn=None, optimize_search_fn=None,
                 session=None, accurate_fn=accurate_solve,
                 optimize_clock=None) -> None:
        super().__init__()
        self.tech = tech
        gui_format.set_units(time=tech.cfg.time_unit, length=tech.cfg.length_unit)
        # The launch session, when this window was built by one: File >
        # Reload config re-reads through it. None in tests and embeddings.
        self.session = session
        self._reload_worker: LoadWorker | None = None
        self._reload_cancel: CancelToken | None = None
        self._reload_loaded = None
        self._reload_error = None
        self._reload_config_notice: str | None = None
        self._theme_actions: dict[str, QAction] = {}
        self._theme_group: QActionGroup | None = None
        self._time_unit_actions: dict[str, QAction] = {}
        self._time_unit_group: QActionGroup | None = None
        self._length_unit_actions: dict[str, QAction] = {}
        self._length_unit_group: QActionGroup | None = None
        self.netlist_windows: list[NetlistWindow] = []
        self._netlist_dirty = True
        self._reload_panel: LoadProgressPanel | None = None
        self._reload_progress: QtLoadProgress | None = None
        self.cache_from_label: QLabel | None = None
        self.pilot_label: QLabel | None = None
        # The window's one compute budget, installed before any tab exists:
        # Solve, Sweep and Optimize draw their slots from it at once.
        tech.compute = window_budget(tech.workers, farm_max_jobs(tech),
                                     local_max_jobs=tech.cfg.local_max_jobs)
        self._solve_fn = solve_fn
        self._accurate_fn = accurate_fn
        self._accurate_window: AccurateWindow | None = None
        self._debounce_ms = debounce_ms
        # The submitted input snapshot and the result accepted for the revision
        # the inputs still hold. Nothing is shown while a new solve runs.
        self._revision = 0
        self._submitted: SolveRequest | None = None
        self._accepted: SolveResult | None = None
        self._accepted_request: SolveRequest | None = None
        self._accepted_tech: Tech | None = None
        self._state = "idle"
        self._notice: str | None = None  # why no snapshot could be submitted
        self._config_notice: str | None = None  # a config update was written
        self._progress: str | None = None
        self._failure: tuple[str, tuple[str, ...]] | None = None  # message, simulator logs
        self._solve_log_path: Path | None = None
        self._drawn: tuple[int, bool] | None = None  # what the panel and plots show
        self._drawn_diagram: SolveResult | None = None
        self._wave_dirty = False  # a waveform paint was skipped while hidden/un-sized
        self._wave_flush_scheduled = False
        self._tail_cache: tuple[Path, int, int, str] | None = None
        self._config_dialog: ConfigDialog | None = None
        self._log_viewer: LogViewerWindow | None = None
        self._open_schematic_after_save = True
        self._open_report_in_browser = True
        self.current_path: Path | None = None
        self._workers: list[SolveWorker] = []
        self._current: SolveWorker | None = None
        self._solve_job = None  # the job of the solve worker that is running
        self._close_draining = False  # closeEvent is draining workers
        self._building = True
        self._closing = False
        self._cut_error: str | None = None
        self.jobs = JobCoordinator(self)
        self.setWindowTitle(_title(tech))
        self.setWindowIcon(app_icon())
        self._build_menu_bar()
        # The default launch size: room for the inputs and both results columns.
        self.resize(1700, 1300)

        cfg, catalog, stack = tech.cfg, tech.catalog, tech.stack
        start = default_route(cfg, catalog, stack)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(debounce_ms)
        self._timer.timeout.connect(self._start_solve)

        self._state_save_timer = QTimer(self)
        self._state_save_timer.setSingleShot(True)
        self._state_save_timer.setInterval(STATE_SAVE_INTERVAL_MS)
        self._state_save_timer.timeout.connect(self.save_session_state)

        central = QWidget()
        central_column = QVBoxLayout(central)
        central_column.setContentsMargins(8, 8, 8, 8)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)

        grid = QGridLayout()
        controls = QWidget()
        controls.setLayout(grid)
        grid.setColumnStretch(COL_TRACK, 1)
        grid.setVerticalSpacing(4)
        primary = _Rows(grid)

        # The primary inputs lead: Length, Vth, Family, Drive, Routing layer.
        self._section(primary, "Inputs")
        units = gui_format.current_units()
        self.length_edit = QLineEdit(format_input_length(start.length_um))
        self.length_edit.setMaximumWidth(120)
        self.length_edit.setValidator(LengthValidator(self.length_edit))
        self.length_unit_label = QLabel(units.input_length_unit)
        length = QHBoxLayout()
        length.addWidget(self.length_edit)
        length.addWidget(self.length_unit_label)
        self._labelled_row(primary, setting_label("length_um"), length)

        self.vth_combo = QComboBox()
        self.vth_combo.addItems(catalog.vths())
        self.vth_combo.setCurrentText(start.vth)
        self._labelled_row(primary, setting_label("vth"), self.vth_combo)
        self.family_buttons: dict[str, QRadioButton] = {}
        self._family_group = QButtonGroup(self)
        family_row = QHBoxLayout()
        for family in sorted({f for v in catalog.vths() for f in catalog.families(v)}):
            button = QRadioButton(family)
            self.family_buttons[family] = button
            self._family_group.addButton(button)
            family_row.addWidget(button)
        self.family_buttons[start.family].setChecked(True)
        self._labelled_row(primary, setting_label("family"), family_row)

        self.drive_slider = ChoiceSlider(setting_label("drive"), [], grid, primary.take())
        self.layer_slider = ChoiceSlider(setting_label("layer"), stack.names(), grid,
                                         primary.take())
        self.layer_slider.setValue(start.layer)
        # Max transition; real bounds are set from the cell below.
        low, high = self._tran_bounds(start.vth, start.family, start.drive)
        step = cfg.max_tran_step_ns
        default = min(max(round(cfg.default_max_tran_ns / step) * step, low), high)
        self.tran_slider = FloatSlider(setting_label("max_tran_ns"), "ns",
                                       Range(default, low, high, step),
                                       grid, primary.take())
        self.tran_slider.setDisplayUnit(units.input_time_unit, units.input_time_scale)
        # How many sigmas the variation bounds report; 0 disables variation. It is
        # a run setting, never an optimizer knob.
        sigma_high = max(cfg.variation_sigma_max, cfg.variation_sigma)
        self.sigma_slider = FloatSlider(
            "N sigma", "", Range(min(cfg.variation_sigma, sigma_high), 0.0,
                                 sigma_high, 0.5), grid, primary.take(),
            editable_value=False)
        # The config may sit off the slider's half-step grid; keep it exactly so a
        # GUI run does not silently use a rounded N.
        self.sigma_slider.setValue(cfg.variation_sigma, preserve_exact=True)

        # Every input is visible; there is no collapsed "Advanced" drawer.
        self._section(primary, "Geometry")
        self.width_slider = FloatSlider(setting_label("width_factor"), "× min",
                                        cfg.width_factor, grid, primary.take())
        self.cut_buttons: dict[int, QRadioButton] = {}
        self._cut_group = QButtonGroup(self)
        cuts_row = QHBoxLayout()
        for cuts in cfg.via_cut_choices:
            button = QRadioButton(str(cuts))
            self.cut_buttons[cuts] = button
            self._cut_group.addButton(button)
            cuts_row.addWidget(button)
        self.cut_buttons[start.via_cuts].setChecked(True)
        self._labelled_row(primary, setting_label("via_cuts"), cuts_row)

        self._section(primary, "Neighbor Routes")
        self.spacing_slider = FloatSlider(setting_label("spacing_factor"), "× min",
                                          cfg.spacing_factor, grid, primary.take(),
                                          editable_value=False)
        self.side_routes = SideRoutesEditor(self, plan=True)
        grid.addWidget(self.side_routes, primary.take(), 0, 1, GRID_COLUMNS)

        self._section(primary, "Below")
        self.below_plane = PlaneRow(
            "Metal below", sentinel="FOX",
            accessible_name="Layer below the route", tooltip=LAYER_BELOW_HELP)
        self.below_combo = self.below_plane.combo
        self.below_check = self.below_plane.check
        self.below_metal_check = self.below_check
        grid.addWidget(self.below_plane, primary.take(), 0, 1, GRID_COLUMNS)
        self.below_density_slider = FloatSlider(
            "Density", "", cfg.below_density, grid,
            primary.take(), editable_max=False, editable_value=False)
        self.below_density_slider.setToolTip(BELOW_DENSITY_HELP)
        self.below_scale_slider = FloatSlider("Scale", "×",
                                              cfg.below_scale, grid, primary.take())
        self.below_scale_slider.setToolTip(BELOW_SCALE_HELP)

        self._section(primary, "Above")
        self.above_plane = PlaneRow(
            "Metal above", sentinel="none",
            accessible_name="Layer above the route", tooltip=LAYER_ABOVE_HELP)
        self.above_combo = self.above_plane.combo
        self.above_check = self.above_plane.check
        self.above_metal_check = self.above_check
        grid.addWidget(self.above_plane, primary.take(), 0, 1, GRID_COLUMNS)
        self.above_density_slider = FloatSlider(
            "Density", "", cfg.above_density, grid,
            primary.take(), editable_max=False, editable_value=False)
        self.above_density_slider.setToolTip(ABOVE_DENSITY_HELP)
        self.above_scale_slider = FloatSlider("Scale", "×",
                                              cfg.above_scale, grid, primary.take())
        self.above_scale_slider.setToolTip(ABOVE_SCALE_HELP)

        self._section(primary, "Pre-driver & Load")
        self.predriver_combo = QComboBox()
        boundary_names = catalog.boundary_names(start.vth)
        self.predriver_combo.addItems(boundary_names)
        if start.predriver and start.predriver in boundary_names:
            self.predriver_combo.setCurrentText(start.predriver)
        self.predriver_combo.setToolTip(
            "Buffer or inverter driving stage 1 input and active neighbor sources. "
            "Inverters automatically invert the PWL stimulus. "
            "Configured by [cells] boundary_regex.")
        self._labelled_row(primary, setting_label("predriver"), self.predriver_combo)
        self.end_load_label = QLabel("")
        self.end_load_label.setProperty("role", "muted")
        self._labelled_row(primary, "End load", self.end_load_label)
        self._refresh_end_load_label(start.vth)

        self._section(primary, "Supply")
        self.supply_slider = FloatSlider(setting_label("supply_pin_ohms"), "Ω",
                                         cfg.supply_pin_ohms, grid, primary.take(),
                                         editable_value=False)
        self.vdd_boost_slider = FloatSlider(
            setting_label("vdd_boost_pct"), "%", cfg.vdd_boost_pct, grid,
            primary.take(), editable_max=False, editable_value=False)
        self.vdd_boost_slider.setToolTip(vdd_boost_tooltip(tech.pvt.voltage))
        self.vdd_boost_voltage_label = QLabel("")
        self.vdd_boost_voltage_label.setWordWrap(True)
        self.vdd_boost_voltage_label.setToolTip(vdd_boost_tooltip(tech.pvt.voltage))
        self._labelled_row(primary, "", self.vdd_boost_voltage_label)
        self._update_vdd_boost_voltage()
        self._section(primary, "Decoupling Cap")
        decap_names = catalog.decap_names() if hasattr(catalog, "decap_names") else ()
        decap_max = int(getattr(cfg, "decap_count_max", 0))
        self.decap_combo = QComboBox()
        if decap_names:
            self.decap_combo.addItems(decap_names)
            if start.decap_cell and start.decap_cell in decap_names:
                self.decap_combo.setCurrentText(start.decap_cell)
        else:
            self.decap_combo.addItem("(none)")
            self.decap_combo.setEnabled(False)
        self.decap_combo.setToolTip(
            "Decap cell instantiated per stage across the driver's instance-side VDD/VSS rails"
        )
        self._labelled_row(primary, "Cell", self.decap_combo)
        self.decap_count_slider = FloatSlider(
            "Count / stage", "",
            Range(float(start.decap_count), 0.0, float(max(1, decap_max)), 1.0),
            grid, primary.take(), editable_max=False, editable_value=False)
        self.decap_count_slider.setValue(float(start.decap_count), preserve_exact=True)
        decap_pin_rng = getattr(
            cfg, "decap_pin_ohms", Range(0.0, 0.0, 500.0, 50.0))
        self.decap_pin_slider = FloatSlider(
            "Series R", "Ω", decap_pin_rng,
            grid, primary.take(), editable_value=False)
        self.decap_pin_slider.setValue(
            float(start.decap_pin_ohms), preserve_exact=True)
        self.decap_pin_slider.setToolTip(
            "VDD and VSS resistance between the driver and each decap cell instance"
        )
        if not decap_names or decap_max <= 0:
            self.decap_count_slider.setEnabled(False)
            self.decap_pin_slider.setEnabled(False)
        grid.setRowStretch(primary.take(), 1)

        control_scroll = self.settings_scroll = QScrollArea()
        control_scroll.setWidget(controls)
        control_scroll.setWidgetResizable(True)
        control_scroll.setFrameShape(QFrame.Shape.NoFrame)
        control_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        # One primary action, plus the option that submits as the inputs settle.
        self.run_button = QPushButton("Run solve")
        self.run_button.setProperty("primary", True)
        self.run_button.setDefault(True)
        self.run_button.clicked.connect(self._run_now)
        self.accurate_button = QPushButton("Accurate solve")
        self.accurate_button.clicked.connect(self.start_accurate_solve)
        self.auto_update_check = QCheckBox("Auto update")
        self.auto_update_check.setChecked(True)
        self.auto_update_check.setToolTip(
            "Submit the latest valid inputs automatically once they settle.")
        self.auto_update_check.toggled.connect(self._on_auto_update_changed)

        left = QWidget()
        left_column = QVBoxLayout(left)
        left_column.setContentsMargins(0, 0, 0, 0)
        left_column.addWidget(control_scroll, 1)
        actions = QHBoxLayout()
        actions.addWidget(self.run_button)
        actions.addWidget(self.accurate_button)
        actions.addWidget(self.auto_update_check)
        actions.addStretch(1)
        left_column.addLayout(actions)
        # The slider rows need their name, read-out and max columns before the track can
        # label every choice; below this the splitter would starve them.
        left.setMinimumWidth(INPUTS_MIN_WIDTH)
        self.splitter.addWidget(left)

        # Results: the route schematic on top, then the grouped values and the waveform.
        self.result_label = QLabel("")  # the plain-text rendering the copy actions use
        self.result_label.setWordWrap(True)
        self.summary_label = QLabel("")  # which snapshot the shown values belong to
        self.summary_label.setWordWrap(True)
        # With the tables hidden the label takes the column's height: keep its
        # text at the top, where the result line always is.
        self.summary_label.setAlignment(
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.logs_label = QLabel("")  # the simulator logs of the last failure
        bind_log_links(self.logs_label, self)
        self.logs_label.setWordWrap(True)
        self.logs_label.setVisible(False)
        self.study_log_label = QLabel("")
        bind_log_links(self.study_log_label, self)
        self.study_log_label.setWordWrap(True)
        self.study_log_label.setVisible(False)
        self.summary_metrics = _SummaryMetrics()
        self.results_footnote = QLabel("All measurements are for a single bit.")
        self.results_footnote.setProperty("role", "muted")
        self.results_footnote.setWordWrap(True)
        self.results_footnote.setTextFormat(Qt.TextFormat.PlainText)
        self.diagram = RouteDiagramWidget()
        self._schematic_dialog: SchematicDialog | None = None
        self.diagram_heading = QLabel()
        self.diagram_facts = QLabel()
        self.diagram_note = QLabel()
        self.diagram_heading.setProperty("role", "heading")
        self.diagram_facts.setProperty("role", "muted")
        self.diagram_note.setProperty("role", "warning")
        for label in (self.diagram_heading, self.diagram_facts, self.diagram_note):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.hide()
        (
            self.diagram_zoom_out_button,
            self.diagram_zoom_reset_button,
            self.diagram_zoom_in_button,
            expand_btn,
        ) = make_schematic_zoom_controls(
            self.diagram, on_expand=self._open_schematic_dialog)
        assert expand_btn is not None
        self.diagram_expand_button = expand_btn
        self.diagram_header_bar = QWidget()
        header_row = QHBoxLayout(self.diagram_header_bar)
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(4)
        header_row.addWidget(self.diagram_heading, 1)
        header_row.addWidget(self.diagram_zoom_out_button)
        header_row.addWidget(self.diagram_zoom_reset_button)
        header_row.addWidget(self.diagram_zoom_in_button)
        header_row.addWidget(self.diagram_expand_button)
        self.diagram_header_bar.hide()
        self._diagram_escape_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._diagram_escape_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._diagram_escape_shortcut.setEnabled(False)
        self._diagram_escape_shortcut.activated.connect(self.diagram.reset_zoom)
        self.diagram.zoom_changed.connect(
            lambda _z: self._diagram_escape_shortcut.setEnabled(self.diagram.is_zoomed))
        self.wave_figure = Figure(figsize=(6, 2.5))
        # What the waveform last drew, so showing its tab can redraw it once
        # (see _apply_wave_layout: a hidden canvas must not be laid out).
        self._wave_state: tuple[str, object] = ("blank", "no result yet")
        self.wave_canvas = FigureCanvasQTAgg(self.wave_figure)
        self.wave_canvas.installEventFilter(self)
        self.wave_hover = WaveHover(self.wave_figure)
        self.wave_hover.connect(self.wave_canvas)
        # A legend's columns are fixed when it is made; matplotlib redraws after.
        self.wave_canvas.mpl_connect("resize_event",
                                     lambda _event: self._refit_wave_legend())
        self.status_label = QLabel("")
        self.status_label.setOpenExternalLinks(True)
        self.copy_text_button = QPushButton("Copy text")
        self.copy_text_button.clicked.connect(self._copy_text)
        self.copy_json_button = QPushButton("Copy JSON")
        self.copy_json_button.clicked.connect(self._copy_json)
        self.save_now_button = QPushButton("Save")
        self.save_now_button.setEnabled(False)
        self.save_now_button.setToolTip("Load a file or use Save as first")
        self.save_now_button.clicked.connect(self.save_now)
        self.save_button = QPushButton("Save as…")
        self.save_button.clicked.connect(self._save_dialog)
        self.load_button = QPushButton("Load…")
        self.load_button.clicked.connect(self._load_dialog)
        self.export_schematic_button = QPushButton("Export schematic…")
        self.export_schematic_button.setEnabled(False)
        self.export_schematic_button.setToolTip(
            "Export the route schematic as a presentation-ready SVG or PNG.")
        self.export_schematic_button.clicked.connect(self._export_schematic_dialog)
        self.export_report_button = QPushButton("Export HTML report…")
        self.export_report_button.setEnabled(False)
        self.export_report_button.setToolTip(
            "Export a self-contained HTML report with inputs, results, waveform, "
            "schematic, and SPICE netlist.")
        self.export_report_button.clicked.connect(self._export_report_dialog)

        panel = QWidget()
        self.panel = panel
        self.panel_columns = QHBoxLayout(panel)
        self.panel_columns.setContentsMargins(0, 0, 0, 0)
        self.panel_columns.setSpacing(14)
        self.panel_tables: list[QTableWidget] = []
        for _ in range(PANEL_COLUMNS):
            table = self._result_table()
            self.panel_tables.append(table)
            self.panel_columns.addWidget(table, 1, Qt.AlignmentFlag.AlignTop)
        panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.panel_columns.setSizeConstraint(QHBoxLayout.SizeConstraint.SetMinimumSize)
        scroll = self.panel_scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)
        results = QWidget()
        results_column = QVBoxLayout(results)
        results_column.setContentsMargins(8, 8, 8, 8)
        results_column.addWidget(self.summary_label)
        results_column.addWidget(self.logs_label)
        results_column.addWidget(self.study_log_label)
        results_column.addWidget(self.summary_metrics)
        results_column.addWidget(scroll, 1)
        results_column.addWidget(self.results_footnote)

        self.netlist_view = NetlistView(on_pop_out=self._view_netlist)
        self.tabs = QTabWidget()
        self.tabs.addTab(results, "Results")
        self.tabs.addTab(self.wave_canvas, "Waveforms")
        self.tabs.addTab(self.netlist_view, "SPICE Netlist")
        self.tabs.currentChanged.connect(self._on_wave_tab_changed)
        # The results are the point of the tab: keep them a readable height even when
        # the window is short, and let the control block scroll instead of squeezing
        # the results into a few rows.
        self.tabs.setMinimumHeight(PANEL_MIN_HEIGHT)

        # The schematic sits above the tab stack in a vertical splitter so it
        # stays visible in both views and can be dragged taller for presenting.
        right = QWidget()
        right_column = QVBoxLayout(right)
        right_column.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("routeCard")
        schematic = QVBoxLayout(card)
        schematic.setContentsMargins(11, 8, 11, 8)
        schematic.setSpacing(3)
        schematic.addWidget(self.diagram_header_bar)
        schematic.addWidget(self.diagram, 1)
        schematic.addWidget(self.diagram_facts)
        schematic.addWidget(self.diagram_note)
        self.right_splitter = QSplitter(Qt.Orientation.Vertical)
        self.right_splitter.setChildrenCollapsible(False)
        self.right_splitter.addWidget(card)
        self.right_splitter.addWidget(self.tabs)
        self.right_splitter.setStretchFactor(0, 0)
        self.right_splitter.setStretchFactor(1, 1)
        self.right_splitter.setSizes([72, 600])
        right_column.addWidget(self.right_splitter, 1)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([340, 660])
        central_column.addWidget(self.splitter, 1)

        self.bottom_bar = bottom_bar(
            self.save_now_button, self.save_button, self.load_button,
            (self.copy_text_button, self.copy_json_button,
             self.export_schematic_button, self.export_report_button),
            self.status_label)
        central_column.addLayout(self.bottom_bar)
        self.main_tabs = QTabWidget()
        self.main_tabs.setObjectName("modeTabs")
        self.main_tabs.addTab(central, "Solve")
        self.sweep_tab = SweepTab(tech, self, sweep_solve_fn or solve_fn)
        self.main_tabs.addTab(self.sweep_tab, "Sweep")
        self.optimize_tab = OptimizeTab(tech, self, optimize_search_fn or search,
                                        clock=optimize_clock)
        self.main_tabs.addTab(self.optimize_tab, "Optimize")
        self._sweep_opened = False
        self._optimize_opened = False
        self.main_tabs.currentChanged.connect(self._on_main_tab_changed)
        self._refresh_file_menu()
        # Current activity and Cancel sit outside the tab stack, so every mode sees them.
        self.activity_label = QLabel("")
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.setVisible(False)  # only while there is something to cancel
        self.cancel_button.clicked.connect(self.cancel_front_job)
        root = QWidget()
        root_column = QVBoxLayout(root)
        root_column.setContentsMargins(10, 9, 10, 6)
        root_column.addWidget(self.main_tabs, 1)
        activity = QHBoxLayout()
        activity.addWidget(self.activity_label, 1)
        activity.addWidget(self.cancel_button)
        root_column.addLayout(activity)
        self.setCentralWidget(root)
        self.jobs.changed.connect(self._on_jobs_changed)
        self.jobs.progress_changed.connect(self._on_job_progress)

        self._refresh_family_buttons()
        self._refresh_drives(start.drive)
        self._refresh_layer_choices(start.below_layer, start.above_layer)
        self._refresh_density_enabled()
        self._refresh_cuts()

        self.vth_combo.currentTextChanged.connect(self._on_cell_changed)
        self._family_group.buttonToggled.connect(self._on_family_toggled)
        self.drive_slider.changed.connect(self._on_drive_changed)
        self.layer_slider.changed.connect(self._on_layer_changed)
        self.length_edit.textChanged.connect(self._schedule)
        self.tran_slider.valueChanged.connect(self._schedule)
        self.sigma_slider.valueChanged.connect(self._schedule)
        self.below_plane.changed.connect(self._on_below_changed)
        self.above_plane.changed.connect(self._on_neighbor_changed)
        self.below_density_slider.valueChanged.connect(self._schedule)
        self.above_density_slider.valueChanged.connect(self._schedule)
        self.width_slider.valueChanged.connect(self._on_width_changed)
        self.spacing_slider.valueChanged.connect(self._schedule)
        self.below_scale_slider.valueChanged.connect(self._schedule)
        self.above_scale_slider.valueChanged.connect(self._schedule)
        self.supply_slider.valueChanged.connect(self._schedule)
        self.vdd_boost_slider.valueChanged.connect(self._update_vdd_boost_voltage)
        self.vdd_boost_slider.valueChanged.connect(self._schedule)
        self.decap_combo.currentTextChanged.connect(self._schedule)
        self.decap_count_slider.valueChanged.connect(self._schedule)
        self.decap_pin_slider.valueChanged.connect(self._schedule)
        self._cut_group.buttonToggled.connect(self._schedule)
        self.predriver_combo.currentTextChanged.connect(self._schedule)
        self.side_routes.changed.connect(self._on_side_settings_changed)
        self.layer_slider.changed.connect(self._refresh_side_plan)
        self.width_slider.valueChanged.connect(self._refresh_side_plan)
        self.spacing_slider.valueChanged.connect(self._refresh_side_plan)

        self._panel_pairs: list[tuple[str, str, str]] = []
        self._building = False
        self._pilot_timer = QTimer(self)
        self._pilot_timer.setInterval(200)
        self._pilot_timer.timeout.connect(self._update_pilot_label)
        self._pilot_timer.start()
        self._refresh_side_plan()
        self._update_cache_from_label()
        self._update_pilot_label()
        self._schedule()

    def preload(self, solve: SolveFile | None = None,
                sweep: SweepSpec | None = None,
                problem: Problem | None = None, *,
                solve_path: Path | None = None, sweep_path: Path | None = None,
                problem_path: Path | None = None) -> None:
        """Load a Solve file first, then open the Sweep and Optimize tabs on
        these studies as a user would: a tab's first opening copies the Solve
        route, then the study loads over it. Leaves the Solve tab selected.
        A study its tab refuses raises PlanError or RouteError."""
        if solve is not None:
            self.set_solve_file(solve)
        if solve_path is not None:
            self._set_current_path(solve_path)
        if sweep is not None:
            self.main_tabs.setCurrentWidget(self.sweep_tab)
            self.sweep_tab.set_spec(sweep)
        if sweep_path is not None:
            self.sweep_tab._set_current_path(sweep_path)
        if problem is not None:
            self.main_tabs.setCurrentWidget(self.optimize_tab)
            self.optimize_tab.set_problem(problem)
        if problem_path is not None:
            self.optimize_tab._set_current_path(problem_path)
        self.main_tabs.setCurrentIndex(0)

    def _update_cache_from_label(self) -> None:
        report = getattr(self.session, "cache_from_report", None)
        if report is None:
            if self.cache_from_label is not None:
                self.cache_from_label.setVisible(False)
            return
        label = self.cache_from_label
        if label is None:
            label = QLabel(self)
            label.setTextFormat(Qt.TextFormat.PlainText)
            status_bar = self.statusBar()
            assert status_bar is not None
            status_bar.addPermanentWidget(label)
            self.cache_from_label = label
        label.setText(f"cache-from: {len(report.attached)} runs")
        label.setToolTip(f"{report.summary()}\n{report.details()}")
        label.setProperty(
            "role", "warning" if report.warning() is not None else "")
        style = label.style()
        if style is not None:
            style.unpolish(label)
            style.polish(label)

    def _pilot_pool(self):
        pool = getattr(self.session, "pilot_pool", None)
        if pool is not None:
            return pool
        return getattr(self.tech, "pilot_pool", None)

    def _update_pilot_label(self) -> None:
        pool = self._pilot_pool()
        if pool is None or getattr(pool, "closed", False):
            if self.pilot_label is not None:
                self.pilot_label.setVisible(False)
            return
        label = self.pilot_label
        if label is None:
            label = QLabel(self)
            label.setTextFormat(Qt.TextFormat.PlainText)
            status_bar = self.statusBar()
            assert status_bar is not None
            status_bar.addPermanentWidget(label)
            self.pilot_label = label
        text = pool.status_text()
        if label.text() != text:
            label.setText(text)
        stats = pool.stats()
        label.setToolTip(
            f"{stats.running} of {stats.total} pilot slots running, "
            f"{stats.pending} pending pilot(s), {stats.active_pilots} active, "
            f"{stats.pending_requests} queued request(s)"
            + (f", {stats.via_files} via files" if stats.via_files else ""))
        label.setVisible(True)
        if not self._pilot_timer.isActive():
            self._pilot_timer.start()

    def capture_state(self) -> dict:
        """Snapshot the window, Solve, Sweep, and Optimize tabs for `--resume`."""
        from longhaul.gui.state import solve_result_to_json
        from longhaul.solve_file import dump_solve

        solve_toml: str | None = None
        try:
            solve_toml = dump_solve(self.solve_file())
        except RouteError:
            solve_toml = None

        rect = self.geometry()
        accepted_data = None
        if self._accepted is not None:
            try:
                accepted_data = solve_result_to_json(self._accepted)
            except (TypeError, ValueError):
                accepted_data = None

        config_path = (str(self.session.config_path.resolve())
                       if self.session is not None
                       else str(self.tech.cfg.path.resolve()))
        return {
            "config_path": config_path,
            "technology_revision": getattr(self.tech, "revision", None),
            "cache_from": (list(getattr(self.session, "cache_from", ()))
                           if self.session is not None else []),
            "window": {
                "geometry": [rect.x(), rect.y(), rect.width(), rect.height()],
                "maximized": bool(self.isMaximized()),
                "current_tab": self.main_tabs.currentIndex(),
                "sweep_opened": bool(self._sweep_opened),
                "optimize_opened": bool(self._optimize_opened),
            },
            "solve": {
                "current_path": (str(self.current_path)
                                 if self.current_path is not None else None),
                "solve_toml": solve_toml,
                "results_tab": self.tabs.currentIndex(),
                "accepted_result": accepted_data,
            },
            "sweep": self.sweep_tab.capture_state(),
            "optimize": self.optimize_tab.capture_state(),
        }

    def save_session_state(self) -> Path | None:
        """Persist `gui_state.json` into the active session's run directory."""
        if (self.session is None
                or getattr(self.session, "window", None) is not self
                or self.session.run.run_dir is None):
            return None
        self._state_save_timer.stop()
        from longhaul.gui.state import save_gui_state

        try:
            return save_gui_state(self.session.run.run_dir, self.capture_state())
        except Exception as exc:  # noqa: BLE001 - never block shutdown on state write
            logger("gui").warning("failed to save gui_state.json: %s", exc)
            return None

    def schedule_session_state_save(self, delay_ms: int | None = None) -> None:
        """Arm a throttled `gui_state.json` checkpoint if one is not already pending."""
        if (self._closing
                or self.session is None
                or getattr(self.session, "window", None) is not self
                or self.session.run.run_dir is None):
            return
        if self._state_save_timer.isActive():
            return
        interval = STATE_SAVE_INTERVAL_MS if delay_ms is None else max(0, int(delay_ms))
        self._state_save_timer.start(interval)

    def restore_state(self, snapshot: dict) -> None:
        """Restore window, Solve, Sweep, and Optimize state from a saved snapshot."""
        import tomllib

        from longhaul.gui.state import solve_result_from_json
        from longhaul.solve_file import parse_solve

        win_raw = snapshot.get("window") if isinstance(snapshot, dict) else None
        if win_raw is not None and not isinstance(win_raw, dict):
            logger("gui").warning("ignoring malformed window section in gui_state.json")
            win_data: dict = {}
        else:
            win_data = win_raw or {}
        if not isinstance(snapshot, dict):
            logger("gui").warning("ignoring non-object gui_state.json snapshot")
            return
        sweep_data = snapshot.get("sweep")
        opt_data = snapshot.get("optimize")
        revision = getattr(self.tech, "revision", None)
        same_tech = snapshot.get("technology_revision") == revision
        # A Sweep or Optimize run keeps the revision it was computed under,
        # which an in-session reducer or pi change may have moved on from.
        sweep_same = _run_matches(sweep_data, "points", revision, same_tech)
        opt_same = _run_matches(opt_data, "rows", revision, same_tech)
        has_sweep = bool(win_data.get("sweep_opened")) or bool(
            sweep_same and isinstance(sweep_data, dict) and sweep_data.get("run"))
        has_opt = bool(win_data.get("optimize_opened")) or bool(
            opt_same and isinstance(opt_data, dict) and opt_data.get("run"))
        # Mark opened tabs before restoring so switching tabs does not overwrite
        # restored Sweep/Optimize controls with copy_from_main().
        self._sweep_opened = has_sweep
        self._optimize_opened = has_opt

        solve_raw = snapshot.get("solve")
        if solve_raw is not None and not isinstance(solve_raw, dict):
            logger("gui").warning("ignoring malformed solve section in gui_state.json")
            solve_data: dict = {}
        else:
            solve_data = solve_raw or {}
        solve_toml = solve_data.get("solve_toml")
        if isinstance(solve_toml, str) and solve_toml:
            try:
                self.set_solve_file(parse_solve(tomllib.loads(solve_toml)))
            except (tomllib.TOMLDecodeError, ConfigError, RouteError, PlanError,
                    ValueError, TypeError) as exc:
                logger("gui").warning("ignoring unrestorable solve controls: %s", exc)
        raw_path = solve_data.get("current_path")
        if isinstance(raw_path, str) and raw_path:
            self._set_current_path(Path(raw_path))
        results_tab = solve_data.get("results_tab")
        if (isinstance(results_tab, int) and not isinstance(results_tab, bool)
                and 0 <= results_tab < self.tabs.count()):
            self.tabs.setCurrentIndex(results_tab)

        # If the saved SolveResult belongs to this exact technology revision,
        # display it immediately without triggering a redundant startup solve.
        accepted_raw = solve_data.get("accepted_result")
        if isinstance(accepted_raw, dict) and same_tech:
            try:
                restored = solve_result_from_json(accepted_raw)
                current_route = self.route()
                current_limit = self.max_tran_ns()
            except (RouteError, ValueError, KeyError, TypeError) as exc:
                logger("gui").warning("ignoring unrestorable solve result: %s", exc)
                restored = None
            else:
                if (restored.route == current_route
                        and math.isclose(restored.max_tran_s, current_limit * 1e-9, rel_tol=1e-9)):
                    self._timer.stop()
                    self._accepted = restored
                    self._accepted_request = SolveRequest(
                        revision=self._revision,
                        route=current_route,
                        max_tran_ns=current_limit,
                        sigma=self.sigma_override(),
                    )
                    self._accepted_tech = self.tech
                    self._notice = None
                    self._state = (restored.status
                                   if restored.status in SOLVE_STATES else "failed")
                    if restored.status == "failed":
                        self._failure = (f"error: {restored.error}",
                                         tuple(restored.error_logs))
                    else:
                        self._failure = None
                    self._render()

        if isinstance(sweep_data, dict) and (has_sweep or sweep_data.get("setup_spec_toml")):
            self.sweep_tab.restore_state(sweep_data, restore_run=sweep_same)

        if isinstance(opt_data, dict) and (has_opt or opt_data.get("setup_problem_toml")):
            self.optimize_tab.restore_state(opt_data, restore_run=opt_same)

        current_tab = win_data.get("current_tab")
        if (isinstance(current_tab, int) and not isinstance(current_tab, bool)
                and 0 <= current_tab < self.main_tabs.count()):
            self.main_tabs.setCurrentIndex(current_tab)

    def _on_main_tab_changed(self, index: int) -> None:
        if index == 1 and not self._sweep_opened:
            self._sweep_opened = True
            self.sweep_tab.copy_from_main()
        elif index == 1:
            self.sweep_tab.flush_pending_redraw()
        if index == 2 and not self._optimize_opened:
            self._optimize_opened = True
            self.optimize_tab.copy_from_main()
        elif index == 2:
            self.optimize_tab.flush_pending_refresh()
        if index == 0 and self._wave_dirty \
                and self.tabs.currentWidget() is self.wave_canvas:
            # A solve finished while another main tab was in front: repaint
            # the waveform now that its tab is shown again (deferred a tick
            # so the layout has sized the canvas first).
            self._schedule_wave_flush()
        self._refresh_file_menu()
        if not self._building:
            self._render()  # the footer Cancel follows the front tab

    # -- layout helpers -----------------------------------------------------------

    def _section(self, rows: _Rows, title: str) -> None:
        header = SectionHeading(title)
        row = rows.take()
        rows.grid.addWidget(header, row, 0, 1, GRID_COLUMNS)
        if row:
            rows.grid.setRowMinimumHeight(row, header.sizeHint().height() + 8)

    def _labelled_row(self, rows: _Rows, label: str,
                      content: QHBoxLayout | QWidget) -> None:
        """A name in the first column, left-packed controls across the rest."""
        row = rows.take()
        if label:
            rows.grid.addWidget(QLabel(label), row, COL_NAME)
        if isinstance(content, QWidget):
            box = QHBoxLayout()
            box.addWidget(content)
            content = box
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(6)
        content.addStretch(1)
        rows.grid.addLayout(content, row, COL_TRACK, 1, GRID_COLUMNS - COL_TRACK)

    # -- public state -------------------------------------------------------------

    def _update_vdd_boost_voltage(self, value: float | None = None) -> None:
        """Show the supply the VDD boost applies alongside the Liberty V."""
        if value is None:
            value = self.vdd_boost_slider.value()
        self.vdd_boost_voltage_label.setText(
            vdd_boost_readout(self.tech.pvt.voltage, value))
        self.vdd_boost_voltage_label.setStyleSheet(
            "font-weight: bold;" if value > 0 else "")

    def route(self) -> RouteInputs:
        try:
            length = read_input_length(self.length_edit.text())
        except ValueError as exc:
            raise RouteError(f"{setting_label('length_um')}: {exc}") from None
        cuts = next(c for c, b in self.cut_buttons.items() if b.isChecked())
        family = next(f for f, b in self.family_buttons.items() if b.isChecked())
        return RouteInputs(
            vth=self.vth_combo.currentText(), family=family,
            drive=int(self.drive_slider.value()), length_um=length,
            layer=self.layer_slider.value(), below_layer=self.below_plane.value(),
            above_layer=self.above_plane.value(),
            width_factor=self.width_slider.value(), spacing_factor=self.spacing_slider.value(),
            via_cuts=cuts,
            supply_pin_ohms=self.supply_slider.value(),
            vdd_boost_pct=self.vdd_boost_slider.value(),
            decap_cell=(self.decap_combo.currentText()
                        if self.decap_combo.isEnabled() else ""),
            decap_count=(round(self.decap_count_slider.value())
                         if self.decap_count_slider.isEnabled() else 0),
            decap_pin_ohms=(self.decap_pin_slider.value()
                            if self.decap_pin_slider.isEnabled() else 0.0),
            end_load=True,
            predriver=self.predriver_combo.currentText(),
            below_density=self.below_density_slider.value(),
            above_density=self.above_density_slider.value(),
            below_scale=self.below_scale_slider.value(),
            above_scale=self.above_scale_slider.value(),
            shielded=self.side_routes.shielded(),
            sides=self.side_settings())

    def max_tran_ns(self) -> float:
        return self.tran_slider.value()

    def sigma(self) -> float:
        """The N-sigma control's value."""
        return self.sigma_slider.value()

    def sigma_override(self) -> float | None:
        """The N-sigma value when it differs from the config's, else None.

        At the config's own value there is nothing to forward: every run
        already reads it from the config.
        """
        value = self.sigma()
        return None if value == self.tech.cfg.variation_sigma else value

    def side_settings(self) -> SideRoutes:
        """The entered neighbor settings (side routes are always simulated)."""
        return self.side_routes.settings()

    def _build_menu_bar(self) -> None:
        menu_bar = QMenuBar(self)
        self.setMenuBar(menu_bar)
        file_menu = menu_bar.addMenu("File")
        assert file_menu is not None
        self._load_action = QAction("Load…", self)
        self._load_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Open))
        self._load_action.triggered.connect(
            lambda *_a: self._current_file_tab()._load_dialog())
        file_menu.addAction(self._load_action)
        self._save_action = QAction("Save", self)
        self._save_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Save))
        self._save_action.triggered.connect(
            lambda *_a: self._current_file_tab().save_now())
        self._save_action.setEnabled(False)
        file_menu.addAction(self._save_action)
        self._save_as_action = QAction("Save as…", self)
        self._save_as_action.setShortcut(QKeySequence(QKeySequence.StandardKey.SaveAs))
        self._save_as_action.triggered.connect(
            lambda *_a: self._current_file_tab()._save_dialog())
        file_menu.addAction(self._save_as_action)
        self._reload_action = QAction("Reload config", self)
        self._reload_action.setShortcut(QKeySequence("Ctrl+R"))
        self._reload_action.triggered.connect(self._on_reload)
        self._reload_action.setEnabled(self.session is not None)
        file_menu.addAction(self._reload_action)
        file_menu.addAction("Quit", self.close)
        view_menu = menu_bar.addMenu("View")
        assert view_menu is not None
        theme_menu = view_menu.addMenu("Theme")
        assert theme_menu is not None
        group = QActionGroup(self)
        group.setExclusive(True)
        active_theme = current_theme().name
        for name, theme in THEMES.items():
            action = QAction(theme.label, self)
            action.setCheckable(True)
            action.setChecked(name == active_theme)
            action.triggered.connect(
                lambda *_a, chosen=name: self._on_theme_action(chosen))
            group.addAction(action)
            theme_menu.addAction(action)
            self._theme_actions[name] = action
        self._theme_group = group
        units_menu = view_menu.addMenu("Units")
        assert units_menu is not None
        active_units = gui_format.current_units()
        time_menu = units_menu.addMenu("Time")
        assert time_menu is not None
        time_group = QActionGroup(self)
        time_group.setExclusive(True)
        for value, label in (("auto", "Auto (ps / ns)"), ("ps", "ps"), ("ns", "ns")):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(value == active_units.time)
            action.triggered.connect(
                lambda *_a, chosen=value: self._on_unit_action("time", chosen))
            time_group.addAction(action)
            time_menu.addAction(action)
            self._time_unit_actions[value] = action
        self._time_unit_group = time_group
        length_menu = units_menu.addMenu("Length")
        assert length_menu is not None
        length_group = QActionGroup(self)
        length_group.setExclusive(True)
        for value, label in (("auto", "Auto (µm / mm)"), ("um", "µm"), ("mm", "mm")):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(value == active_units.length)
            action.triggered.connect(
                lambda *_a, chosen=value: self._on_unit_action("length", chosen))
            length_group.addAction(action)
            length_menu.addAction(action)
            self._length_unit_actions[value] = action
        self._length_unit_group = length_group
        tools_menu = menu_bar.addMenu("Tools")
        assert tools_menu is not None
        tools_menu.addAction("Configure config.toml…", self.open_config_dialog)
        tools_menu.addAction("Log viewer…", self.open_log_viewer)
        help_menu = menu_bar.addMenu("Help")
        assert help_menu is not None
        help_menu.addAction("About longhaul", self._about)

    def _sync_theme_actions(self) -> None:
        active = current_theme().name
        for name, action in self._theme_actions.items():
            action.setChecked(name == active)

    def _sync_unit_actions(self) -> None:
        units = gui_format.current_units()
        for value, action in self._time_unit_actions.items():
            action.setChecked(value == units.time)
        for value, action in self._length_unit_actions.items():
            action.setChecked(value == units.length)

    def _on_unit_action(self, kind: str, value: str) -> None:
        """View > Units: save `[gui]` units and refresh all open views live."""
        if kind == "time" and value not in GUI_TIME_UNITS:
            return
        if kind == "length" and value not in GUI_LENGTH_UNITS:
            return
        if self._reload_worker is not None or self._closing:
            self._sync_unit_actions()
            return
        old_units = gui_format.current_units()
        if (kind == "time" and old_units.time == value) or (
                kind == "length" and old_units.length == value):
            self._sync_unit_actions()
            return
        if self.session is not None:
            try:
                if kind == "time":
                    config_update.update_gui_units(self.session.config_path, time_unit=value)
                else:
                    config_update.update_gui_units(self.session.config_path, length_unit=value)
            except (ConfigError, OSError, ValueError) as error:
                message = (f"Saving the display units to {self.session.config_path} failed:\n"
                           f"{error}")
                if isinstance(error, ConfigError):
                    hint = config_update.config_hint(self.session.config_path)
                    message = "\n".join(filter(None, (message, hint)))
                QMessageBox.warning(self, "Units", message)
                self._sync_unit_actions()
                return
        if kind == "time":
            gui_format.set_units(time=value)
            self.tech.cfg = replace(self.tech.cfg, time_unit=value)
        else:
            gui_format.set_units(length=value)
            self.tech.cfg = replace(self.tech.cfg, length_unit=value)
        self._apply_units(old_units)
        self._sync_unit_actions()

    def _apply_units(self, old_units: gui_format.DisplayUnits) -> None:
        """Refresh inputs, results, schematic, waveform, and tabs for active units."""
        new_units = gui_format.current_units()
        # Convert the Solve length editor in place without scheduling a re-solve.
        if old_units.input_length_unit != new_units.input_length_unit:
            raw_text = self.length_edit.text().strip()
            converted: str | None = None
            if raw_text:
                try:
                    raw_val = read_length(raw_text)
                    length_um = (
                        raw_val * 1000.0 if old_units.input_length_unit == "mm"
                        else raw_val
                    )
                    converted = format_input_length(length_um)
                except ValueError:
                    converted = None
            self.length_edit.blockSignals(True)
            try:
                if converted is not None:
                    self.length_edit.setText(converted)
            finally:
                self.length_edit.blockSignals(False)
        self.length_unit_label.setText(new_units.input_length_unit)
        self.tran_slider.setDisplayUnit(
            new_units.input_time_unit, new_units.input_time_scale)
        self.side_routes.refresh_units()
        for win in self.netlist_windows:
            win.refresh_units()
        if hasattr(self, "sweep_tab") and hasattr(self.sweep_tab, "refresh_units"):
            self.sweep_tab.refresh_units(old_units)
        if hasattr(self, "optimize_tab") and hasattr(self.optimize_tab, "refresh_units"):
            self.optimize_tab.refresh_units(old_units)
        # Force Solve Results, Waveform, and Schematic to re-render in the new units.
        self._drawn = None
        self._drawn_diagram = None
        self._render()

    def _on_theme_action(self, name: str) -> None:
        """View > Theme: save `[gui] theme` and apply it via the reload path."""
        if name not in THEMES:
            return
        if self._reload_worker is not None or self._closing:
            self._sync_theme_actions()
            return
        if current_theme().name == name:
            self._sync_theme_actions()
            return
        if self.session is None:
            app = QApplication.instance()
            if isinstance(app, QApplication):
                install_theme(app, name)
            self.netlist_view.refresh_theme()
            for win in self.netlist_windows:
                win.view.refresh_theme()
            self.sweep_tab.refresh_theme()
            self._sync_theme_actions()
            return
        if not self._confirm_busy_for_reload():
            self._sync_theme_actions()
            return
        try:
            config_update.update_gui_theme(self.session.config_path, name)
        except (ConfigError, OSError, ValueError) as error:
            message = (f"Saving the theme to {self.session.config_path} failed:\n"
                       f"{error}")
            if isinstance(error, ConfigError):
                hint = config_update.config_hint(self.session.config_path)
                message = "\n".join(filter(None, (message, hint)))
            QMessageBox.warning(self, "Theme", message)
            self._sync_theme_actions()
            return
        self.session.theme_override = None
        self.session._theme_pending = name
        self._start_reload()

    def _about(self) -> None:
        QMessageBox.about(
            self, "About longhaul",
            "longhaul - long-route delay, transition and energy estimation "
            "with repeaters, side routes, sweeps and optimization.")

    def open_accurate_window(self) -> AccurateWindow:
        """Show the one modeless Accurate solve window, creating it on first use."""
        if self._accurate_window is None:
            self._accurate_window = AccurateWindow(
                self, tech_supplier=lambda: self.tech, jobs=self.jobs,
                accurate_fn=self._accurate_fn)
        self._accurate_window.show()
        self._accurate_window.raise_()
        return self._accurate_window

    def start_accurate_solve(self) -> None:
        """The Accurate solve button: compare the inputs on screen as they are now."""
        if self._closing or is_already_accurate(self.tech.cfg):
            return
        window = self.open_accurate_window()
        try:
            route, limit, sigma = self.route(), self.max_tran_ns(), self.sigma_override()
        except RouteError as e:
            window.status_label.setText(gui_error_text(str(e)))
            return
        window.start(route, limit, sigma)

    def open_config_dialog(self) -> ConfigDialog:
        """Show the one modeless config.toml settings dialog, creating it on first use."""
        if self._config_dialog is None:
            self._config_dialog = ConfigDialog(
                self, cfg=self.tech.cfg,
                on_apply=self.apply_config_settings,
                on_validate=self.validate_config_settings,
                column_labels=self.optimize_tab.column_labels,
                sweep_column_labels=self.sweep_tab.column_labels,
                sweep_default_hidden=self.sweep_tab.default_hidden_columns,
            )
        self._config_dialog.refresh_from(self.tech.cfg)
        self._config_dialog.show()
        self._config_dialog.raise_()
        return self._config_dialog

    def open_log_viewer(self, path: Path | None = None) -> LogViewerWindow:
        """Show the modeless tabbed log viewer, opening `path` (or the active log)."""
        if self._log_viewer is None:
            self._log_viewer = LogViewerWindow(self)
        target = Path(path) if path is not None else None
        if target is None:
            candidate = self._solve_log_path or (
                getattr(self.session, "log_path", None)
                if self.session is not None else None
            )
            if candidate is not None:
                target = Path(candidate)
        if target is not None:
            self._log_viewer.open_log(target)
        self._log_viewer.show()
        self._log_viewer.raise_()
        return self._log_viewer

    def _adopted_config(self, settings: dict):
        cfg = self.tech.cfg
        return replace(
            cfg,
            reduce_algorithm=str(settings["algorithm"]),
            reduce_tau=float(settings["tau"]),
            reduce_max_fill=int(settings["max_fill"]),
            reduce_r_threshold=float(settings["r_threshold"]),
            reduce_short_body_to_rail=bool(settings["short_body_to_rail"]),
            **{f"reduce_{key}": value for key, value in settings["merge_options"].items()},
            probe_window=settings["probe_window"],
            stimulus_ramp_ns=float(settings.get(
                "stimulus_ramp_ns", cfg.stimulus_ramp_ns)),
            max_tran_range_ns=tuple(float(v) for v in settings.get(
                "max_tran_range_ns", cfg.max_tran_range_ns)),
            mesh=settings.get("mesh", cfg.mesh),
            tran_step_divisor=settings.get(
                "tran_step_divisor", cfg.tran_step_divisor),
            mesh_rc_fraction=settings.get(
                "mesh_rc_fraction", cfg.mesh_rc_fraction),
            local_max_jobs=settings["local_max_jobs"],
            deck_timeout_min=float(settings.get(
                "deck_timeout_min", cfg.deck_timeout_min)),
            execution_lsf=settings["execution_lsf"],
            optimize_column_order=tuple(settings.get(
                "optimize_column_order", cfg.optimize_column_order)),
            optimize_hidden_columns=tuple(settings.get(
                "optimize_hidden_columns", cfg.optimize_hidden_columns)),
            sweep_column_order=tuple(settings.get(
                "sweep_column_order", cfg.sweep_column_order)),
            sweep_hidden_columns=tuple(settings.get(
                "sweep_hidden_columns", cfg.sweep_hidden_columns)),
        )

    def validate_config_settings(self, settings: dict) -> None:
        """Validate edited settings without mutating session state."""
        from longhaul.tech import _check_lpe

        adopted = self._adopted_config(settings)
        _check_lpe(adopted, self.tech.catalog)

    def apply_config_settings(self, settings: dict, *, from_columns: bool = False) -> None:
        """Adopt dialog settings and schedule the next solve."""
        from longhaul.tech import _check_lpe

        previous = self.tech.cfg
        adopted = self._adopted_config(settings)
        apply_cfg = getattr(self.tech, "apply_cfg", None)
        reducer_changed = replace(
            adopted, probe_window=previous.probe_window,
            local_max_jobs=previous.local_max_jobs,
            deck_timeout_min=previous.deck_timeout_min,
            execution_lsf=previous.execution_lsf,
            optimize_column_order=previous.optimize_column_order,
            optimize_hidden_columns=previous.optimize_hidden_columns,
            sweep_column_order=previous.sweep_column_order,
            sweep_hidden_columns=previous.sweep_hidden_columns,
        ) != previous
        if not reducer_changed:
            self.tech.cfg = adopted
        elif callable(apply_cfg):
            apply_cfg(adopted)
        else:
            _check_lpe(adopted, self.tech.catalog)
            self.tech.cfg = adopted
        if (adopted.local_max_jobs != previous.local_max_jobs
                or adopted.execution_lsf != previous.execution_lsf):
            self.tech.compute.set_launch_limits(
                local=adopted.local_max_jobs or self.tech.workers,
                farm=farm_max_jobs(self.tech), hard_local=bool(adopted.local_max_jobs))
        for tab in (self.sweep_tab, self.optimize_tab):
            if tab.tech is not self.tech:
                tab.tech.cfg = adopted
                if hasattr(self.tech, "revision") and hasattr(tab.tech, "revision"):
                    tab.tech.revision = self.tech.revision
        if not from_columns:
            self.optimize_tab.note_config_column_default(adopted)
        self.optimize_tab.refresh_job_limit()
        self.optimize_tab.apply_column_layout()
        self.sweep_tab.apply_column_layout()
        if self._config_dialog is not None:
            if from_columns:
                self._config_dialog.refresh_columns_from(self.tech.cfg)
            else:
                self._config_dialog.refresh_from(self.tech.cfg)
        if adopted.max_tran_range_ns != previous.max_tran_range_ns:
            self._refresh_tran_bounds()
        if reducer_changed or adopted.probe_window != previous.probe_window:
            self._schedule()

    def _on_side_settings_changed(self) -> None:
        self._schedule()
        self._refresh_side_plan()

    def _refresh_side_plan(self, *_args) -> None:
        """Redraw the inline track plan view from the current route.

        Refreshing never submits a solve; only the schedule does that.
        """
        if self._building:
            return
        view = self.side_routes.plan_view
        if view is None:
            return
        try:
            geometry = track_geometry(self.tech.stack, self.route())
        except RouteError as exc:
            view.set_geometry(None, str(exc))
            return
        view.set_geometry(geometry)

    def tran_bounds(self) -> tuple[float, float]:
        """The transition slider's current bounds, for the optimizer's grid default."""
        return self.tran_slider.minimum(), self.tran_slider.maximum()

    def _reject_unusable(self, route: RouteInputs, max_tran_ns: float) -> None:
        """Refuse a route no control can show, before any control moves.

        Every complaint names its field, so an applied candidate that cannot be
        shown exactly is reported instead of being snapped into something else."""
        stack = self.tech.stack
        validate_route(self.tech.cfg, self.tech.catalog, stack, route,
                       wire_rc_backend=getattr(self.tech, "wire_rc_backend", None))
        if not (math.isfinite(max_tran_ns) and max_tran_ns > 0):
            raise RouteError(
                f"{setting_label('max_tran_ns')}: must be finite and above 0, "
                f"got {max_tran_ns}")

    def show_route(self, route: RouteInputs, max_tran_ns: float,
                   result: SolveResult | None = None) -> None:
        """Set every control from a route, then solve. Used by Solve best.

        The route and the limit come back from `route()` and `max_tran_ns()`
        unchanged: nothing here rounds, snaps or re-picks a value.

        With `result` — the candidate's own SolveResult from its Optimize run —
        the controls (N-sigma included) are set from it and it is presented
        directly: the probes and the waveform it points at are already in the
        cache, so no new solve is launched. A result that does not describe
        this route and limit falls back to solving as usual."""
        self._reject_unusable(route, max_tran_ns)
        self._building = True
        try:
            self.vth_combo.setCurrentText(route.vth)
            self._refresh_family_buttons()
            self.family_buttons[route.family].setChecked(True)
            self._refresh_drives(route.drive)
            self.drive_slider.setValue(str(route.drive))
            self.length_edit.setText(format_input_length(route.length_um))
            self.layer_slider.setValue(route.layer)
            self._refresh_layer_choices(route.below_layer, route.above_layer)
            self.below_density_slider.setValue(route.below_density, preserve_exact=True)
            self.above_density_slider.setValue(route.above_density, preserve_exact=True)
            self.width_slider.setValue(route.width_factor, preserve_exact=True)
            self.spacing_slider.setValue(route.spacing_factor, preserve_exact=True)
            self.below_scale_slider.setValue(route.below_scale, preserve_exact=True)
            self.above_scale_slider.setValue(route.above_scale, preserve_exact=True)
            self._refresh_density_enabled()
            self._refresh_cuts()
            if route.via_cuts in self.cut_buttons:
                self.cut_buttons[route.via_cuts].setChecked(True)
            self.supply_slider.setValue(route.supply_pin_ohms, preserve_exact=True)
            self.vdd_boost_slider.setValue(route.vdd_boost_pct, preserve_exact=True)
            self._update_vdd_boost_voltage()
            if self.decap_combo.isEnabled():
                decap = self.tech.catalog.resolve_decap(route.decap_cell)
                if decap is not None:
                    self.decap_combo.setCurrentText(decap.name)
            self.decap_count_slider.setValue(float(route.decap_count), preserve_exact=True)
            self.decap_pin_slider.setValue(
                float(route.decap_pin_ohms), preserve_exact=True)
            self._refresh_predrivers(route.vth, route.predriver)
            self.side_routes.set_settings(route.sides, shielded=route.shielded)
            self._refresh_tran_bounds()
            self.tran_slider.setValue(max_tran_ns, preserve_exact=True)
            if result is not None:
                self.sigma_slider.setValue(result.sigma_multiplier, preserve_exact=True)
        finally:
            self._building = False
        self._refresh_side_plan()
        if (result is not None and result.route == route
                and result.status in SOLVE_STATES and result.status != "cancelled"
                and math.isclose(result.max_tran_s, max_tran_ns * 1e-9, rel_tol=1e-9)
                and _result_revision(result) == getattr(self.tech, "revision", None)):
            # Present the cached result itself, as a finished worker would
            # (`_on_finished`): no timer, no new solve. A solve still running
            # would hold its slots, grey Netlist/Export and then overwrite this.
            self._timer.stop()
            if self.jobs.job(SOLVE) is not None:
                self.cancel_job(SOLVE)
            self._revision += 1
            self._accepted = result
            self._accepted_request = SolveRequest(
                revision=self._revision, route=route, max_tran_ns=max_tran_ns,
                sigma=self.sigma_override())
            self._accepted_tech = self.tech
            self._notice = None
            self._progress = None
            self._state = result.status if result.status in SOLVE_STATES else "failed"
            if result.status == "failed":
                self._failure = (f"error: {result.error}", tuple(result.error_logs))
            else:
                self._failure = None
            self._drawn = None  # force the panel and waveform to rebuild
            self._render()
            return
        self._mark_stale()
        self._timer.start(0)

    def solve_file(self) -> SolveFile:
        """The tab as a SolveFile: every route scalar, the limit, sigma, and
        the entered neighbor settings."""
        current = self.route()
        values = {name: getattr(current, name) for name in ROUTE_SCALAR_FIELDS}
        values["max_tran_ns"] = self.max_tran_ns()
        values["sigma"] = self.sigma()
        return SolveFile(values, sides=self.side_settings())

    def set_solve_file(self, f: SolveFile) -> None:
        """Set every control from a SolveFile, refusing it whole first.

        `show_route` rejects a route no control can show before any control
        moves; the file's entered settings then win over the route's
        effective ones. Schedules one solve.
        """
        route = f.route(self.route())
        # A scale the file does not name keeps its slider's value, which the
        # current route may not hold (no plane there).
        scales = {"below_scale": self.below_scale_slider.value(),
                  "above_scale": self.above_scale_slider.value()}
        route = resolve_config_planes(route, self.tech.cfg, self.tech.stack,
                                      {**scales, **f.values})
        limit = f.values.get("max_tran_ns", self.max_tran_ns())
        self.show_route(route, limit)
        self.side_routes.set_settings(f.sides)
        if "sigma" in f.values:
            self.sigma_slider.setValue(f.values["sigma"], preserve_exact=True)

    def _current_file_tab(self):
        """The tab File > Load, Save and Save as act on: the one in front."""
        front = self.main_tabs.currentWidget()
        if front is self.sweep_tab or front is self.optimize_tab:
            return front
        return self

    def _refresh_file_menu(self) -> None:
        if not hasattr(self, "main_tabs"):
            return  # the Solve tab's widgets are built before the tab stack
        self._save_action.setEnabled(self._current_file_tab().current_path is not None)

    def _study_path_changed(self, kind: str, path: Path | None) -> None:
        if self.session is not None:
            attr = {"solve": "solve_path", "sweep": "sweep_path",
                    "optimize": "opt_path"}[kind]
            setattr(self.session, attr, path)
        self._refresh_file_menu()

    def _refresh_save_now(self) -> None:
        enabled = self.current_path is not None
        self.save_now_button.setEnabled(enabled)
        self.save_now_button.setToolTip(
            f"Save to {self.current_path}" if enabled
            else "Load a file or use Save as first")

    def _set_current_path(self, path) -> None:
        self.current_path = Path(path).resolve() if path is not None else None
        self._refresh_save_now()
        self._study_path_changed("solve", self.current_path)

    def save_to(self, path) -> None:
        Path(path).write_text(dump_solve(self.solve_file()))

    def load_from(self, path) -> None:
        self.set_solve_file(load_solve(Path(path)))

    def save_now(self) -> None:
        if self.current_path is None:
            return
        try:
            self.save_to(self.current_path)
        except (PlanError, OSError) as exc:
            self._set_status(str(exc))
            return
        self._set_status(f"Saved {self.current_path}")

    def _save_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save solve", "solve.toml",
                                              "Solve files (*.toml)")
        if not path:
            return
        try:
            self.save_to(path)
        except (PlanError, OSError) as exc:
            self._set_status(str(exc))
            return
        self._set_current_path(path)
        self._set_status(f"Saved {self.current_path}")

    def _load_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load solve", "", "Solve files (*.toml)")
        if not path:
            return
        try:
            self.load_from(path)
        except (PlanError, RouteError, OSError) as exc:
            self._set_status(str(exc))
            return
        self._set_current_path(path)

    def result_text(self) -> str:
        return self.result_label.text()

    def status_text(self) -> str:
        return self.status_label.text()

    def show_config_notice(self, text: str | None) -> None:
        """Show a config-update notice in the status bar before a solve starts."""
        self._config_notice = text
        if self._state in ("idle", "pending"):
            self._render()

    # -- submitted snapshot, accepted result, previous result ----------------------

    @property
    def solve_state(self) -> str:
        """One of SOLVE_STATES: what the Solve tab is showing right now."""
        return self._state

    @property
    def submitted_request(self) -> SolveRequest | None:
        return self._submitted

    @property
    def accepted_result(self) -> SolveResult | None:
        """The result bound to the revision the inputs still hold, if any."""
        return self._accepted

    @property
    def accepted_request(self) -> SolveRequest | None:
        return self._accepted_request

    @property
    def error_logs(self) -> tuple[str, ...]:
        """The simulator logs of the last failure; they stay reachable after it."""
        return self._failure[1] if self._failure is not None else ()

    @property
    def last_result(self) -> SolveResult | None:
        return self._accepted

    @last_result.setter
    def last_result(self, result: SolveResult | None) -> None:
        self._accepted = result
        self._accepted_request = self._submitted if result is not None else None
        self._accepted_tech = self.tech if result is not None else None
        self._render()

    # -- control coupling ---------------------------------------------------------

    def _selected_family(self) -> str:
        return next(f for f, b in self.family_buttons.items() if b.isChecked())

    def _refresh_family_buttons(self) -> None:
        """Disable families the chosen Vth lacks; move off one that became unavailable."""
        vth = self.vth_combo.currentText()
        available = self.tech.catalog.families(vth)
        for family, button in self.family_buttons.items():
            button.setEnabled(family in available)
        if self._selected_family() not in available:
            self.family_buttons[available[0]].setChecked(True)

    def _refresh_drives(self, wanted: int) -> None:
        vth, family = self.vth_combo.currentText(), self._selected_family()
        drives = self.tech.catalog.drives(vth, family)
        keep = self.tech.catalog.nearest_drive(vth, family, wanted)
        self.drive_slider.setChoices([str(d) for d in drives], keep=str(keep))

    def _tran_bounds(self, vth: str, family: str, drive: int) -> tuple[float, float]:
        return tran_bounds_ns(self.tech.cfg)

    def _refresh_tran_bounds(self) -> None:
        self.tran_slider.setBounds(*self._tran_bounds(
            self.vth_combo.currentText(), self._selected_family(),
            int(self.drive_slider.value())))

    def _supports_planes(self) -> bool:
        backend = getattr(self.tech, "wire_rc_backend", None)
        return backend is None or backend.supports_over_under_planes()

    def _supports_density(self) -> bool:
        backend = getattr(self.tech, "wire_rc_backend", None)
        return backend is None or backend.supports_layer_density()

    def _refresh_layer_choices(self, below: str, above: str) -> None:
        stack = self.tech.stack
        layer = self.layer_slider.value()
        backend = getattr(self.tech, "wire_rc_backend", None)
        if self._supports_planes():
            belows = list(paired_below_choices(stack, layer, backend))
        else:
            belows = ["FOX"]
        below_metals = [token for token in belows if token != "FOX"]
        below_value = self.below_plane.configure(
            below_metals, below, sentinel_available="FOX" in belows,
            fallback=below_metals[-1] if below_metals else None)
        if self._supports_planes():
            aboves = list(paired_above_choices(stack, layer, below_value, backend))
        else:
            aboves = ["none"]
        above_metals = [token for token in aboves if token != "none"]
        self.above_plane.configure(
            above_metals, above, sentinel_available="none" in aboves,
            fallback=above_metals[0] if above_metals else None)

    def _refresh_density_enabled(self) -> None:
        supports = self._supports_density()
        below_is_metal = self.below_check.isChecked()
        above_is_metal = self.above_check.isChecked()
        self.below_density_slider.setEnabled(supports and below_is_metal)
        self.above_density_slider.setEnabled(supports and above_is_metal)
        self.below_scale_slider.setEnabled(below_is_metal)
        self.above_scale_slider.setEnabled(above_is_metal)
        if not self._supports_planes():
            self.below_check.setToolTip(DENSITY_UNSUPPORTED_HELP)
            self.above_check.setToolTip(DENSITY_UNSUPPORTED_HELP)
        elif not self.below_check.isEnabled():
            self.below_check.setToolTip(LAYER_BELOW_HELP)
        else:
            self.below_check.setToolTip("")
        if self._supports_planes():
            if not self.above_check.isEnabled():
                self.above_check.setToolTip(LAYER_ABOVE_HELP)
            else:
                self.above_check.setToolTip("")
        if not supports:
            self.below_density_slider.setToolTip(DENSITY_UNSUPPORTED_HELP)
            self.above_density_slider.setToolTip(DENSITY_UNSUPPORTED_HELP)
        else:
            self.below_density_slider.setToolTip(
                BELOW_DENSITY_HELP if below_is_metal else FOX_DENSITY_HELP)
            self.above_density_slider.setToolTip(
                ABOVE_DENSITY_HELP if above_is_metal else NONE_ABOVE_DENSITY_HELP)

    def _refresh_cuts(self) -> None:
        """Disable cut counts below MINIMUMCUT. Return an error message if none is feasible."""
        name = self.layer_slider.value()
        layer = self.tech.stack.layer(name)
        width = self.width_slider.value() * layer.min_width_um
        needed = layer.min_cuts(width)
        choices = sorted(self.cut_buttons)
        allowed = [c for c in choices if c >= needed]
        self._cut_group.blockSignals(True)
        for cuts, button in self.cut_buttons.items():
            button.setEnabled(cuts in allowed)
        checked = next(c for c, b in self.cut_buttons.items() if b.isChecked())
        if allowed and checked not in allowed:
            above = [c for c in allowed if c >= checked]
            self.cut_buttons[above[0] if above else allowed[-1]].setChecked(True)
        self._cut_group.blockSignals(False)
        self._cut_error = None if allowed else (
            f"{setting_label('via_cuts')}: {width:g} µm on {name} needs "
            f"{gui_format.count_noun(needed, 'cut')}; choices are {choices}")

    def _refresh_predrivers(self, vth: str, preferred: str | None = None) -> None:
        names = self.tech.catalog.boundary_names(vth)
        keep = preferred if preferred is not None else self.predriver_combo.currentText()
        self.predriver_combo.blockSignals(True)
        self.predriver_combo.clear()
        self.predriver_combo.addItems(names)
        if keep and keep in names:
            self.predriver_combo.setCurrentText(keep)
        else:
            try:
                default_pd = self.tech.catalog.resolve_predriver(
                    self.tech.cfg.predriver, vth,
                    self.tech.cfg.end_load_family, self.tech.cfg.end_load_drive)
                if default_pd.name in names:
                    self.predriver_combo.setCurrentText(default_pd.name)
            except (RouteError, ConfigError):
                pass
        self.predriver_combo.blockSignals(False)
        self._refresh_end_load_label(vth)

    def _refresh_end_load_label(self, vth: str) -> None:
        cfg = self.tech.cfg
        try:
            end_cell = self.tech.catalog.boundary_cell(
                vth, cfg.end_load_family, cfg.end_load_drive)
            self.end_load_label.setText(end_cell.name)
        except (RouteError, ConfigError):
            self.end_load_label.setText(f"{cfg.end_load_family}_{cfg.end_load_drive}")

    def _on_cell_changed(self, *_) -> None:
        if self._building:
            return
        self._refresh_predrivers(self.vth_combo.currentText())
        self._refresh_family_buttons()
        self._refresh_drives(int(self.drive_slider.value()))
        self._refresh_tran_bounds()
        self._schedule()

    def _on_family_toggled(self, _button, checked: bool) -> None:
        if checked:
            self._on_cell_changed()

    def _on_drive_changed(self, _value: str) -> None:
        self._refresh_tran_bounds()
        self._schedule()

    def _on_below_changed(self, *_args) -> None:
        # The above planes depend on the below plane: keep the current one
        # when it still pairs, else fall back to the nearest offered.
        self._refresh_layer_choices(self.below_plane.value(),
                                    self.above_plane.value())
        self._on_neighbor_changed()

    def _on_neighbor_changed(self, *_args) -> None:
        self._refresh_density_enabled()
        self._schedule()

    def _on_layer_changed(self, _value: str) -> None:
        self._refresh_layer_choices(self.below_plane.value(),
                                    self.above_plane.value())
        self._refresh_density_enabled()
        self._refresh_cuts()
        self._schedule()

    def _on_width_changed(self, _value: float) -> None:
        self._refresh_cuts()
        self._schedule()

    # -- solving ------------------------------------------------------------------

    def _front_mode(self) -> str:
        """The mode of the tab in front, from the mode tab widget's index."""
        modes = (SOLVE, SWEEP, OPTIMIZE)
        index = self.main_tabs.currentIndex()
        return modes[index] if 0 <= index < len(modes) else SOLVE

    @property
    def activity_text(self) -> str:
        """What the persistent activity line shows, whatever tab is in front:
        every running job, Solve first, with the slots it holds."""
        items = []
        for job in self.jobs.jobs():
            if job.cancelling or job.token.cancelled:
                word = "stopping" if job.mode in STOP_MODES else "cancelling"
                items.append(f"{job.mode} {word}…")
                continue
            detail = f" · {job.progress}" if job.progress else ""
            held = (job.client.held(LOCAL) + job.client.held(FARM)
                    if job.client is not None else 0)
            sims = f" ({held} sim{'' if held == 1 else 's'})" if held else ""
            items.append(f"{job.mode} running{detail}{sims}")
        return " | ".join(items) if items else "idle"

    def cancel_job(self, mode: str) -> None:
        """Cancel the named mode's job. Every caller names its mode (the tabs
        pass their own, the footer passes the front tab's), so cancelling one
        job never depends on which tab happens to be in front."""
        active = self.jobs.job(mode)
        if active is None:
            return
        if mode == SOLVE:
            self._timer.stop()
            if self._solve_job is active:
                # No study should resume a solve the user cancelled while its
                # worker was still draining.
                self._solve_job = None
                if self._state == "running":
                    self._state = "cancelled"
        self.jobs.cancel(active.id)

    def cancel_front_job(self) -> None:
        """Cancel the job of the tab in front (the footer Cancel button)."""
        self.cancel_job(self._front_mode())

    def _on_jobs_changed(self) -> None:
        if self._building:
            return
        self._render()

    def _on_job_progress(self) -> None:
        """A progress-only tick: refresh the activity line (and the Solve
        status while a solve is running), never the whole render."""
        if self._building:
            return
        text = self.activity_text
        if self.activity_label.text() != text:
            self.activity_label.setText(text)
        set_running_indicator(self.activity_label, bool(self.jobs.jobs()))
        if self.jobs.job(SOLVE) is not None and self._state == "running":
            text, rich = self._status()
            self._set_status(text, rich)

    def _schedule(self, *_) -> None:
        if self._building or self._closing:
            return
        self._mark_stale()
        if not self.auto_update_check.isChecked():
            return  # the snapshot waits for Run solve
        self._timer.start(self._debounce_ms)

    def _run_now(self) -> None:
        """The primary action: submit the snapshot the controls hold right now."""
        if self._building or self._closing:
            return
        self._timer.stop()
        self._start_solve()

    def _on_auto_update_changed(self, enabled: bool) -> None:
        if self._building:
            return
        if enabled:
            self._schedule()
        else:
            self._timer.stop()
            self._render()

    def _mark_stale(self) -> None:
        """The inputs changed: a new revision starts and the old answer is dropped,
        because it no longer describes the controls on screen."""
        self._revision += 1
        self._accepted = self._accepted_request = self._accepted_tech = None
        self._state = "pending"
        self._notice = None
        self._progress = None
        self._render()


    def _start_solve(self) -> None:
        if self._closing:
            return
        self._config_notice = None
        if self._cut_error is not None:
            self._state, self._notice = "idle", self._cut_error
            self._render()
            return
        try:
            route = self.route()
            validate_route(self.tech.cfg, self.tech.catalog, self.tech.stack, route,
                           wire_rc_backend=getattr(self.tech, "wire_rc_backend", None))
        except RouteError as e:
            self._state, self._notice = "idle", gui_error_text(str(e))
            self._render()
            return
        job = self.jobs.acquire(SOLVE)
        if job is None:
            return
        self._progress = None
        request = SolveRequest(self._revision, route, self.max_tran_ns(),
                               self.sigma_override())
        self._accepted = self._accepted_request = self._accepted_tech = None
        self._submitted = request
        worker = SolveWorker(self._solve_fn, self.tech, request, job)
        self._solve_log_path = worker.log_path
        job.worker = worker
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        self._workers.append(worker)
        self._current = worker
        self._solve_job = job
        self._state, self._notice = "running", None
        self._render()
        worker.start()

    def _set_status(self, text: str, rich: bool = False) -> None:
        self.status_label.setTextFormat(
            Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
        self.status_label.setText(text)
        set_running_indicator(self.status_label, self._state == "running")

    def _on_progress(self, message: str) -> None:
        worker = self.sender()
        if worker.token.cancelled:
            return  # a cancelling solve reports nothing more
        if self.jobs.owns(worker.job.id):
            self._progress = message
            # Emits progress_changed: the activity line and this tab's
            # status update without a full render.
            self.jobs.report(worker.job.id, message)

    def _on_finished(self) -> None:
        worker = cast(SolveWorker, self.sender())
        worker.wait()
        worker.job.finish()  # every finished worker closes its client, owner or not
        if worker in self._workers:
            self._workers.remove(worker)
        # Only the job that still owns its mode's slot may settle the busy
        # state and the presentation; a superseded job's late finish is
        # ignored by ID.
        owned = self.jobs.owns(worker.job.id)
        if owned:
            self.jobs.release(worker.job.id)
            self._current = None
            self._solve_job = None
            self._progress = None
        request = worker.request
        # Every outcome belongs to the job that submitted it: a late signal from a
        # superseded job, or a completion for inputs that have since moved on, must
        # not replace the status or presentation of the current draft.
        current = owned and request.revision == self._revision
        if worker.token.cancelled:
            # A cancelled solve has no answer to give, not even a previous one.
            if current:
                self._state = "cancelled"
                self._render()
            return
        if worker.error is not None:
            if current:
                self._state = "failed"
                self._failure = (f"error: {worker.error}", worker.error_logs)
                self._render()
            return
        result = worker.result
        if result is None or result.status == "cancelled":
            if current:
                self._state = "cancelled"
                self._render()
            return
        if not current:
            return  # the inputs moved on or another job owns the slot
        self._accepted, self._accepted_request = result, request
        self._accepted_tech = worker.run_tech
        self._notice = None
        self._state = result.status if result.status in SOLVE_STATES else "failed"
        if result.status == "failed":
            self._failure = (f"error: {result.error}", tuple(result.error_logs))
        else:
            self._failure = None
        self._render()
        if result.status in ("met", "cannot_meet"):
            self.schedule_session_state_save()

    # -- one render path for every state -------------------------------------------

    def _displayed(self) -> tuple[SolveResult | None, SolveRequest | None, bool]:
        """The current result, if it carries measured values; nothing otherwise."""
        if (self._accepted is not None and self._accepted.probe is not None
                and self._accepted_request is not None):
            return self._accepted, self._accepted_request, True
        return None, None, False

    def _diagram_view(self) -> tuple[SolveResult | None, str]:
        """The current result's schematic, its best attempt, or an empty state."""
        result = self._accepted
        if result is None:
            return None, "awaiting"
        if result.probe is not None and result.n_stages is not None:
            return result, "current"
        if result.status == "cannot_meet":
            if result.best_n is not None:
                return result, "best_attempt"
            return None, "no_design"
        if result.status in ("failed", "cancelled"):
            return None, result.status
        return None, "no_design"

    def _cached_log_tail(self, path: Path) -> str:
        """The last lines of `path`, re-read only when the file changed.

        `_render()` runs on every tab switch and jobs change; the tail
        lookup is keyed by (path, mtime, size) so an unchanged log is not
        re-read from disk each time.
        """
        try:
            stat = path.stat()
        except OSError:
            return ""
        key = (path, stat.st_mtime_ns, stat.st_size)
        if self._tail_cache is not None and self._tail_cache[:3] == key:
            return self._tail_cache[3]
        tail = log_tail(path, 20)
        self._tail_cache = (*key, tail)
        return tail

    def _render(self) -> None:
        result, request, current = self._displayed()
        # The empty state is keyed by what it says, so a new reason redraws it.
        key = ((id(result), current) if result is not None
               else (None, self._empty_note()))
        if key != self._drawn:
            self._drawn = key
            self._netlist_dirty = True
            if result is not None:
                self._build_panel(result)
                self._draw_waveform(result, self._accepted_tech or self.tech)
            else:
                self._blank_results(self._empty_note())
            if self.tabs.currentWidget() is self.netlist_view:
                self._refresh_netlist_tab()
        self._render_diagram()
        self.result_label.setText(self._text_for(request, result)
                                  if result is not None else "")
        self.summary_label.setText(self._summary_text())
        logs = self.error_logs
        self.logs_label.setText(f"simulator logs: {_log_links(logs)}" if logs else "")
        self.logs_label.setVisible(bool(logs))
        active_log = self._solve_log_path or (
            getattr(self.session, "log_path", None) if self.session is not None else None
        )
        if active_log is not None:
            tail = ""
            tail_path = active_log
            if self._state == "failed":
                tail_path = Path(logs[0]) if logs and Path(logs[0]).is_file() else active_log
                tail = self._cached_log_tail(tail_path)
            self.study_log_label.setToolTip(tail)
            link = format_log_link(active_log)
            if tail_path != active_log:
                # The tail came from a simulator log, not the study log:
                # name its own file instead of passing it off as this one.
                tail_link = format_log_link(tail_path)
                self.study_log_label.setText(
                    f"{link}<br/>Last lines of {tail_link}:"
                    f"<pre>{html.escape(tail)}</pre>" if tail
                    else f"{link}<br/>{tail_link}"
                )
            else:
                self.study_log_label.setText(
                    f"{link}<pre>{html.escape(tail)}</pre>" if tail else link
                )
            self.study_log_label.setVisible(True)
        else:
            self.study_log_label.setToolTip("")
            self.study_log_label.setText("")
            self.study_log_label.setVisible(False)
        # The table keeps the same text colour while a solve runs and after it
        # finishes: the stale label, not a palette flip, says which snapshot it is.
        self.panel.setEnabled(True)
        # Only a current result feeds the current-result copy actions.
        has_current = self._accepted is not None and self._accepted_request is not None
        self.copy_text_button.setEnabled(has_current)
        self.copy_json_button.setEnabled(has_current)
        if self.netlist_view.pop_out_button is not None:
            self.netlist_view.pop_out_button.setEnabled(
                result is not None and result.status == "met"
                and result.probe is not None and self.jobs.job(SOLVE) is None)
        self.export_schematic_button.setEnabled(self.diagram.data is not None)
        self.export_report_button.setEnabled(
            has_current and self.jobs.job(SOLVE) is None)
        accurate_already = is_already_accurate(self.tech.cfg)
        self.accurate_button.setEnabled(
            not accurate_already and self.jobs.job(ACCURATE) is None)
        self.accurate_button.setToolTip(ACCURATE_ALREADY_TIP if accurate_already
                                        else ACCURATE_TIP)
        text = self.activity_text
        if self.activity_label.text() != text:
            self.activity_label.setText(text)
        set_running_indicator(self.activity_label, bool(self.jobs.jobs()))
        front = self.jobs.job(self._front_mode())
        cancelling = front is not None and (front.cancelling or front.token.cancelled)
        self.cancel_button.setVisible(front is not None)
        self.cancel_button.setEnabled(front is not None and not cancelling)
        if front is not None and front.mode in STOP_MODES:
            stopping = "Stopping…" if cancelling else (
                "Stop optimization" if front.mode == OPTIMIZE else "Stop sweep")
            self.cancel_button.setText(stopping)
        else:
            self.cancel_button.setText(
                "Cancelling…" if cancelling
                else f"Cancel {front.mode}" if front is not None else "Cancel")
        text, rich = self._status()
        self._set_status(text, rich)

    def _render_diagram(self) -> None:
        shown, state = self._diagram_view()
        if shown is self._drawn_diagram and state == self.diagram.state:
            return
        had_diagram = self.diagram.data is not None
        self._drawn_diagram = shown
        tech = self._accepted_tech or self.tech
        diagram = RouteDiagramData.from_result(tech, shown) if shown is not None else None
        self.diagram.set_data(diagram, state)
        self.export_schematic_button.setEnabled(diagram is not None)
        if diagram is None:
            self.diagram_header_bar.hide()
            self.diagram_heading.hide()
            self.diagram_facts.hide()
            self.diagram_note.hide()
            if self._schematic_dialog is not None:
                self._schematic_dialog.close()
            total_h = max(480, self.right_splitter.height())
            self.right_splitter.setSizes([72, max(PANEL_MIN_HEIGHT, total_h - 72)])
            return
        if (state == "best_attempt" and shown is not None
                and shown.best_n is not None):
            heading = (f"best attempt · "
                       f"{gui_format.count_noun(shown.best_n, 'stage')} · "
                       "misses the limit")
        else:
            heading = f"{diagram.title} · {diagram.subtitle}"
        self.diagram_heading.setText(heading)
        self.diagram_facts.setText(" · ".join(diagram.facts))
        self.diagram_note.setText(" · ".join(diagram.notes))
        self.diagram_header_bar.show()
        self.diagram_heading.show()
        self.diagram_facts.show()
        self.diagram_note.setVisible(bool(diagram.notes))
        if self._schematic_dialog is not None:
            self._schematic_dialog.diagram.set_data(diagram, state)
            self._schematic_dialog.diagram.select_stage(self.diagram.selected_stage)
            self._schematic_dialog.setWindowTitle(
                f"Route schematic \u2014 {diagram.title}")
        if not had_diagram:
            total_h = max(780, self.right_splitter.height())
            wanted = min(430, max(360, int(total_h * 0.39)))
            self.right_splitter.setSizes([wanted, max(PANEL_MIN_HEIGHT, total_h - wanted)])

    def summary_metrics_text(self) -> str:
        """The grouped summary the Solve pane leads with."""
        return self.summary_metrics.text()

    def _summary_rows(self, result: SolveResult) -> list[tuple[str, str]]:
        values = outputs.values(result)
        rows = []
        for _label, name in SUMMARY_METRICS:
            value = values[name]
            if value is None:
                continue
            output = outputs.by_name(name)
            shown = gui_format.format_output(output, value, result)
            rows.append((gui_format.output_label(output, result), shown))
        return rows

    def _cannot_meet_text(self, result: SolveResult) -> str:
        limit = gui_format.format_limit_ns(result.max_tran_s)
        text = f"Cannot meet max transition {limit}."
        if result.best_n is not None and result.best_worst_tran_s is not None:
            worst = gui_format.format_time(result.best_worst_tran_s)
            text += (f" Best attempt: {gui_format.count_noun(result.best_n, 'stage')}, "
                     f"worst transition {worst}.")
        return text

    def _summary_text(self) -> str:
        if self._accepted is not None and self._accepted_request is not None:
            word = _STATUS_WORDS.get(self._accepted.status, self._accepted.status)
            head = f"Current result — {_identity(self._accepted_request)}: {word}"
            if self._accepted.status == "cannot_meet":
                return f"{head}\n\n{self._cannot_meet_text(self._accepted)}"
            return head
        if self._state == "running" and self._submitted is not None:
            return f"No current result yet — solving {_identity(self._submitted)}"
        if self._state == "pending":
            return "No current result — the inputs changed since the last result"
        if self._state == "failed":
            return "No current result — the solve failed"
        if self._state == "cancelled":
            return "No current result — the solve was cancelled"
        return "No current result"

    def _status(self) -> tuple[str, bool]:
        state, result = self._state, self._accepted
        if state == "running":
            return (f"solving: {self._progress}" if self._progress else "solving …"), False
        if state == "pending":
            if self._config_notice:
                return self._config_notice, False
            if not self.auto_update_check.isChecked():
                return "inputs changed — press Run solve", False
            return "waiting for the inputs to settle …", False
        if state == "idle":
            return self._notice or self._config_notice or "", False
        if state == "failed":
            message, logs = self._failure or (f"error: {result.error}" if result else "", ())
            links = _log_links(logs)
            if links:
                return f"{html.escape(message)} ({links})", True
            return message, False
        if state == "cancelled":
            return "cancelled: no result for this snapshot", False
        if result is None:
            return "", False
        warnings = "; ".join(w for w in result.warnings if "[polarity]" in w)
        if state == "met":
            if warnings:
                return warnings, False
            return (f"done: {result.simulated} simulated, {result.cached} cached, "
                    f"{result.seconds:.1f} s"), False
        if state == "cannot_meet":
            if result.best_n is None:
                why = next((w for w in result.warnings
                            if w.startswith("no stage count can meet")), None)
                return f"cannot meet: {why or 'no stage count was tried'}", False
            return (f"cannot meet: best "
                    f"{gui_format.count_noun(result.best_n, 'stage')}, "
                    f"worst {gui_format.format_time(result.best_worst_tran_s)}"), False
        return "", False

    def _text_for(self, request: SolveRequest | None, result: SolveResult) -> str:
        """The plain-text rendering of one result, from its own submitted snapshot."""
        lines = [f"route: {_identity(request)}", f"status: {result.status}"]
        summary = self._summary_rows(result)
        if summary:
            lines.append("Summary:")
            for label, shown in summary:
                lines.append(f"  {label}: {shown}")
        group = None
        for name, label, shown in self._pairs_for(result):
            if name != group:
                group = name
                lines.append(f"{name}:")
            lines.append(f"  {label}: {shown}")
        return "\n".join(lines)

    def _on_wave_tab_changed(self, _index: int) -> None:
        if self.tabs.currentWidget() is self.wave_canvas:
            # Deferred one tick so the layout has sized the canvas first.
            QTimer.singleShot(0, self._redraw_wave)
        elif self.tabs.currentWidget() is self.netlist_view and self._netlist_dirty:
            self._refresh_netlist_tab()

    def _build_accepted_decks(self):
        """Rebuild the top-level decks for the accepted met solve, or None."""
        result = self._accepted
        request = self._accepted_request
        if (result is None or request is None or result.status != "met"
                or result.probe is None):
            return None
        tech = self._accepted_tech or self.tech
        coarse_tran_s = (dict(result.fast_seed.tran_worst_s)
                         if result.fast_seed is not None
                         and result.fast_seed.tran_worst_s else None)
        built = probe_decks(
            tech, request.route, result.probe.n_stages,
            end_kind=result.probe.end_kind,
            max_tran_ns=request.max_tran_ns,
            coarse_tran_s=coarse_tran_s)
        return result, request, built

    def _refresh_netlist_tab(self) -> None:
        self._netlist_dirty = False
        result = self._accepted
        request = self._accepted_request
        if result is None or request is None:
            self.netlist_view.set_empty("Run a solve to view the SPICE netlist.")
            return
        if result.status != "met" or result.probe is None:
            self.netlist_view.set_empty(
                f"No SPICE netlist available (solve status: {result.status}).")
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            built_tuple = self._build_accepted_decks()
        except Exception as exc:  # noqa: BLE001 - any rebuild failure is reported
            self.netlist_view.set_empty(f"Cannot rebuild the netlist: {exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        if built_tuple is None:
            self.netlist_view.set_empty("Run a solve to view the SPICE netlist.")
            return
        res, req, built = built_tuple
        self.netlist_view.set_probe(res, req.route, built)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.wave_canvas and self._wave_dirty and event.type() in (
                QEvent.Type.Show, QEvent.Type.Resize):
            self._schedule_wave_flush()
        elif event.type() in (QEvent.Type.Show, QEvent.Type.Resize):
            for table in self.panel_tables:
                if watched is table.viewport():
                    table._fit_columns()
                    break
        return super().eventFilter(watched, event)

    def _schedule_wave_flush(self) -> None:
        if self._wave_flush_scheduled:
            return
        self._wave_flush_scheduled = True
        QTimer.singleShot(0, self._flush_wave)

    def _flush_wave(self) -> None:
        self._wave_flush_scheduled = False
        if self._wave_dirty:
            self._redraw_wave()

    def _redraw_wave(self) -> None:
        kind, payload = self._wave_state
        if kind == "result":
            result, tech = payload  # type: ignore[misc]
            self._draw_waveform(result, tech)
        else:
            self._blank_results(str(payload))

    def _refit_wave_legend(self) -> None:
        # The new legend copies each line's look, so none may be lit.
        self.wave_hover.clear(redraw=False)
        fit_legend(self.wave_figure, current_theme().plot)
        self.wave_hover.arm()

    def _apply_wave_layout(self) -> None:
        """Constrained layout + draw, only on a canvas laid out at a real size.

        The waveform tab starts hidden with no geometry: laying out there
        collapses the axes to zero and matplotlib warns
        (`constrained_layout not applied...`). Skipping leaves the figure
        for the tab-change redraw above (or Qt's own resize draw) to paint
        cleanly once shown."""
        canvas = self.wave_canvas
        if not canvas.isVisible() or canvas.width() <= 0 or canvas.height() <= 0:
            self._wave_dirty = True
            return
        self.wave_figure.set_layout_engine("constrained")
        canvas.draw_idle()
        self._wave_dirty = False

    def _blank_results(self, note: str = "no result yet") -> None:
        self._wave_state = ("blank", note)
        self._panel_pairs = []
        for table in self.panel_tables:
            self._fill_table(table, [])
            table.setVisible(False)
        self.panel_scroll.setVisible(False)
        self.summary_metrics.set_rows([])
        self.summary_metrics.setVisible(False)
        style = current_theme().plot
        self.wave_hover.clear(redraw=False)
        self.wave_figure.clear()
        ax = self.wave_figure.add_subplot()
        ax.set_xticks([])
        ax.set_yticks([])
        # The axes keep saying what they would show, so an empty pane is still legible.
        ax.set_xlabel(f"Time ({gui_format.current_units().input_time_unit})")
        ax.set_ylabel("Voltage (V)")
        ax.text(0.5, 0.5, note, ha="center", va="center", transform=ax.transAxes,
                color=style.muted)
        apply_style(self.wave_figure, ax, style)
        self.wave_axes = ax
        self.side_axes = None
        self._apply_wave_layout()

    def _empty_note(self) -> str:
        """What the empty waveform says: why it holds nothing, and which snapshot any
        current result belongs to."""
        if self._accepted is not None:
            text = "the current result has no selected probe, so no waveform"
        elif self._state == "running" and self._submitted is not None:
            text = f"solving {_identity(self._submitted)} …"
        elif self._state == "pending" and self._submitted is not None:
            text = "waiting for the inputs to settle …"
        elif self._state == "failed":
            text = "the solve failed: no waveform"
        elif self._state == "cancelled":
            text = "the solve was cancelled: no waveform"
        else:
            text = "no result yet"
        return text

    def panel_values(self) -> dict[str, str]:
        """The formatted label -> value pairs the panel shows."""
        return {label: shown for _group, label, shown in self._panel_pairs}

    def _result_table(self) -> QTableWidget:
        """One results column: a heading row per group, then label and value cells.

        A table (not a grid of labels) gives the aligned columns, banding and
        selection a spreadsheet has, and the value cell sits immediately right
        of its label so the pairing is unambiguous."""
        table = QTableWidget(0, 2)
        table.setHorizontalHeaderLabels(["", ""])
        table.horizontalHeader().setVisible(False)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.setWordWrap(True)
        table.setTextElideMode(Qt.TextElideMode.ElideNone)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setFixedHeight(0)
        table.verticalHeader().setMinimumSectionSize(0)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.viewport().installEventFilter(self)

        def fit_columns() -> None:
            """Keep values immediately right of labels when wide, and never
            let a long label squeeze numeric values into ellipses when narrow."""
            fm = table.fontMetrics()
            pad = 20
            lbl_w = 0
            val_w = 0
            model = table.model()
            for r in range(table.rowCount()):
                if table.columnSpan(r, 0) > 1:
                    continue
                lbl_item = table.item(r, 0)
                val_item = table.item(r, 1)
                if lbl_item is not None and lbl_item.text():
                    hint = table.sizeHintForIndex(model.index(r, 0)).width() + 10
                    lbl_w = max(lbl_w, fm.horizontalAdvance(lbl_item.text()) + pad, hint)
                if val_item is not None and val_item.text():
                    hint = table.sizeHintForIndex(model.index(r, 1)).width() + 10
                    val_w = max(val_w, fm.horizontalAdvance(val_item.text()) + pad, hint)
            avail = table.viewport().width()
            live = table.isVisible() and avail > 0
            if not live:
                col0 = max(60, lbl_w)
            else:
                # Guarantee room for the widest value before giving space to labels.
                max_lbl = max(60, avail - val_w)
                col0 = min(lbl_w, max_lbl)
                # Sync the header geometry to the live viewport before sizing
                # columns so the stretched column 1 reflects `avail - col0`
                # immediately (not the stale pre-resize width).
                table.updateGeometries()
            table.setColumnWidth(0, col0)

            # Recompute row heights for the live column widths: 1 line when wide,
            # wrapping onto extra lines (instead of ellipsizing) when narrow.
            # sizeHintForRow uses Qt's own delegate wrapping and style margins.
            line_h = fm.height() + PANEL_ROW_PAD
            total_h = 0
            for r in range(table.rowCount()):
                row_h = max(line_h, table.sizeHintForRow(r)) if live else line_h
                table.setRowHeight(r, row_h)
                total_h += row_h
            new_h = max(line_h, total_h) + 2 * table.frameWidth() + 2
            if new_h != table.height():
                table.setFixedHeight(new_h)
                table.updateGeometry()

        table._fit_columns = fit_columns

        def content_height() -> int:
            """The height every row needs, so the table never scrolls itself."""
            line_h = table.fontMetrics().height() + PANEL_ROW_PAD
            total = sum(table.rowHeight(r) for r in range(table.rowCount()))
            return max(line_h, total) + 2 * table.frameWidth() + 2

        table._content_height = content_height
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        return table

    def _blocks(self, result: SolveResult
                ) -> list[tuple[str, list[tuple[str, str, str | None]]]]:
        """The registry groups a result has values for, each with its label and value."""
        blocks: list[tuple[str, list[tuple[str, str, str | None]]]] = []
        for group in outputs.groups():
            entries = [o for o in outputs.in_group(group)
                       if o.name not in SUMMARY_NAMES and outputs.shown(o, result)]
            if not entries:
                continue
            rows = []
            for output in entries:
                detail = output.detail(result) if output.detail is not None else None
                rows.append((gui_format.output_label(output, result),
                             gui_format.format_output(output, output.derive(result), result),
                             gui_format.unit_text(detail) if detail else None))
            blocks.append((outputs.group_title(group), rows))
        return blocks

    def _pairs_for(self, result: SolveResult) -> list[tuple[str, str, str]]:
        return [(group, label, shown)
                for group, rows in self._blocks(result) for label, shown, _detail in rows]

    def _build_panel(self, result: SolveResult) -> None:
        """Fill the two results columns from the registry, grouped, em dash for a
        missing value. Groups go down the left column, then down the right, so the
        reader never scans a wide gap to pair a label with its number."""
        blocks = self._blocks(result)
        # Balance by row count, not group count: one tall group must not push its
        # column past the bottom while the other column has room to spare.
        columns = self._balanced_columns(blocks)
        for table, column in zip(self.panel_tables, columns + [[]] * PANEL_COLUMNS):
            self._fill_table(table, column)
            table.setVisible(bool(column))
        self.panel_scroll.setVisible(any(columns))
        self._panel_pairs = self._pairs_for(result)
        self.summary_metrics.set_rows(self._summary_rows(result))
        self.summary_metrics.setVisible(True)
        self.panel.adjustSize()
        self._fit_panel_tables()
        QTimer.singleShot(0, self._fit_panel_tables)

    def _fit_panel_tables(self) -> None:
        for table in self.panel_tables:
            if table.isVisible():
                table._fit_columns()

    @staticmethod
    def _balanced_columns(blocks: list) -> list[list]:
        """Split consecutive groups into PANEL_COLUMNS columns with similar row counts,
        keeping each group whole and in registry order."""
        def height(chunk) -> int:
            return sum(1 + len(rows) for _heading, rows in chunk)

        best, best_cost = [blocks] + [[]] * (PANEL_COLUMNS - 1), None
        for cut in range(1, len(blocks)):
            candidate = [blocks[:cut], blocks[cut:]]
            candidate += [[]] * (PANEL_COLUMNS - len(candidate))
            counts = [height(c) for c in candidate]
            cost = max(counts) - min(counts)
            if best_cost is None or cost < best_cost:
                best, best_cost = candidate, cost
        return best

    def _fill_table(self, table: QTableWidget, blocks: list[tuple[str, list]]) -> None:
        rows = sum(1 + len(entries) for _heading, entries in blocks)
        table.clearSpans()
        table.clearContents()
        table.setRowCount(max(rows, 1))
        # Use the paired foreground and background roles for the table bands.
        palette = table.palette()
        heading_fill = palette.color(QPalette.ColorRole.Button)
        heading_colour = QColor(current_theme().heading)
        label_colour = palette.color(QPalette.ColorRole.PlaceholderText)
        text = palette.color(QPalette.ColorRole.Text)
        surface = palette.color(QPalette.ColorRole.Base)
        if label_colour.alpha() == 0 or abs(label_colour.lightness() - surface.lightness()) < 85:
            label_colour = text
        r = 0
        for heading, entries in blocks:
            head = QTableWidgetItem(heading)
            font = head.font()
            font.setBold(True)
            head.setFont(font)
            head.setBackground(heading_fill)
            head.setForeground(heading_colour)
            head.setFlags(Qt.ItemFlag.ItemIsEnabled)
            head.setToolTip(heading)
            table.setItem(r, 0, head)
            table.setSpan(r, 0, 1, 2)
            r += 1
            for label, shown, detail in entries:
                name = QTableWidgetItem(label)
                name.setFlags(Qt.ItemFlag.ItemIsEnabled)
                name.setForeground(label_colour)
                name.setToolTip(label.strip())
                amount = QTableWidgetItem(shown)
                amount.setFlags(Qt.ItemFlag.ItemIsEnabled)
                amount.setForeground(text)
                amount.setTextAlignment(Qt.AlignmentFlag.AlignLeft
                                        | Qt.AlignmentFlag.AlignVCenter)
                amount.setToolTip(f"{shown}\n\n{detail}" if detail else shown)
                table.setItem(r, 0, name)
                table.setItem(r, 1, amount)
                r += 1
        while r < table.rowCount():  # blank filler keeps both columns the same height
            for c in (0, 1):
                item = QTableWidgetItem("")
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                table.setItem(r, c, item)
            r += 1
        table._fit_columns()

    def _draw_waveform(self, result: SolveResult, tech) -> None:
        """Both decks against time in ns: node A's ramp, node B's arrival, the delay
        bracket between the two threshold crossings, and the levels they are read at.

        Every level and every crossing comes from the result's own data and from the
        deck's own definitions, so this plot and the schematic describe one design."""
        self._wave_state = ("result", (result, tech))
        self.wave_hover.clear(redraw=False)
        self.wave_axes, self.side_axes, _has_data = draw_solve_waveform(
            self.wave_figure, result, tech, current_theme().plot)
        self.wave_hover.arm()
        self._apply_wave_layout()

    def _copy_text(self) -> None:
        """The current result's text rendering, from the snapshot that produced it."""
        if self._accepted is None or self._accepted_request is None:
            return
        QGuiApplication.clipboard().setText(
            self._text_for(self._accepted_request, self._accepted))

    def _copy_json(self) -> None:
        """The current result's JSON. Only a current result is eligible."""
        if self._accepted is None or self._accepted_request is None:
            return
        QGuiApplication.clipboard().setText(
            json.dumps(self._accepted.to_json(), indent=2, sort_keys=True))

    def _forget_netlist(self, window: NetlistWindow) -> None:
        if window in self.netlist_windows:
            self.netlist_windows.remove(window)

    def _view_netlist(self) -> None:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            built_tuple = self._build_accepted_decks()
        except Exception as exc:  # noqa: BLE001 - any rebuild failure is reported
            self._set_status(f"cannot rebuild the netlist: {exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        if built_tuple is None:
            return
        result, request, built = built_tuple
        window = NetlistWindow(result, request.route, built, self)
        self.netlist_windows.append(window)
        window.destroyed.connect(
            lambda *_args, made=window: self._forget_netlist(made))
        window.show()

    def _make_save_export_dialog(
        self,
        title: str,
        default: str,
        filters: str,
        *,
        checkbox_label: str,
        checkbox_tooltip: str,
        checked: bool,
        default_suffix: str | None = None,
    ) -> tuple[QFileDialog, QCheckBox]:
        """Build a non-native Save As dialog with an auto-open checkbox at the bottom."""
        dialog = QFileDialog(self, title, "", filters)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile)
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        if default_suffix:
            dialog.setDefaultSuffix(default_suffix)
        dialog.selectFile(default)
        open_check = QCheckBox(checkbox_label, dialog)
        open_check.setChecked(checked)
        open_check.setToolTip(checkbox_tooltip)
        layout = dialog.layout()
        if isinstance(layout, QGridLayout):
            layout.addWidget(open_check, layout.rowCount(), 0, 1, layout.columnCount())
        elif layout is not None:
            layout.addWidget(open_check)
        return dialog, open_check

    def _make_export_schematic_dialog(self, default: str) -> tuple[QFileDialog, QCheckBox]:
        """Build the Export schematic dialog with an enabled-by-default auto-open checkbox."""
        filters = (
            "SVG — dark theme (*.svg);;"
            "SVG — light theme (*.svg);;"
            "PNG — dark theme (*.png);;"
            "PNG — light theme (*.png)"
        )
        return self._make_save_export_dialog(
            "Export schematic", default, filters,
            checkbox_label="Open after saving",
            checkbox_tooltip="Launch the exported schematic in the desktop default viewer.",
            checked=self._open_schematic_after_save,
        )

    def _ask_schematic_export(self, default: str) -> tuple[str, str, bool]:
        """Show the Export schematic dialog; returns `(path, selected_filter, open_after)`."""
        dialog, open_check = self._make_export_schematic_dialog(default)
        if dialog.exec() != QFileDialog.DialogCode.Accepted:
            return "", "", open_check.isChecked()
        selected_files = dialog.selectedFiles()
        chosen = selected_files[0] if selected_files else ""
        return chosen, dialog.selectedNameFilter(), open_check.isChecked()

    def _open_schematic_dialog(self) -> None:
        data = self.diagram.data
        if data is None:
            return
        if self._schematic_dialog is not None:
            self._schematic_dialog.raise_()
            self._schematic_dialog.activateWindow()
            return
        dialog = SchematicDialog(
            data,
            state=self.diagram.state,
            selected_stage=self.diagram.selected_stage,
            parent=self,
        )
        dialog.diagram.stage_selected.connect(self.diagram.select_stage)
        self.diagram.stage_selected.connect(dialog.diagram.select_stage)

        def _on_destroyed(_obj=None) -> None:
            try:
                self.diagram.stage_selected.disconnect(dialog.diagram.select_stage)
            except (TypeError, RuntimeError):
                pass
            if self._schematic_dialog is dialog:
                self._schematic_dialog = None

        dialog.destroyed.connect(_on_destroyed)
        self._schematic_dialog = dialog
        dialog.show()

    def export_schematic_to(self, path: Path | str, *, theme_mode: str | None = None) -> None:
        """Export the current schematic to `path` (SVG or PNG)."""
        self.diagram.export_schematic(path, theme_mode=theme_mode)

    def _export_schematic_dialog(self) -> None:
        data = self.diagram.data
        if data is None:
            return
        shown = self._drawn_diagram
        if shown is not None:
            r = shown.route
            default = f"{r.layer}_{r.family}{r.drive}_L{r.length_um:g}_N{data.n_stages}_schematic.svg"
        else:
            default = "schematic.svg"
        path, selected, open_after = self._ask_schematic_export(default)
        if not path:
            return
        self._open_schematic_after_save = open_after
        dest = Path(path)
        if not dest.suffix:
            dest = dest.with_suffix(".png" if "PNG" in selected else ".svg")
        theme_mode = "light" if "light" in selected.lower() else "dark"
        try:
            self.export_schematic_to(dest, theme_mode=theme_mode)
        except (OSError, ValueError) as exc:
            self._set_status(str(exc))
            return
        resolved = dest.resolve()
        opened_note = ""
        if open_after and not open_with_desktop_handler(resolved):
            opened_note = " (could not launch viewer)"
        self._set_status(
            f'Exported <a href="{resolved.as_uri()}">{html.escape(str(resolved))}</a>{opened_note}',
            rich=True,
        )

    def export_report_to(self, path: Path | str, *, theme_mode: str = "dark") -> Path:
        """Export the current Solve result as a self-contained HTML report."""
        result = self._accepted
        request = self._accepted_request
        if result is None or request is None:
            raise ValueError("no current solve result to export")
        tech = self._accepted_tech or self.tech
        selected_stage = (self.diagram.selected_stage
                          if self.diagram.data is not None else None)
        return export_solve_report(
            path, tech, result,
            max_tran_ns=request.max_tran_ns,
            sigma=result.sigma_multiplier,
            selected_stage=selected_stage,
            theme_mode=theme_mode,
            font=self.diagram.font(),
        )

    def _make_export_report_dialog(self, default: str) -> tuple[QFileDialog, QCheckBox]:
        """Build the Save As HTML dialog with an enabled-by-default browser-launch checkbox."""
        filters = (
            "HTML report — dark theme (*.html);;"
            "HTML report — light theme (*.html)"
        )
        return self._make_save_export_dialog(
            "Export HTML report", default, filters,
            checkbox_label="Open in browser after saving",
            checkbox_tooltip="Launch the saved HTML report in the desktop default web browser.",
            checked=self._open_report_in_browser,
            default_suffix="html",
        )

    def _ask_report_export(self, default: str) -> tuple[str, str, bool]:
        """Show the Save As HTML dialog; returns `(path, selected_filter, open_in_browser)`."""
        dialog, open_check = self._make_export_report_dialog(default)
        if dialog.exec() != QFileDialog.DialogCode.Accepted:
            return "", "", open_check.isChecked()
        selected_files = dialog.selectedFiles()
        chosen = selected_files[0] if selected_files else ""
        return chosen, dialog.selectedNameFilter(), open_check.isChecked()

    def _export_report_dialog(self) -> None:
        result = self._accepted
        request = self._accepted_request
        if result is None or request is None:
            return
        default = default_report_filename(result)
        path, selected, open_after = self._ask_report_export(default)
        if not path:
            return
        self._open_report_in_browser = open_after
        dest = Path(path)
        if not dest.suffix:
            dest = dest.with_suffix(".html")
        theme_mode = "light" if "light" in selected.lower() else "dark"
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            written = self.export_report_to(dest, theme_mode=theme_mode)
        except Exception as exc:  # noqa: BLE001 - report any export failure in status bar
            self._set_status(f"cannot export report: {exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        resolved = written.resolve()
        opened_note = ""
        if open_after and not open_in_desktop_browser(resolved):
            opened_note = " (could not launch browser)"
        self._set_status(
            f'Exported <a href="{resolved.as_uri()}">{html.escape(str(resolved))}</a>{opened_note}',
            rich=True,
        )

    def _busy_for_reload(self) -> bool:
        """Anything a reload would stop: a running job, a live worker, a preview."""
        return (self.jobs.busy
                or any(w.isRunning() for w in self._workers)
                or self.sweep_tab.preview_busy)

    def _confirm_busy_for_reload(self) -> bool:
        """Ask before stopping running work; a plain reload needs no question."""
        if not self._busy_for_reload():
            return True
        answer = QMessageBox.question(
            self, "Reload config",
            "Reloading stops the running jobs. Reload anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Yes and not self._closing

    def _on_reload(self) -> None:
        """File > Reload config: re-read through the session, on a worker thread.

        While anything runs, ask first; the swap itself closes this window,
        so the yes path cancels through the same close path as Quit. A load
        failure leaves this window exactly as it was.
        """
        if self.session is None or self._reload_worker is not None:
            return
        if not self._confirm_busy_for_reload():
            return
        self._start_reload()

    def _start_reload(self) -> None:
        """Start the reload worker; the caller has checked and prompted already."""
        if self.session is None or self._reload_worker is not None:
            return
        self._reload_action.setEnabled(False)
        self._reload_config_notice = config_update.config_notice_gui(
            self.session.config_path)
        self._set_status("Reloading config…")
        # The load panel rides as an overlay on the central area until the
        # swap (or the error box); the worker thread stays unowned by it.
        panel = LoadProgressPanel(self.centralWidget())
        panel.set_heading(f"Loading {self.session.config_path.name}…")
        progress = QtLoadProgress()
        progress.phase_changed.connect(panel.on_phase)
        progress.liberty_listed.connect(panel.on_liberty_started)
        progress.file_begun.connect(panel.on_file_started)
        progress.file_progressed.connect(panel.on_file_progress)
        progress.file_ended.connect(panel.on_file_done)
        self._reload_panel = panel
        self._reload_progress = progress
        self._position_reload_panel()
        panel.show()
        panel.raise_()
        self._reload_cancel = CancelToken()
        worker = LoadWorker(self.session, progress, cancel=self._reload_cancel)
        worker.done.connect(self._on_reload_done)
        worker.failed.connect(self._on_reload_failed)
        worker.finished.connect(self._on_reload_finished)
        self._reload_worker = worker
        worker.start()

    def _position_reload_panel(self) -> None:
        panel = self._reload_panel
        central = self.centralWidget()
        if panel is None or central is None:
            return
        panel.adjustSize()
        size = panel.size()
        panel.move((central.width() - size.width()) // 2,
                   (central.height() - size.height()) // 2)

    def _clear_reload_panel(self) -> None:
        panel, self._reload_panel = self._reload_panel, None
        self._reload_progress = None
        if panel is not None:
            panel.deleteLater()

    def _on_reload_done(self, loaded) -> None:
        # Only store the outcome: the swap waits for `finished`, when the
        # load thread has returned and this window may safely drop it.
        self._reload_loaded = loaded

    def _on_reload_failed(self, error) -> None:
        self._reload_error = error

    def _reload_failed(self, error) -> None:
        if self._closing:
            return
        message = f"Reloading the config failed:\n{error}"
        if isinstance(error, ConfigError) and self.session is not None:
            hint = config_update.config_hint(self.session.config_path)
            message = "\n".join(filter(None, (message, hint)))
        QMessageBox.warning(self, "Reload config", message)
        self._reload_action.setEnabled(True)
        text, rich = self._status()
        self._set_status(text, rich)

    def _on_reload_finished(self) -> None:
        worker, self._reload_worker = self._reload_worker, None
        if worker is not None:
            worker.wait()  # finished is queued before the thread stops running
        cancel, self._reload_cancel = self._reload_cancel, None
        self._clear_reload_panel()
        if cancel is not None and cancel.cancelled:
            # Cancelled (the window is closing): never swap in its result.
            self._reload_loaded = None
            self._reload_error = None
            self._reload_config_notice = None
            return
        if self._closing or self.session is None:
            return  # the user quit while the config loaded; stay closed
        if self._reload_error is not None:
            error, self._reload_error = self._reload_error, None
            self._reload_config_notice = None
            self._reload_failed(error)
        elif self._reload_loaded is not None:
            loaded, self._reload_loaded = self._reload_loaded, None
            try:
                new = self.session.reload(self, loaded)
            except Exception as error:  # noqa: BLE001 - any failure keeps this window
                self._reload_config_notice = None
                self._reload_failed(error)
            else:
                if self._reload_config_notice:
                    new.show_config_notice(self._reload_config_notice)
                    self._reload_config_notice = None

    def closeEvent(self, event: QCloseEvent) -> None:
        # _drain turns the event loop, which can deliver another close (the
        # X again, File > Quit, the retry timer): that one must not tear the
        # window down under the first.
        if self._close_draining:
            event.ignore()
            return
        self._close_draining = True
        try:
            self._close(event)
        finally:
            self._close_draining = False

    def _close(self, event: QCloseEvent) -> None:
        self._closing = True
        self._pilot_timer.stop()
        self._timer.stop()
        self._state_save_timer.stop()
        self.jobs.close()  # cancels every job and refuses new ones
        for worker in list(self._workers):
            worker.token.cancel()
        pending: list[QThread] = list(self._workers)
        pending.extend(self.sweep_tab.stop_previews())
        for job in self.jobs.jobs():
            if job.worker is not None and job.worker not in pending:
                pending.append(job.worker)
        reload_worker = self._reload_worker
        if reload_worker is not None:
            if self._reload_cancel is not None:
                self._reload_cancel.cancel()
            if reload_worker.isRunning() and reload_worker not in pending:
                pending.append(reload_worker)
        if not self._drain(pending):
            event.ignore()
            if reload_worker is not None and reload_worker.isRunning():
                try:
                    reload_worker.finished.connect(
                        self._try_finish_close,
                        type=Qt.ConnectionType.UniqueConnection)
                except TypeError:
                    pass  # already connected by an earlier close retry
            QTimer.singleShot(100, self.close)
            return
        for window in list(self.netlist_windows):
            window.close()
        for aux in (self._log_viewer, self._config_dialog, self._accurate_window):
            if aux is not None:
                aux.close()
        self.save_session_state()
        super().closeEvent(event)
        if self.session is not None and getattr(self.session, "window", None) is self:
            self.session.close()

    def _try_finish_close(self) -> None:
        """A deferred close lands once the reload worker has finished."""
        if not self._closing:
            return
        if self._reload_worker is not None and self._reload_worker.isRunning():
            return
        self.close()

    def _drain(self, workers: list[QThread]) -> bool:
        """Keep the event loop turning until every cancelled worker has exited.

        A deck or an extraction can take seconds to die, so blocking here would freeze
        the window; the close completes once the workers are gone.
        """
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT_S
        while time.monotonic() < deadline:
            if not self.jobs.busy and not any(w.isRunning() for w in workers):
                return True
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
            time.sleep(0.005)
        return False

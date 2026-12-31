"""The GUI session: one launch's paths, its Liberty cache, and its window.

File > Reload config is a restart inside the session: the config and any
study files given at launch are re-read from disk, unchanged Liberty files
are not re-parsed, and the window is rebuilt exactly as at startup. Typed
inputs in the old window are not carried over; geometry, maximized state
and the current tab are.
"""

import html
from collections.abc import Sequence
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, Qt, QThread, pyqtSignal

from longhaul import config_update
from longhaul.cache import run_settings
from longhaul.cache_from import attach, resolve_cache_from
from longhaul.config import DEFAULT_GUI_THEME, load_config, read_gui_theme
from longhaul.errors import Cancelled, ConfigError, PlanError, RouteError
from longhaul.liberty import LibertyCache
from longhaul.load_progress import LoadProgress
from longhaul.logging_setup import attach_file_log, logger
from longhaul.ngspice import CancelToken
from longhaul.optimize_spec import Problem, load_problem
from longhaul.run_dir import (
    RunPaths,
    create_run_paths,
    current_run_paths,
    set_run_paths,
)
from longhaul.solve_file import SolveFile, load_solve
from longhaul.sweep_spec import SweepSpec, load_sweep
from longhaul.tech import Tech, load_tech


def study_log_dir(tech) -> Path:
    """Best-effort logs directory for one loaded or fake Tech."""
    logs_dir = getattr(tech, "logs_dir", None)
    if logs_dir is not None:
        return Path(logs_dir)
    cache_dir = getattr(tech, "cache_dir", None)
    if cache_dir is not None:
        return Path(cache_dir) / "logs"
    return current_run_paths().logs_dir


def format_log_link(path: Path) -> str:
    """Clickable HTML file:// link for one study or session log."""
    return f'log: <a href="{path.resolve().as_uri()}">{html.escape(str(path))}</a>'

Loaded = tuple[Tech, "SolveFile | None", "SweepSpec | None", "Problem | None"]


class GuiSession:
    """Owns one GUI launch: config/study paths, the Liberty cache, the window."""

    def __init__(self, config_path, solve_path=None, sweep_path=None, opt_path=None,
                 liberty_cache: LibertyCache | None = None,
                 root: Path | str | None = None,
                 run: RunPaths | None = None,
                 log_path: Path | None = None,
                 resume_state: dict | None = None,
                 cache_from: Sequence[str] = (),
                 theme: str | None = None) -> None:
        self.config_path = Path(config_path)
        self.theme_override = theme
        self._theme_pending: str | None = None
        self.solve_path = Path(solve_path) if solve_path is not None else None
        self.sweep_path = Path(sweep_path) if sweep_path is not None else None
        self.opt_path = Path(opt_path) if opt_path is not None else None
        self._resume_state: dict | None = resume_state
        patterns = tuple(cache_from)
        if not patterns and isinstance(resume_state, dict):
            stored = resume_state.get("cache_from")
            if isinstance(stored, (list, tuple)):
                patterns = tuple(p for p in stored if isinstance(p, str))
        self.cache_from = patterns
        self.cache_from_report = None
        self.on_cache_from_report = None
        self._resume_window_layout: dict | None = None
        self.liberty_cache = liberty_cache if liberty_cache is not None else LibertyCache()
        self._closing = False
        self.pilot_pool = None
        if run is not None:
            self.run = run
            set_run_paths(run)
        else:
            self.run = create_run_paths(root=root)
        if log_path is not None:
            # The CLI already configured this file handler in main(); attaching
            # a second one would duplicate every record.
            self.log_path = Path(log_path)
            self._detach_log = None
        else:
            self.log_path = self.run.logs_dir / "gui.log"
            _handler, self._detach_log = attach_file_log(self.log_path, scoped=False)
        self.run.configure_matplotlib_env()
        self.window = None
        # Replaced windows, held until Qt destroys them: a retired window's
        # threads may outlive its close, and destroying a running QThread
        # aborts the process, so the session keeps the last reference until
        # the accepted close (after the drain) lets Qt delete it.
        self._retired = []
        # Launch state, held from start() until the load thread finishes.
        self._loading_window = None
        self._window_kwargs: dict = {}
        self._load_worker = None
        self._load_progress = None
        self._cancel_token: CancelToken | None = None
        self._loaded: Loaded | None = None
        self._load_error: Exception | None = None
        self.startup_error: str | None = None
        self._start_config_notice: str | None = None

    def _detach_log_now(self) -> None:
        detach, self._detach_log = self._detach_log, None
        if detach is not None:
            detach()

    def _retired_destroyed(self, window) -> None:
        if window in self._retired:
            self._retired.remove(window)
        if self._closing and not self._retired:
            self._detach_log_now()

    def _close_pilot_pool(self) -> None:
        pool, self.pilot_pool = self.pilot_pool, None
        if pool is not None:
            try:
                pool.close()
            except Exception as error:  # noqa: BLE001 - shutdown must finish
                logger("gui").warning("closing the LSF pilot pool failed: %s", error)

    def _prepare_pilot_pool(self) -> None:
        """Start a pilot pool as soon as the config names an enabled LSF table.

        The quick config parse happens before load_tech so pilot submissions
        run in the background while Liberty and wire setup load.
        """
        try:
            cfg = load_config(self.config_path)
        except Exception:  # noqa: BLE001 - load_tech will report the real error
            return
        settings = getattr(cfg, "execution_lsf", None)
        if settings is None or not settings.enabled or settings.pilot_idle_min <= 0:
            self._close_pilot_pool()
            return
        pool = self.pilot_pool
        if (pool is not None and not getattr(pool, "closed", False)
                and getattr(pool, "settings", None) == settings
                and Path(getattr(pool, "farm_dir", "")) == Path(self.run.farm_dir)):
            pool.ensure_started()
            return
        self._close_pilot_pool()
        from longhaul.pilot import PilotPool

        pool = PilotPool(settings, self.run.farm_dir)
        pool.start()
        self.pilot_pool = pool

    def close(self) -> None:
        """Detach and close the session-owned log handler, if any.

        While a replaced window is still draining in `_retired`, detaching
        is deferred until Qt destroys it: its threads may still log, and
        closing their handler under them loses (or races) that record.
        """
        self._close_pilot_pool()
        if self._cancel_token is not None:
            self._cancel_token.cancel()
        worker = self._load_worker
        if worker is not None and worker.isRunning() and not worker.wait(5000):
            # The cancel has fired; a long Liberty parse unwinds at its next
            # check. Dropping a running QThread aborts the process, so wait.
            logger("gui").info("waiting for the technology load to stop")
            worker.wait()
        if self._retired:
            self._closing = True
            return
        self._detach_log_now()

    def request_close(self) -> None:
        """Initiate the same clean shutdown as closing the active GUI window."""
        from PyQt6.QtWidgets import QApplication

        modal = QApplication.activeModalWidget()
        if modal is not None:
            modal.close()
        if self.window is not None and self.window.isVisible():
            self.window.close()
            return
        if self._loading_window is not None and self._loading_window.isVisible():
            if self._load_worker is not None and self._cancel_token is not None:
                self._loading_window.cancel_button.setEnabled(False)
                self._loading_window.cancel_button.setText("Cancelling…")
                self._cancel_token.cancel()
                return
            self._loading_window.close_finished()
        if self._cancel_token is not None:
            self._cancel_token.cancel()
        app = QCoreApplication.instance()
        if app is not None:
            app.quit()

    def load(self, progress: LoadProgress | None = None,
             cancel: CancelToken | None = None) -> Loaded:
        """Re-read the study files, then the config and everything it names.

        The study files first, as at startup: a bad one needs no technology
        load to be refused. Runs on a worker thread during a reload.
        """
        solve_file = load_solve(self.solve_path) if self.solve_path is not None else None
        sweep = load_sweep(self.sweep_path) if self.sweep_path is not None else None
        problem = load_problem(self.opt_path) if self.opt_path is not None else None
        self._prepare_pilot_pool()
        tech = load_tech(self.config_path, cache_dir=self.run.cache_dir,
                         liberty_cache=self.liberty_cache,
                         progress=progress, cancel=cancel, run=self.run)
        if self.pilot_pool is not None:
            try:
                tech.pilot_pool = self.pilot_pool
            except Exception as error:  # noqa: BLE001 - stand-in tech may refuse it
                logger("gui").debug("could not attach pilot pool to tech: %s", error)
        if self.cache_from:
            report = resolve_cache_from(
                self.cache_from, run_settings(tech),
                own_run_dir=self.run.run_dir)
            attach(tech, report)
            self.cache_from_report = report
            log = logger("gui")
            log.info(report.summary())
            log.debug(report.details())
            warning = report.warning()
            if warning is not None:
                log.warning(warning)
            if self.on_cache_from_report is not None:
                self.on_cache_from_report(report)
        else:
            self.cache_from_report = None
        return tech, solve_file, sweep, problem

    def _apply_theme(self, name: str | None) -> None:
        """Install the chosen theme when it differs from the active one."""
        from PyQt6.QtWidgets import QApplication

        from longhaul.gui.theme import THEMES, current_theme, install_theme

        themed = name if isinstance(name, str) and name in THEMES else DEFAULT_GUI_THEME
        app = QApplication.instance()
        if isinstance(app, QApplication) and current_theme().name != themed:
            install_theme(app, themed)

    def open_window(self, loaded: Loaded | None = None, **window_kwargs):
        """Build the window for `loaded` (loading first when not given), preload it."""
        from longhaul.gui.main_window import MainWindow

        if window_kwargs:
            self._window_kwargs = dict(window_kwargs)
        else:
            window_kwargs = dict(self._window_kwargs)
        notice = None
        if loaded is None:
            notice = config_update.config_notice_gui(self.config_path)
            tech, solve_file, sweep, problem = self.load()
        else:
            tech, solve_file, sweep, problem = loaded
            notice = self._start_config_notice
            self._start_config_notice = None
        chosen = (self._theme_pending or self.theme_override
                  or getattr(tech.cfg, "theme", DEFAULT_GUI_THEME))
        self._apply_theme(chosen)
        window = MainWindow(tech, session=self, **window_kwargs)
        self._theme_pending = None
        if self._resume_state is not None:
            snapshot, self._resume_state = self._resume_state, None
            window.restore_state(snapshot)
            win_layout = snapshot.get("window")
            self._resume_window_layout = win_layout if isinstance(win_layout, dict) else None
        else:
            window.preload(solve=solve_file, sweep=sweep, problem=problem,
                           solve_path=self.solve_path, sweep_path=self.sweep_path,
                           problem_path=self.opt_path)
        if notice:
            window.show_config_notice(notice)
        self.window = window
        # Write an initial checkpoint so a crash or LSF kill before clean
        # shutdown still leaves a resumable run directory.
        window.save_session_state()
        return window

    def reload(self, window, loaded: Loaded | None = None):
        """Swap `window` for a freshly built one: show the new, then close the old.

        Geometry, maximized state and the current tab carry over; the old
        window's close path cancels any running jobs.
        """
        new = self.open_window(loaded, **self._window_kwargs)
        new.setGeometry(window.geometry())
        new.main_tabs.setCurrentIndex(window.main_tabs.currentIndex())
        if window.isMaximized():
            new.showMaximized()
        else:
            new.show()
        # Qt deletes the old window only once its close is accepted, which
        # is after closeEvent's drain has waited its threads out; the
        # session holds it in _retired until then.
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._retired.append(window)
        window.destroyed.connect(lambda *_a, w=window: self._retired_destroyed(w))
        window.close()
        return new


    def start(self, **window_kwargs) -> None:
        """Launch: show the loading window now, load on a thread, swap on success.

        The main window takes the loading window's geometry and maximized
        state. On failure the loading window closes, the startup error box
        shows, and the application exits with code 1 (`startup_error`
        records the message for the caller's exit path). Cancelling (the
        button or closing the window) exits quietly with code 130.
        """
        from longhaul.gui.loading import LoadingWindow, QtLoadProgress

        self._apply_theme(self.theme_override or read_gui_theme(self.config_path))
        self._start_config_notice = config_update.config_notice_gui(self.config_path)
        token = CancelToken()
        progress = QtLoadProgress()
        loading = LoadingWindow(f"Long-haul delay · {self.config_path.stem}")
        loading.panel.set_heading(f"Loading {self.config_path.name}…")
        progress.phase_changed.connect(loading.panel.on_phase)
        progress.liberty_listed.connect(loading.panel.on_liberty_started)
        progress.file_begun.connect(loading.panel.on_file_started)
        progress.file_progressed.connect(loading.panel.on_file_progress)
        progress.file_ended.connect(loading.panel.on_file_done)
        loading.cancel_requested.connect(token.cancel)
        self._loading_window = loading
        self._window_kwargs = window_kwargs
        self._load_progress = progress
        self._cancel_token = token
        worker = LoadWorker(self, progress, token)
        self._load_worker = worker
        worker.done.connect(self._on_start_done)
        worker.failed.connect(self._on_start_failed)
        worker.finished.connect(self._on_start_finished)
        loading.show()
        worker.start()

    def _on_start_done(self, loaded) -> None:
        self._loaded = loaded

    def _on_start_failed(self, error) -> None:
        self._load_error = error

    def _on_start_finished(self) -> None:
        loading = self._loading_window
        # `finished` is queued before the thread stops running: wait for it
        # before dropping the last reference, or Qt aborts the process.
        worker, self._load_worker = self._load_worker, None
        if worker is not None:
            worker.wait()
        self._loading_window = None
        self._load_progress = None
        self._cancel_token = None
        if self._load_error is not None:
            error, self._load_error = self._load_error, None
            if isinstance(error, Cancelled):
                if loading is not None:
                    loading.close_finished()
                app = QCoreApplication.instance()
                if app is not None:
                    app.exit(130)
                return
            self._fail_start(error, loading)
            return
        if self._loaded is not None:
            loaded, self._loaded = self._loaded, None
            try:
                window = self.open_window(loaded, **self._window_kwargs)
            except (ConfigError, PlanError, RouteError) as error:
                # A study file the tech refuses fails the window build, not
                # the load: show it as the startup error, as before.
                self._fail_start(error, loading)
                return
            assert loading is not None
            layout = self._resume_window_layout
            self._resume_window_layout = None
            geom = layout.get("geometry") if isinstance(layout, dict) else None
            if (isinstance(geom, list) and len(geom) == 4
                    and all(isinstance(v, int) for v in geom)
                    and geom[2] > 0 and geom[3] > 0):
                window.setGeometry(geom[0], geom[1], geom[2], geom[3])
                if isinstance(layout, dict) and layout.get("maximized"):
                    window.showMaximized()
                else:
                    window.show()
            else:
                window.setGeometry(loading.geometry())
                if loading.isMaximized():
                    window.showMaximized()
                else:
                    window.show()
            loading.close_finished()

    def _fail_start(self, error, loading) -> None:
        self.startup_error = str(error)
        if isinstance(error, ConfigError):
            hint = config_update.config_hint(self.config_path)
            self.startup_error = "\n".join(filter(None, (self.startup_error, hint)))
        if loading is not None:
            loading.close_finished()
        from longhaul.gui import show_startup_error

        show_startup_error(self.startup_error)
        app = QCoreApplication.instance()
        if app is not None:
            app.exit(1)


class LoadWorker(QThread):
    """`GuiSession.load()` on a thread; done carries the loaded tuple."""

    done = pyqtSignal(object)
    failed = pyqtSignal(object)

    def __init__(self, session: GuiSession,
                 progress: LoadProgress | None = None,
                 cancel: CancelToken | None = None) -> None:
        super().__init__()
        self._session = session
        self._progress = progress
        self._cancel = cancel

    def run(self) -> None:
        try:
            self.done.emit(self._session.load(self._progress, self._cancel))
        except Exception as error:  # noqa: BLE001 - any failure is shown; session kept
            logger("gui").info("startup load failed: %s", error, exc_info=True)
            self.failed.emit(error)

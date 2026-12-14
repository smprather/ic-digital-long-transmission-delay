"""The GUI session: one launch's paths, its Liberty cache, and its window.

File > Reload config is a restart inside the session: the config and any
study files given at launch are re-read from disk, unchanged Liberty files
are not re-parsed, and the window is rebuilt exactly as at startup. Typed
inputs in the old window are not carried over; geometry, maximized state
and the current tab are.
"""

from pathlib import Path

from PyQt6.QtCore import Qt, QThread, pyqtSignal

from longhaul.liberty import LibertyCache
from longhaul.optimize_spec import Problem, load_problem
from longhaul.solve_file import SolveFile, load_solve
from longhaul.sweep_spec import SweepSpec, load_sweep
from longhaul.tech import Tech, load_tech

Loaded = tuple[Tech, "SolveFile | None", "SweepSpec | None", "Problem | None"]


class GuiSession:
    """Owns one GUI launch: config/study paths, the Liberty cache, the window."""

    def __init__(self, config_path, solve_path=None, sweep_path=None, opt_path=None,
                 liberty_cache: LibertyCache | None = None) -> None:
        self.config_path = Path(config_path)
        self.solve_path = Path(solve_path) if solve_path is not None else None
        self.sweep_path = Path(sweep_path) if sweep_path is not None else None
        self.opt_path = Path(opt_path) if opt_path is not None else None
        self.liberty_cache = liberty_cache if liberty_cache is not None else LibertyCache()
        self.window = None
        # Replaced windows, held until Qt destroys them: a retired window's
        # threads may outlive its close, and destroying a running QThread
        # aborts the process, so the session keeps the last reference until
        # the accepted close (after the drain) lets Qt delete it.
        self._retired = []

    def load(self) -> Loaded:
        """Re-read the study files, then the config and everything it names.

        The study files first, as at startup: a bad one needs no technology
        load to be refused. Runs on a worker thread during a reload.
        """
        solve_file = load_solve(self.solve_path) if self.solve_path is not None else None
        sweep = load_sweep(self.sweep_path) if self.sweep_path is not None else None
        problem = load_problem(self.opt_path) if self.opt_path is not None else None
        tech = load_tech(self.config_path, liberty_cache=self.liberty_cache)
        return tech, solve_file, sweep, problem

    def open_window(self, loaded: Loaded | None = None, **window_kwargs):
        """Build the window for `loaded` (loading first when not given), preload it."""
        from longhaul.gui.main_window import MainWindow

        tech, solve_file, sweep, problem = self.load() if loaded is None else loaded
        window = MainWindow(tech, session=self, **window_kwargs)
        window.preload(solve=solve_file, sweep=sweep, problem=problem)
        self.window = window
        return window

    def reload(self, window, loaded: Loaded | None = None):
        """Swap `window` for a freshly built one: show the new, then close the old.

        Geometry, maximized state and the current tab carry over; the old
        window's close path cancels any running jobs.
        """
        new = self.open_window(loaded)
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
        window.destroyed.connect(lambda *_a, w=window: self._retired.remove(w))
        window.close()
        return new


class LoadWorker(QThread):
    """`GuiSession.load()` on a thread; done carries the loaded tuple."""

    done = pyqtSignal(object)
    failed = pyqtSignal(object)

    def __init__(self, session: GuiSession) -> None:
        super().__init__()
        self._session = session

    def run(self) -> None:
        try:
            self.done.emit(self._session.load())
        except Exception as error:  # noqa: BLE001 - any failure is shown; session kept
            self.failed.emit(error)

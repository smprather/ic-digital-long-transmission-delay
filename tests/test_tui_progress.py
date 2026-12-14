"""The CLI rich load bar: stderr only, summary line kept, silent off a terminal."""

import io
import re

from helpers import config_with, write_synthetic_lib
from rich.console import Console

from longhaul import cli
from longhaul.liberty import LibertyCache, load_libraries
from longhaul.load_progress import LibertyFile
from longhaul.tui_progress import RichLoadProgress


def _two_lib_config(tmp_path):
    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    write_synthetic_lib(libs, "beta_slow_1p08V_125C")
    return config_with(tmp_path, search_paths=[libs],
                       source_regex=r"_slow_.*\.lib$")


def _plain(text):
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


def _phases(progress, cfg, cache=None):
    progress.phase("Reading Liberty")
    load_libraries(cfg, workers=2, cache=cache, progress=progress)
    progress.phase("Building the cell catalog")
    progress.finished()


def test_summary_line_is_kept_on_the_console(tmp_path):
    out = io.StringIO()
    progress = RichLoadProgress(Console(file=out, force_terminal=True, width=120, no_color=True))
    _phases(progress, _two_lib_config(tmp_path))
    text = _plain(out.getvalue())
    assert re.search(r"loaded in [\d.]+ s: Liberty 2 files, \S+ \w+ in [\d.]+ s", text)
    assert "reused" not in text.splitlines()[-1]


def test_summary_line_counts_reused_files(tmp_path):
    cache = LibertyCache()
    cfg = _two_lib_config(tmp_path)
    load_libraries(cfg, cache=cache)
    out = io.StringIO()
    progress = RichLoadProgress(Console(file=out, force_terminal=True, width=120, no_color=True))
    _phases(progress, cfg, cache=cache)
    assert "(2 reused)" in _plain(out.getvalue())


def test_progress_within_a_file_moves_the_bar_through_the_half_way_point(tmp_path):
    out = io.StringIO()
    progress = RichLoadProgress(Console(file=out, force_terminal=True, width=120, no_color=True))
    path = tmp_path / "one.lib"
    progress.phase("Reading Liberty")
    progress.liberty_started([LibertyFile(path, 1000, False)])
    progress.liberty_file_started(path)

    # No numeric column renders the fraction, so read the rich task's total.
    def completed():
        assert progress._progress is not None
        return progress._progress.tasks[0].completed

    progress.liberty_file_progress(path, 5, 10)
    assert completed() == 500
    progress.liberty_file_progress(path, 10, 10)
    assert completed() == 1000
    progress.liberty_file_done(path)
    assert completed() == 1000  # done, not double counted
    progress.phase("Building the cell catalog")
    progress.finished()
    assert "loaded in" in _plain(out.getvalue())


def test_cli_helper_is_silent_without_a_terminal(monkeypatch):
    class NotATty:
        def isatty(self):
            return False

    monkeypatch.setattr(cli.sys, "stderr", NotATty())
    assert cli._load_progress() is None


def test_cli_helper_gives_a_bar_on_a_terminal(monkeypatch):
    class ATty:
        def isatty(self):
            return True

    monkeypatch.setattr(cli.sys, "stderr", ATty())
    assert isinstance(cli._load_progress(), RichLoadProgress)


def test_summary_line_says_one_file_in_the_singular(tmp_path):
    out = io.StringIO()
    progress = RichLoadProgress(Console(file=out, force_terminal=True, width=120, no_color=True))
    path = tmp_path / "one.lib"
    progress.phase("Reading Liberty")
    progress.liberty_started([LibertyFile(path, 1000, False)])
    progress.liberty_file_started(path)
    progress.liberty_file_done(path)
    progress.finished()
    summary = _plain(out.getvalue()).rstrip().splitlines()[-1]
    assert "Liberty 1 file," in summary and "1 files" not in summary

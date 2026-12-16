"""Startup must not emit matplotlib's constrained_layout UserWarning.

The waveform canvas lives on a hidden tab: at startup it has zero size,
and drawing it with the constrained layout engine warns that the axes
collapsed to zero. Drawing is deferred until the canvas is shown at a
positive size, then happens cleanly.
"""

import warnings
from types import SimpleNamespace

import pytest
from helpers import FakeWireRCBackend, fake_solve, keep_alive

from longhaul.gui.main_window import MainWindow


@pytest.fixture
def gui_tech(pdk):
    return SimpleNamespace(cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack,
                           pvt=pdk.pvt, th=pdk.th, workers=2,
                           wire_rc_backend=FakeWireRCBackend())


def window(qtbot, tech):
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    return w


def _constrained(caught):
    return [w for w in caught if "constrained_layout" in str(w.message)]


def _pump(qtbot, ms=50):
    qtbot.wait(ms)


def test_startup_emits_no_constrained_layout_warning(qtbot, gui_tech):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        w = window(qtbot, gui_tech)
        w.show()
        _pump(qtbot, 100)
    assert _constrained(caught) == []


def test_waveform_draws_cleanly_when_its_tab_is_shown(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.show()
    _pump(qtbot, 50)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        w.tabs.setCurrentWidget(w.wave_canvas)
        qtbot.waitUntil(lambda: w.wave_canvas.width() > 0
                        and w.wave_canvas.height() > 0, timeout=5000)
        qtbot.waitUntil(lambda: bool(w.wave_figure.axes), timeout=5000)
        _pump(qtbot, 100)
    assert _constrained(caught) == []
    ax = w.wave_figure.axes[0]
    texts = [text.get_text() for text in ax.texts]
    assert texts and any(
        t in {w._empty_note(), "no waveform recorded"} for t in texts
    )
    from matplotlib.layout_engine import ConstrainedLayoutEngine

    assert isinstance(w.wave_figure.get_layout_engine(), ConstrainedLayoutEngine)


def test_sweep_redraw_on_a_hidden_tab_emits_no_constrained_layout_warning(
        qtbot, gui_tech, pdk, tmp_path):
    from helpers import line_plan

    from longhaul.gui.sweep_tab import RunSnapshot
    from longhaul.sweep_spec import parse_sweep

    plan, points = line_plan(pdk, ["met", "met", "met"])
    spec = parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 3000.0}, "max_points": 3}})
    w = window(qtbot, gui_tech)
    w.show()
    _pump(qtbot, 50)
    tab = w.sweep_tab
    tab._shown = RunSnapshot(plan=plan, spec=spec, directory=tmp_path,
                             points=points, finished=True)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        tab._redraw()
        _pump(qtbot, 50)
    assert _constrained(caught) == []


def test_waveform_completed_on_another_main_tab_redraws_when_solve_returns(
        qtbot, gui_tech):
    from helpers import canned
    from matplotlib.layout_engine import ConstrainedLayoutEngine

    w = window(qtbot, gui_tech)
    w.show()
    _pump(qtbot, 50)
    w.tabs.setCurrentWidget(w.wave_canvas)  # the inner waveform tab is selected
    w.main_tabs.setCurrentIndex(1)  # ...but the Sweep main tab is in front
    _pump(qtbot, 50)

    # A solve completes while its waveform tab is hidden behind Sweep.
    result = canned(w.route(), 0.5)
    w._draw_waveform(result, gui_tech)
    assert w._wave_dirty

    w.main_tabs.setCurrentIndex(0)
    qtbot.waitUntil(
        lambda: isinstance(w.wave_figure.get_layout_engine(),
                           ConstrainedLayoutEngine)
        and not w._wave_dirty,
        timeout=5000)
    assert w._wave_state[0] == "result"


def test_blank_waveform_at_zero_size_applies_no_constrained_layout(
        qtbot, gui_tech):
    from matplotlib.layout_engine import ConstrainedLayoutEngine

    w = window(qtbot, gui_tech)
    w.show()
    _pump(qtbot, 50)
    w.wave_figure.set_layout_engine("none")
    w.wave_canvas.resize(0, 0)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        w._blank_results()
        _pump(qtbot, 100)
    assert _constrained(caught) == []
    assert not isinstance(w.wave_figure.get_layout_engine(),
                          ConstrainedLayoutEngine)


def test_sweep_paint_at_zero_size_applies_no_constrained_layout(
        qtbot, gui_tech, pdk, tmp_path):
    from helpers import line_plan
    from matplotlib.layout_engine import ConstrainedLayoutEngine

    from longhaul.gui.sweep_tab import RunSnapshot
    from longhaul.sweep_spec import parse_sweep

    plan, points = line_plan(pdk, ["met", "met", "met"])
    spec = parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 3000.0}, "max_points": 3}})
    w = window(qtbot, gui_tech)
    w.show()
    _pump(qtbot, 50)
    tab = w.sweep_tab
    tab._shown = RunSnapshot(plan=plan, spec=spec, directory=tmp_path,
                             points=points, finished=True)
    tab.refresh_plots()
    assert tab.plot_canvases
    canvas = next(iter(tab.plot_canvases.values()))
    canvas.figure.set_layout_engine("none")
    canvas.resize(0, 0)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        tab._redraw()
        _pump(qtbot, 50)
    assert _constrained(caught) == []
    assert not isinstance(canvas.figure.get_layout_engine(),
                          ConstrainedLayoutEngine)

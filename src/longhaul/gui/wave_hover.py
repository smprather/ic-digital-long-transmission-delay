"""Hover highlight for the Solve waveform: a line and its legend entry light
together, whichever of the two the pointer is over.

A full redraw renders every label again, which lags the pointer. So the parts a
hover can change (and those drawn over them) are marked animated, which leaves
them out of matplotlib's own draw; they are painted after it, over a saved copy
of the rest, and a hover repaints only them."""

from __future__ import annotations

from typing import cast

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.transforms import Bbox

from longhaul.gui.solve_waveform import legend_lines

PICK_PT = 5.0  # how near a line the pointer has to be, in points
LIT_EXTRA_PT = 1.8  # how much wider a lit line is drawn
LIT_ZORDER = 3.5  # over every trace, under the crossing and lead markers
FADED_LINE = 0.2
FADED_ENTRY = 0.4


class WaveHover:
    """What the pointer is over in one waveform figure, shown lit."""

    def __init__(self, figure: Figure) -> None:
        self.figure = figure
        self.lit: Line2D | None = None
        self._undo: list[tuple] = []  # (setter, the value it had)
        self._backdrop = None  # the canvas without the parts painted after it

    def connect(self, canvas) -> None:
        canvas.mpl_connect("draw_event", self._on_draw)
        canvas.mpl_connect("motion_notify_event",
                           lambda event: self._light(self._under(event)))
        canvas.mpl_connect("figure_leave_event", lambda _event: self.clear())

    def arm(self) -> None:
        """Call whenever the figure's lines or legend have been (re)made."""
        self._backdrop = None
        for artist in self._moving():
            artist.set_animated(True)

    def clear(self, *, redraw: bool = True) -> None:
        """Put everything back. A caller about to redraw the figure passes
        `redraw=False`."""
        self._light(None, redraw=redraw)

    def _under(self, event) -> Line2D | None:
        return self._entry_at(event) or self._line_at(event)

    def _entry_at(self, event) -> Line2D | None:
        """The line whose legend entry (sample or text) is under the pointer."""
        for line, sample, text in self._entries():
            box = Bbox.union([sample.get_window_extent(), text.get_window_extent()])
            if box.padded(2).contains(event.x, event.y):
                return line
        return None

    def _entries(self):
        """(line, its legend sample, its legend text) for each legend entry."""
        for legend in self.figure.legends:
            yield from zip(legend_lines(self.figure),
                           cast("list[Line2D]", legend.legend_handles),
                           legend.get_texts())

    def _line_at(self, event) -> Line2D | None:
        """The nearest line in reach. A trace beats the level it crosses, and of
        traces lying on each other the one drawn on top wins."""
        if event.inaxes is None:
            return None
        reach = PICK_PT * self.figure.dpi / 72
        found = []
        for order, line in enumerate(legend_lines(self.figure)):
            if line.axes is not event.inaxes:
                continue
            distance = _distance(line, event.x, event.y)
            if distance <= reach:
                found.append(((_is_level(line), int(distance), -line.get_zorder(),
                               -order), line))
        return min(found, key=lambda entry: entry[0])[1] if found else None

    def _light(self, line: Line2D | None, *, redraw: bool = True) -> None:
        if line is self.lit:
            return
        for setter, value in reversed(self._undo):
            setter(value)
        self._undo = []
        self.lit = line
        if line is not None:
            self._emphasise(line)
        if redraw:
            self._repaint()

    def _moving(self) -> list:
        """The artists painted after the backdrop, bottom first."""
        found = []
        for ax in self.figure.axes:
            found += sorted([*ax.lines, *ax.texts, *ax.artists],
                            key=lambda artist: artist.get_zorder())
        return found + list(self.figure.legends)

    def _canvas(self) -> FigureCanvasAgg:
        """The figure's canvas, which is Agg-based wherever this is connected."""
        return cast("FigureCanvasAgg", self.figure.canvas)

    def _on_draw(self, _event) -> None:
        self._backdrop = self._canvas().copy_from_bbox(self.figure.bbox)
        self._paint()

    def _paint(self) -> None:
        for artist in self._moving():
            if artist.get_animated():
                self.figure.draw_artist(artist)

    def _repaint(self) -> None:
        canvas = self._canvas()
        if self._backdrop is None:
            canvas.draw_idle()
            return
        canvas.restore_region(self._backdrop)
        self._paint()
        canvas.blit(self.figure.bbox)

    def _emphasise(self, lit: Line2D) -> None:
        """Widen `lit`, fade the lines of its own kind (traces stay as they are
        behind a lit level: they are what it is read against) and every other
        legend entry. Nothing here changes a size the layout depends on."""
        for line in legend_lines(self.figure):
            if line is lit:
                self._set(line, "linewidth", line.get_linewidth() + LIT_EXTRA_PT)
                self._set(line, "zorder", LIT_ZORDER)
            elif _is_level(line) == _is_level(lit):
                self._set(line, "alpha", FADED_LINE)
        for line, sample, text in self._entries():
            if line is lit:
                self._set(sample, "linewidth", sample.get_linewidth() + LIT_EXTRA_PT)
                text.set_bbox({"boxstyle": "round,pad=0.25", "linewidth": 0,
                               "facecolor": lit.get_color(), "alpha": 0.3})
                self._undo.append((text.set_bbox, None))
            else:
                self._set(sample, "alpha", FADED_ENTRY)
                self._set(text, "alpha", FADED_ENTRY)

    def _set(self, artist, name: str, value) -> None:
        setter = getattr(artist, f"set_{name}")
        self._undo.append((setter, getattr(artist, f"get_{name}")()))
        setter(value)


def _is_level(line: Line2D) -> bool:
    return line.get_gid() == "threshold"


def _distance(line: Line2D, x: float, y: float) -> float:
    """Pixels from (x, y) to the nearest of `line`'s segments."""
    points = line.get_transform().transform(line.get_xydata())
    start, step = points[:-1], np.diff(points, axis=0)
    point = np.array((x, y))
    length2 = (step ** 2).sum(axis=1)
    along = np.clip(((point - start) * step).sum(axis=1)
                    / np.where(length2 == 0, 1.0, length2), 0.0, 1.0)
    gap = point - start - along[:, None] * step
    return float(np.hypot(gap[:, 0], gap[:, 1]).min(initial=np.inf))

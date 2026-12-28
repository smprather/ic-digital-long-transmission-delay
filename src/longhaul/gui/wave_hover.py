"""Hover highlight for the Solve waveform: a line and its legend entry are
emboldened together, whichever of the two the pointer is over. Nothing else
changes: restyling the rest flickers as the pointer moves.

A full redraw renders every label again, which lags the pointer. So the parts a
hover can change (and those drawn over them) are marked animated, which leaves
them out of matplotlib's own draw. The unlit frame is saved once per draw, and
each hovered line's rendered frame is cached on first visit; a first hover
repaints only the lit line, what sits above it, and its legend entry (instead
of the whole legend and every annotation), and repeat hovers only blit."""

from __future__ import annotations

from typing import cast

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.text import Text
from matplotlib.transforms import Bbox

from longhaul.gui.solve_waveform import legend_lines

PICK_PT = 5.0  # how near a line the pointer has to be, in points
LIT_EXTRA_PT = 1.8  # how much wider a lit line is drawn
LIT_ZORDER = 3.5  # over every trace, under the crossing and lead markers


class WaveHover:
    """What the pointer is over in one waveform figure, shown lit."""

    def __init__(self, figure: Figure) -> None:
        self.figure = figure
        self.lit: Line2D | None = None
        self._undo: list[tuple] = []  # (setter, the value it had)
        self._backdrop = None  # the canvas without the parts painted after it
        self._backdrop_arr: np.ndarray | None = None
        self._unlit = None  # the canvas with every part in its unlit state
        self._legend_bg_arr: np.ndarray | None = None  # bare legend frame RGBA copy
        self._lit_frames: dict[Line2D, object] = {}  # line -> cached canvas copy
        self._entry_boxes: list[tuple[Line2D, Bbox, Line2D, Text]] = []
        self._entry_map: dict[Line2D, list[tuple[Line2D, Text]]] = {}
        self._line_segs: list[tuple[tuple[bool, int, float, int], Line2D, np.ndarray, np.ndarray, np.ndarray]] = []
        self._ax_artists: dict[object, list] = {}

    def connect(self, canvas) -> None:
        canvas.mpl_connect("draw_event", self._on_draw)
        canvas.mpl_connect("motion_notify_event",
                           lambda event: self._light(self._under(event)))
        canvas.mpl_connect("figure_leave_event", lambda _event: self.clear())

    def arm(self) -> None:
        """Call whenever the figure's lines or legend have been (re)made."""
        self._backdrop = None
        self._backdrop_arr = None
        self._unlit = None
        self._legend_bg_arr = None
        self._lit_frames.clear()
        self._entry_boxes = []
        self._entry_map = {}
        self._line_segs = []
        self._ax_artists = {}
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
        if not self.figure.legends:
            return None
        if self._entry_boxes:
            x, y = event.x, event.y
            for line, box, _sample, _text in self._entry_boxes:
                if line.axes is not None and box.contains(x, y):
                    return line
            return None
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
        if self._line_segs:
            point = np.array((event.x, event.y), dtype=float)
            found = []
            for base_key, line, start, step, inv_len2 in self._line_segs:
                if line.axes is not event.inaxes:
                    continue
                along = np.clip(((point - start) * step).sum(axis=1) * inv_len2,
                                0.0, 1.0)
                gap = point - start - along[:, None] * step
                distance = float(np.hypot(gap[:, 0], gap[:, 1]).min(initial=np.inf))
                if distance <= reach:
                    found.append(((base_key[0], int(distance), base_key[2],
                                   base_key[3]), line))
            return min(found, key=lambda entry: entry[0])[1] if found else None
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
        canvas = self._canvas()
        self._backdrop = canvas.copy_from_bbox(self.figure.bbox)
        self._backdrop_arr = np.asarray(canvas.buffer_rgba()).copy()
        self._lit_frames.clear()
        self._paint()
        if self.lit is None:
            self._unlit = canvas.copy_from_bbox(self.figure.bbox)
        else:
            self._unlit = None
            self._lit_frames[self.lit] = canvas.copy_from_bbox(self.figure.bbox)
        self._cache_layout()
        # Capture the bare legend frames once (without handles/texts) so the
        # first hover over an entry can repaint just that entry cleanly.
        self._legend_bg_arr = None
        if self.figure.legends:
            saved = canvas.copy_from_bbox(self.figure.bbox)
            canvas.restore_region(self._backdrop)
            for legend in self.figure.legends:
                frame = legend.get_frame()
                if frame.get_visible():
                    self.figure.draw_artist(frame)
            self._legend_bg_arr = np.asarray(canvas.buffer_rgba()).copy()
            canvas.restore_region(saved)

    def _cache_layout(self) -> None:
        self._entry_boxes = []
        self._entry_map = {}
        for line, sample, text in self._entries():
            box = Bbox.union([sample.get_window_extent(),
                              text.get_window_extent()]).padded(2)
            self._entry_boxes.append((line, box, sample, text))
            self._entry_map.setdefault(line, []).append((sample, text))
        self._line_segs = []
        for order, line in enumerate(legend_lines(self.figure)):
            xy = line.get_xydata()
            if len(xy) < 2:
                continue
            points = np.asarray(line.get_transform().transform(xy), dtype=float)
            start = points[:-1]
            step = np.diff(points, axis=0)
            length2 = (step ** 2).sum(axis=1)
            inv_len2 = np.where(length2 == 0, 0.0, 1.0 / np.where(length2 == 0, 1.0, length2))
            self._line_segs.append(
                ((_is_level(line), 0, -line.get_zorder(), -order), line,
                 start, step, inv_len2))
        self._ax_artists = {}
        for ax in self.figure.axes:
            self._ax_artists[ax] = sorted(
                (a for a in (*ax.lines, *ax.texts, *ax.artists)
                 if a.get_animated()),
                key=lambda artist: artist.get_zorder())

    def _paint(self) -> None:
        for artist in self._moving():
            if artist.get_animated() and (
                artist.axes is not None or artist in self.figure.legends
            ):
                self.figure.draw_artist(artist)

    def _paint_lit_entry(self, canvas: FigureCanvasAgg, lit: Line2D) -> None:
        entries = self._entry_map.get(lit)
        legend_bg = self._legend_bg_arr
        if not entries or legend_bg is None:
            for legend in self.figure.legends:
                if legend.get_animated():
                    self.figure.draw_artist(legend)
            return
        # Restore the bare legend frame only inside each changed entry's box,
        # then draw just the thickened sample and text (including its pill).
        buf = np.asarray(canvas.buffer_rgba())
        h, w = buf.shape[:2]
        dpi_scale = self.figure.dpi / 72.0
        for sample, text in entries:
            pad = max(LIT_EXTRA_PT, 0.25 * float(text.get_fontsize())) * dpi_scale + 4.0
            box = Bbox.union([sample.get_window_extent(),
                              text.get_window_extent()]).padded(pad)
            top = max(0, int(h - np.ceil(box.y1)))
            bot = min(h, int(np.ceil(h - np.floor(box.y0))))
            left = max(0, int(np.floor(box.x0)))
            right = min(w, int(np.ceil(box.x1)))
            if top < bot and left < right:
                buf[top:bot, left:right] = legend_bg[top:bot, left:right]
            self.figure.draw_artist(sample)
            self.figure.draw_artist(text)

    def _repaint(self) -> None:
        canvas = self._canvas()
        if self._backdrop is None:
            canvas.draw_idle()
            return
        lit = self.lit
        if lit is None:
            if self._unlit is not None:
                canvas.restore_region(self._unlit)
            else:
                canvas.restore_region(self._backdrop)
                self._paint()
                self._unlit = canvas.copy_from_bbox(self.figure.bbox)
            canvas.blit(self.figure.bbox)
            return
        cached = self._lit_frames.get(lit)
        if cached is not None:
            canvas.restore_region(cached)
            canvas.blit(self.figure.bbox)
            return
        if self._unlit is None:
            canvas.restore_region(self._backdrop)
            self._paint()
            self._lit_frames[lit] = canvas.copy_from_bbox(self.figure.bbox)
            canvas.blit(self.figure.bbox)
            return
        # First hover on `lit`: restore the bare backdrop inside lit.axes so
        # `lit` is never double-drawn over its unlit self, then repaint only
        # that axes' animated artists (sorted by zorder) and lit's legend entry.
        canvas.restore_region(self._unlit)
        ax = lit.axes
        if ax is not None and self._backdrop_arr is not None:
            buf = np.asarray(canvas.buffer_rgba())
            h, w = buf.shape[:2]
            b = ax.bbox
            top = max(0, int(h - np.ceil(b.y1)))
            bot = min(h, int(np.ceil(h - np.floor(b.y0))))
            left = max(0, int(np.floor(b.x0)))
            right = min(w, int(np.ceil(b.x1)))
            if top < bot and left < right:
                buf[top:bot, left:right] = self._backdrop_arr[top:bot, left:right]
            artists = sorted(self._ax_artists.get(ax, ()),
                             key=lambda artist: artist.get_zorder())
            for artist in artists:
                if artist.get_animated() and artist.axes is not None:
                    self.figure.draw_artist(artist)
        else:
            self.figure.draw_artist(lit)
        self._paint_lit_entry(canvas, lit)
        self._lit_frames[lit] = canvas.copy_from_bbox(self.figure.bbox)
        canvas.blit(self.figure.bbox)

    def _emphasise(self, lit: Line2D) -> None:
        """Embolden `lit`, on top of the lines it overlaps, and its legend entry.
        Nothing here changes a size the layout depends on."""
        self._set(lit, "linewidth", lit.get_linewidth() + LIT_EXTRA_PT)
        self._set(lit, "zorder", LIT_ZORDER)
        for line, sample, text in self._entries():
            if line is lit:
                self._set(sample, "linewidth", sample.get_linewidth() + LIT_EXTRA_PT)
                text.set_bbox({"boxstyle": "round,pad=0.25", "linewidth": 0,
                               "facecolor": lit.get_color(), "alpha": 0.3})
                self._undo.append((text.set_bbox, None))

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

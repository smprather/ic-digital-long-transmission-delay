import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Polygon, Rectangle, FancyBboxPatch

BG, PANEL, FG, DIM, ACC = "#0d1520", "#111c2b", "#d7e3f0", "#5d7088", "#5eead4"
VIC, NB, OUT, CC = "#5eead4", "#7aa2f7", "#4b5d78", "#f2b866"

def base(w, h):
    fig = plt.figure(figsize=(w, h), dpi=110, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, w * 10); ax.set_ylim(0, h * 10)
    ax.axis("off"); ax.set_facecolor(BG); return fig, ax

def line(ax, xs, ys, c, lw=1.6, ls="-", z=2):
    ax.plot(xs, ys, color=c, lw=lw, ls=ls, solid_capstyle="round", zorder=z)

def buf(ax, x, y, c, s=1.0, label=None):
    ax.add_patch(Polygon([[x, y - 3 * s], [x, y + 3 * s], [x + 6 * s, y]], closed=True,
                         fc=BG, ec=c, lw=1.6, zorder=3))
    if label: ax.text(x + 2 * s, y + 4.6 * s, label, color=c, fontsize=7, ha="center")

def res(ax, x0, x1, y, c, lw=1.5):
    n = 6; w = (x1 - x0) / n; xs = [x0]; ys = [y]
    for i in range(n):
        xs.append(x0 + (i + .5) * w); ys.append(y + (2.2 if i % 2 == 0 else -2.2))
    xs.append(x1); ys.append(y); line(ax, xs, ys, c, lw)

def cap_v(ax, x, y0, y1, c, lw=1.6, ls="-", gap=1.1, wid=3.4):
    m = (y0 + y1) / 2
    line(ax, [x, x], [y0, m + gap / 2], c, lw, ls); line(ax, [x, x], [m - gap / 2, y1], c, lw, ls)
    line(ax, [x - wid, x + wid], [m + gap / 2] * 2, c, lw + .4); line(ax, [x - wid, x + wid], [m - gap / 2] * 2, c, lw + .4)

def gnd(ax, x, y, c):
    for i, w in enumerate((3.4, 2.2, 1.0)):
        line(ax, [x - w, x + w], [y - i * 1.0] * 2, c, 1.4)

def dot(ax, x, y, c): ax.plot([x], [y], "o", ms=4, color=c, zorder=4)

# ---------------------------------------------------------------- mockup A
def mock_a(path):
    W, H = 20, 13
    fig, ax = base(W, H)
    ax.set_ylim(-16, H * 10)
    ax.text(4, 124, "5000 µm route · 17 stages · what is simulated", color=FG, fontsize=13, weight="bold", va="center")
    ax.text(4, 119, "victim + two neighbor routes + the outer (secondary) aggressor beyond each, every route a pi per stage",
            color=DIM, fontsize=8.5, va="center")
    rows = [("outer aggressor · left", OUT, 104, "secondary: copies the victim chain"),
            ("left neighbor", NB, 78, "opposite · launched"),
            ("VICTIM", VIC, 52, "std buf drive 4 · Metal4 · 0.20 µm wide"),
            ("right neighbor", NB, 26, "opposite · launched"),
            ("outer aggressor · right", OUT, 0 + 6, "secondary: copies the victim chain")]
    ys = [r[2] for r in rows]
    cols = [10, 52, None, 118]        # stage x origins (None = gap)
    stage_w = 42
    for (name, c, y, sub), yy in zip(rows, ys):
        ax.text(2, y + 6.5, name, color=c, fontsize=9.5, weight="bold" if name == "VICTIM" else None)
        ax.text(2, y + 3.0, sub, color=DIM, fontsize=7.2)
        for xi, x in enumerate(cols):
            if x is None:
                ax.text(98, y, "· · ·\nstages 5–16", color=DIM, fontsize=8, ha="center", va="center"); continue
            lw = 2.2 if name == "VICTIM" else 1.5
            buf(ax, x, y, c, label=None)
            xs = x + 6
            line(ax, [xs, x + stage_w], [y, y], c, lw)
            a, b = x + 11, x + 35
            dot(ax, a, y, c); dot(ax, b, y, c)
            # replace straight wire between a and b with resistor
            ax.add_patch(Rectangle((a + .3, y - 3.2), b - a - .6, 6.4, fc=BG, ec="none", zorder=2))
            res(ax, a + .3, b - .3, y, c, lw)
            # ground caps (pi halves)
            for gx in (a, b):
                cap_v(ax, gx, y, y - 8.0, c, lw=1.3); gnd(ax, gx, y - 8.0, c)
            if name == "VICTIM":
                pass
        # annotations on first stage only
        if name == "VICTIM":
            ax.text(10 + 23, y + 5.6, "R 204 Ω  (+ via 120 Ω)", color=FG, fontsize=7.4, ha="center")
            ax.text(10 + 11, y - 12.2, "3.4 fF", color=FG, fontsize=6.8, ha="center")
            ax.text(10 + 35, y - 12.2, "3.4 fF", color=FG, fontsize=6.8, ha="center")
    # coupling caps between adjacent rows, one per stage, mid-resistor
    pairs = [(0, 1), (1, 2), (2, 3), (3, 4)]
    for i, j in pairs:
        ytop, ybot = ys[i], ys[j]
        for x in cols:
            if x is None: continue
            cx = x + 23 + (0 if (i, j) != (0, 1) and (i, j) != (3, 4) else 0)
            strong = j == 2 or i == 2
            col = CC if strong else "#8c7a55"
            line(ax, [cx, cx], [ytop, ytop - 4], col, 1.4, ls=(0, (2, 2)), z=1)
            line(ax, [cx, cx], [ybot + 4, ybot], col, 1.4, ls=(0, (2, 2)), z=1)
            cap_v(ax, cx, ytop - 4, ybot + 4, col, lw=1.4, ls="-", gap=1.3, wid=4)
            if strong and x == cols[0]:
                ax.text(cx + 5.5, (ytop + ybot) / 2, "Cc 59 fF", color=CC, fontsize=7.5, va="center")
    # secondary aggressor coupling label
    ax.text(cols[0] + 28.5, (ys[0] + ys[1]) / 2, "Cc to outer aggressor", color="#8c7a55", fontsize=7, va="center")
    # end load + target
    ax.text(130, 52 + 5, "B", color=VIC, fontsize=10, weight="bold"); ax.text(124, 52 - 11, "delay target\n+ end load", color=DIM, fontsize=7, ha="center", va="top")
    # legend
    lx, ly = 4, -3
    ax.text(150, 100, "", color=FG)
    # panel for legend
    ax.add_patch(FancyBboxPatch((169, 78), 28, 44, boxstyle="round,pad=0.4", fc=PANEL, ec=DIM, lw=.8))
    ax.text(171, 118, "How to read it", color=FG, fontsize=8.5, weight="bold")
    items = ["▷  repeater (sg13cmos51_buf_4)", "⎍  wire R, one pi per stage", "⏚  Cg: cap to ground / planes",
             "┆  dotted: coupling cap Cc,\n    one per stage; the dotted line\n    shows adjacency, not a fixed\n    position (neighbors can be\n    shifted along the route)",
             "dimmed rows: secondary\n(outer) aggressors"]
    yy = 113
    for t in items:
        ax.text(171, yy, t, color=DIM if "dimmed" in t else FG, fontsize=7, va="top"); yy -= 4.2 * (t.count("\n") + 1) + 1.2
    fig.savefig(path, facecolor=BG); plt.close(fig)

# ---------------------------------------------------------------- mockup B
def mock_b(path):
    W, H = 18, 14
    fig, ax = base(W, H)
    ax.text(4, 134, "5000 µm route · 17 stages · simulated as", color=FG, fontsize=13, weight="bold", va="center")
    # ---- overview (compact lanes)
    ax.text(4, 126, "OVERVIEW", color=DIM, fontsize=8)
    lanes = [("outer", OUT, 118), ("left · opposite", NB, 110), ("VICTIM", VIC, 101), ("right · opposite", NB, 92), ("outer", OUT, 84)]
    for name, c, y in lanes:
        ax.text(2, y, name, color=c, fontsize=7.5, va="center", weight="bold" if name == "VICTIM" else None)
        for k in range(8):
            x = 26 + k * 18
            buf(ax, x, y, c, s=.55)
            line(ax, [x + 3.3, x + 18], [y, y], c, 2.0 if name == "VICTIM" else 1.3)
            ax.text(x + 4, y + 2.4, "", color=c)
        ax.text(172, y, "··· 17 stages", color=DIM, fontsize=7, va="center")
    for (_, _, ya), (_, _, yb) in zip(lanes, lanes[1:]):
        for k in range(8):
            x = 26 + k * 18 + 11
            line(ax, [x, x], [ya - 1, yb + 1], CC, 1.2, ls=(0, (2, 2)))
    ax.text(26 + 9 * 18 + 6, 96, "Cc per stage", color=CC, fontsize=7.5)
    # highlight stage 2 zoom bracket
    x0 = 26 + 18
    ax.add_patch(Rectangle((x0 - 1, 80), 19, 42, fc="none", ec=ACC, lw=1.1, ls=(0, (4, 3))))
    # connector lines to zoom
    line(ax, [x0 - 1, 6], [80, 70], ACC, .8, ls=(0, (4, 3))); line(ax, [x0 + 18, 170], [80, 70], ACC, .8, ls=(0, (4, 3)))
    # ---- zoom
    ax.add_patch(FancyBboxPatch((3, 1), 170, 69, boxstyle="round,pad=0.3", fc=PANEL, ec=ACC, lw=.9))
    ax.text(6, 65, "ONE STAGE, ZOOMED: stage 2 of 17 · 294 µm of Metal4", color=ACC, fontsize=9, weight="bold")
    zy = {"L": 52, "V": 33, "R": 14}
    cols = {"L": NB, "V": VIC, "R": NB}
    xa, xb = 40, 130
    for k, y in zy.items():
        c = cols[k]
        buf(ax, 8, y, c, s=1.0); line(ax, [14, xa], [y, y], c, 2.0)
        line(ax, [xb, 154], [y, y], c, 2.0)
        dot(ax, xa, y, c); dot(ax, xb, y, c); res(ax, xa, xb, y, c, 2.0)
        buf(ax, 154, y, c, s=1.0)
        for gx in (xa, xb):
            cap_v(ax, gx, y, y - 7, c, lw=1.2, wid=2.6); gnd(ax, gx, y - 7, c)
    ax.text(5, 48, "left neighbor\nopposite", color=NB, fontsize=7, va="top")
    ax.text(5, 29, "VICTIM", color=VIC, fontsize=7, va="top", weight="bold")
    ax.text(5, 10, "right neighbor\nopposite", color=NB, fontsize=7, va="top")
    ax.text(62, 38.2, "R 204 Ω  (+ 120 Ω via)", color=FG, fontsize=8.5, ha="center")
    ax.text(xa + 5, 28, "Cg/2  3.4 fF", color=FG, fontsize=7, va="center")
    ax.text(xb + 5, 28, "Cg/2  3.4 fF", color=FG, fontsize=7, va="center")
    for (ya, yb) in ((zy["L"], zy["V"]), (zy["V"], zy["R"])):
        cx = 85
        line(ax, [cx, cx], [ya, ya - 3], CC, 1.4, ls=(0, (2, 2))); line(ax, [cx, cx], [yb + 3, yb], CC, 1.4, ls=(0, (2, 2)))
        cap_v(ax, cx, ya - 3, yb + 3, CC, lw=1.5, gap=1.2, wid=4)
        ax.text(cx + 6, (ya + yb) / 2 - .2, "Cc 59 fF", color=CC, fontsize=8, va="center")
    ax.text(163, 33, "next\nstage →", color=DIM, fontsize=7, va="center")
    ax.text(172, 64, "Cg = under Metal3 4.2 fF\n    + over TopMetal1 1.5 fF\n    + substrate 1.0 fF\n(per stage, to ground)", color=DIM, fontsize=6.6, va="top", ha="right")
    fig.savefig(path, facecolor=BG); plt.close(fig)

import sys
mock_a(sys.argv[1] + "/mockup-a-all-pi.png"); mock_b(sys.argv[1] + "/mockup-b-overview-zoom.png")

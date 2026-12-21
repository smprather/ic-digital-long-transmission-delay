"""Regenerate the README screenshots from the current GUI on the packaged demo.

Runs real solves (ngspice, Magic) offscreen and saves PNGs to argv[1]:

    uv run python -I scripts/readme_shots.py /tmp/shots

then copy the PNGs over docs/images/. Takes a few minutes (the accurate solve
and the two optimizer searches dominate).
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

# What each shot shows, its theme, and how it was driven, for docs/images/screenshots.json.
SHOTS = {
    "solve-results.png": {
        "theme": "longhaul",
        "shows": "Solve tab, Results view: the demo's default 5 mm route, Auto update solve",
    },
    "waveform.png": {
        "theme": "longhaul",
        "shows": "Solve tab, End-of-line waveform view of the same 5 mm route",
    },
    "accurate-solve.png": {
        "theme": "longhaul",
        "shows": "Accurate solve window on the default route at 2 mm: current vs "
                 "unreduced netlists at >= 10 mesh pieces/stage, with the abs/rel deltas",
    },
    "sweep-tab.png": {
        "theme": "longhaul",
        "shows": "Sweep tab: buf_4 at 2 mm, 0.5 ns, layers Metal1..TopMetal1, outputs "
                 "delay_base_s, worst_tran_s, n_stages, energy_cycle_j",
    },
    "optimize-tab.png": {
        "theme": "longhaul",
        "shows": "Optimize tab: buf, 2 mm, 0.5 ns, drive and width_factor free, "
                 "delay 1.0 + energy 0.5, batch search over 25 candidates",
    },
    "optimize-scatter.png": {
        "theme": "longhaul",
        "shows": "Optimize tab: 1.5 mm, 0.5 ns, family/drive/width/layer free, "
                 "delay 1.0 + energy 0.5 + area 0.25, batch search over 24 candidates",
    },
    "waveform-sides.png": {
        "theme": "longhaul",
        "shows": "Solve tab waveform: 2 mm route between two opposite-polarity "
                 "neighbors",
    },
    "solve-racing.png": {
        "theme": "racing",
        "shows": "Solve tab, Results view in the Racing theme: the demo's default "
                 "5 mm route, Auto update solve",
    },
}
REPO = Path(__file__).resolve().parents[1]


def write_manifest(folder: Path) -> None:
    """Write screenshots.json and README.md into `folder`: what each PNG shows,
    its size and sha256, and the longhaul version and commit it was taken from."""
    from PyQt6.QtGui import QImage

    import longhaul

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True,
                              text=True, check=False).stdout.strip()

    dirty = bool(git("status", "--porcelain", "--untracked-files=no", "--", "src"))
    images = {}
    for name, shot in SHOTS.items():
        path = folder / name
        if not path.is_file():
            continue
        image = QImage(str(path))
        images[name] = {"shows": shot["shows"], "theme": shot["theme"],
                        "width": image.width(), "height": image.height(),
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    doc = {"longhaul_version": longhaul.__version__,
           "commit": head_commit(),
           "source_dirty": dirty,
           "taken": datetime.now(UTC).strftime("%Y-%m-%d"),
           "config": "src/longhaul/demo/demo.toml (packaged demo, real ngspice solves)",
           "platform": "Qt offscreen, scripts/readme_shots.py",
           "images": images}
    (folder / "screenshots.json").write_text(json.dumps(doc, indent=2) + "\n")
    lines = ["# README screenshots", "",
             f"Taken {doc['taken']} from longhaul {doc['longhaul_version']} at commit "
             f"`{doc['commit']}`{' (with uncommitted source changes)' if dirty else ''}, "
             "by `scripts/readme_shots.py` on the packaged demo config with real "
             "ngspice solves (Qt offscreen). Retake them all with:", "",
             "```sh", "uv run python -I scripts/readme_shots.py /tmp/shots",
             "cp /tmp/shots/*.png /tmp/shots/screenshots.json /tmp/shots/README.md docs/images/",
             "```", "",
             "`tests/test_readme_images.py` fails when a PNG no longer matches "
             "`screenshots.json`, so a hand-edited image is caught.", "",
             "| Image | Size | Theme | Shows |", "|---|---|---|---|"]
    for name, meta in images.items():
        lines.append(f"| `{name}` | {meta['width']}x{meta['height']} | `{meta['theme']}` | "
                     f"{meta['shows']} |")
    (folder / "README.md").write_text("\n".join(lines) + "\n")
    print("wrote", folder / "screenshots.json", flush=True)


def head_commit() -> str:
    """The short commit the shots come from; exits when REPO is no git checkout
    (e.g. a `git checkout-index` copy), before minutes of solves are spent."""
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short=10", "HEAD"],
                            capture_output=True, text=True, check=False).stdout.strip()
    if not commit:
        sys.exit(f"{REPO} is not a git checkout: the manifest must name the commit the "
                 "shots come from. Run this script from a clone (a clean one, at the "
                 "commit to document).")
    return commit


head_commit()

if sys.argv[1:2] == ["--manifest"]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtGui import QGuiApplication

    _app = QGuiApplication([sys.argv[0]])
    write_manifest(Path(sys.argv[2]))
    sys.exit(0)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication

from longhaul.cli import DEMO_CONFIG
from longhaul.gui.main_window import MainWindow
from longhaul.gui.theme import current_theme, install_theme
from longhaul.optimize_spec import load_problem
from longhaul.sweep_spec import load_sweep
from longhaul.tech import load_tech

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
work = Path(tempfile.mkdtemp(prefix="shots-"))

SWEEP = """
[sweep]
name = "layer-sweep"
x = { param = "layer", values = ["Metal1", "Metal2", "Metal3", "Metal4", "TopMetal1"] }
outputs = ["delay_base_s", "worst_tran_s", "n_stages", "energy_cycle_j"]

[sweep.fixed]
family = "buf"
drive = 4
length_um = 2000.0
max_tran_ns = 0.5
"""

PROBLEM = """
[optimize]
name = "drive-and-width"

[objective]
delay = 1.0
window = 0.0
energy = 0.5
area = 0.0

[lock]
length_um = 2000.0
max_tran_ns = 0.5
family = "buf"

[free]
drive = [1, 2, 4, 8, 16]
width_factor = { min = 1.0, max = 3.0, step = 0.5 }
"""

app = QApplication([sys.argv[0]])
install_theme(app)
tech = load_tech(DEMO_CONFIG, cache_dir=work / "cache")
w = MainWindow(tech)
w.resize(1440, 900)
w.show()


def pump(seconds: float = 0.2) -> None:
    # No app.exec() here, so deleteLater() would never run: flush it by hand, or the
    # canvases a tab replaces stay on screen under the new ones.
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(0.01)


def wait(pred, what: str, timeout: float = 600.0) -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise SystemExit(f"timed out waiting for {what}")
        pump(0.1)
    pump(0.5)


def save(name: str) -> None:
    expected = SHOTS[name]["theme"]
    active = current_theme().name
    if active != expected:
        raise SystemExit(f"{name}: expected the {expected} theme, active is {active}")
    w.grab().save(str(out / name))
    print("saved", name, flush=True)


# Solve: the default 5 mm demo route.
w.main_tabs.setCurrentIndex(0)
w.run_button.click() if hasattr(w, "run_button") else None
wait(lambda: w.status_text().startswith("done"), "the solve")
print("solve:", w.status_text(), flush=True)
w.tabs.setCurrentIndex(0)
pump()
save("solve-results.png")
w.tabs.setCurrentIndex(1)
pump(1.0)
save("waveform.png")
w.tabs.setCurrentIndex(0)

# Accurate solve on a 2 mm route: the comparison window with its Δ abs/rel pairs.
w.length_edit.setText("2000")
wait(lambda: not w.status_text().startswith("done"), "the 2 mm solve to start", 30)
wait(lambda: w.status_text().startswith("done"), "the 2 mm solve")
w.accurate_button.click()
acc = w._accurate_window
assert acc is not None
wait(lambda: acc.comparison is not None or acc.status_label.text().startswith(("error", "Cancelled")),
     "the accurate solve", 1800)
print("accurate:", acc.status_label.text(), flush=True)
acc.resize(1100, 860)
pump(1.0)
acc.grab().save(str(out / "accurate-solve.png"))
print("saved accurate-solve.png", flush=True)
acc.close()
w.length_edit.setText("5000")
wait(lambda: not w.status_text().startswith("done"), "the 5 mm solve to start", 30)
wait(lambda: w.status_text().startswith("done"), "the 5 mm solve again")

# Sweep: a layer sweep over the default adjacent layers below and above.
(work / "sweep.toml").write_text(SWEEP)
w.preload(sweep=load_sweep(work / "sweep.toml"))
tab = w.sweep_tab
pump()
tab.run_button.click()
wait(lambda: not tab.run_button.isEnabled(), "the sweep to start", 30)
wait(lambda: tab.run_button.isEnabled(), "the sweep")
print("sweep:", tab.summary_label.text(), flush=True)
# Wider for the sweep, so five layer names fit under each plot; then let every
# canvas finish a full redraw at the new size before the grab.
w.resize(1600, 1000)
pump(1.0)
for canvas in list(tab.plot_canvases.values()) + [tab.legend_canvas]:
    canvas.draw()
pump(1.0)
save("sweep-tab.png")
w.resize(1440, 900)
pump(0.5)

# Optimize: drive and width searched for delay with some weight on energy.
(work / "problem.toml").write_text(PROBLEM)
w.preload(problem=load_problem(work / "problem.toml"))
opt = w.optimize_tab
pump()
opt.run_button.click()
wait(lambda: not opt.run_button.isEnabled(), "the search to start", 30)
wait(lambda: opt.run_button.isEnabled(), "the search", 3600)
print("optimize:", opt.status_label.text(), flush=True)
pump(1.0)
save("optimize-tab.png")

# Optimize, second shot: a bigger search over family, drive, width and layer, so the
# scatter plot fills with candidates along a visible Pareto front. The relative
# layer rules let the free layer grid span the stack; the demo's concrete
# below_layer = "Metal3" would otherwise keep only Metal4 in it.
PROBLEM2 = """
[optimize]
name = "family-drive-width-layer"

[objective]
delay = 1.0
window = 0.0
energy = 0.5
area = 0.25

[lock]
length_um = 1500.0
max_tran_ns = 0.5
below_layer = "one_below"
above_layer = "one_above"

[free]
family = "all"
drive = [4, 16]
width_factor = { min = 1.0, max = 2.0, step = 1.0 }
layer = ["Metal2", "Metal4", "TopMetal1"]
"""
(work / "problem2.toml").write_text(PROBLEM2)
w.preload(problem=load_problem(work / "problem2.toml"))
pump()
opt.run_button.click()
wait(lambda: not opt.run_button.isEnabled(), "the big search to start", 30)
wait(lambda: opt.run_button.isEnabled(), "the big search", 3600)
print("optimize 2:", opt.status_label.text(), flush=True)
pump(1.0)
save("optimize-scatter.png")

# Waveform with side routes: a 2 mm route between two opposite-switching
# neighbors, so the lower panel shows the side routes and their leads.
SIDES = """
[solve]
length_um = 2000.0

[sides]
mode = "opposite"
"""
from longhaul.solve_file import load_solve  # noqa: E402

(work / "sides.toml").write_text(SIDES)
w.main_tabs.setCurrentIndex(0)
pump()
w.preload(solve=load_solve(work / "sides.toml"))
pump()
w.run_button.click() if hasattr(w, "run_button") else None
wait(lambda: not w.status_text().startswith("done"), "the side-route solve to start", 30)
wait(lambda: w.status_text().startswith("done"), "the side-route solve", 1800)
print("sides solve:", w.status_text(), flush=True)
w.tabs.setCurrentIndex(1)
pump(1.0)
save("waveform-sides.png")

# Solve tab in the Racing theme: the same default 5 mm route as solve-results.png.
install_theme(app, "racing")
pump(0.2)
previous = w
previous.hide()
w = MainWindow(tech)
w.resize(1440, 900)
w.show()
pump(0.5)
w.main_tabs.setCurrentIndex(0)
w.run_button.click() if hasattr(w, "run_button") else None
wait(lambda: w.status_text().startswith("done"), "the Racing solve")
print("racing solve:", w.status_text(), flush=True)
w.tabs.setCurrentIndex(0)
pump()
save("solve-racing.png")
write_manifest(out)
os._exit(0)

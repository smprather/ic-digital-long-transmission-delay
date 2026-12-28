#!/usr/bin/env bash
# Build longhaul, install it (resolving open-eda-file-tools from the committed
# wheelhouse), and prove that the installed commands can solve and search from
# outside the checkout.
#
#   scripts/smoke_install.sh
#
# Override PYTHON, SMOKE_DIR, OFFLINE=1, or WHEELHOUSE when needed. PYTHON picks
# the interpreter to install into; 3.14 is the floor and 3.15 is supported too.
# Set OFFLINE=1 (and WHEELHOUSE=/path/to/pypi-wheels if the uv cache is empty)
# to prove an airgapped --offline --no-index build and install. The scratch
# directory is kept for inspection.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PYTHON=${PYTHON:-3.14}
SCRATCH=${SMOKE_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/longhaul-smoke.XXXXXX")}
WHEELHOUSE=${WHEELHOUSE:-}
OFFLINE=${OFFLINE:-0}
RECIPE="$ROOT/src/longhaul/demo/bin/spice-subckt-rc-reduce"

fail() {
    echo "smoke: $*" >&2
    exit 1
}

# Probe the executable before trusting it; validate a rebuilt fallback the same
# way; export the absolute path before Longhaul reads its config.
select_reducer() {
    if [ -x "$RECIPE" ] && "$RECIPE" -h >/dev/null 2>&1; then
        echo "smoke: prebuilt RC reducer runs at $RECIPE"
    else
        command -v cargo >/dev/null || fail "cargo is required to rebuild the vendored RC reducer"
        echo "smoke: building the vendored RC reducer"
        cargo build --release --manifest-path \
            "$ROOT/vendor/spice-subckt-rc-reduce/Cargo.toml" >/dev/null
        RECIPE="$ROOT/vendor/spice-subckt-rc-reduce/target/release/rc-reduce"
    fi
    [ -x "$RECIPE" ] || fail "the RC reducer was not built at $RECIPE"
    "$RECIPE" -h >/dev/null 2>&1 || fail "the RC reducer at $RECIPE does not run"
    export LONGHAUL_REDUCER="$RECIPE"
    echo "smoke: RC reducer located at $LONGHAUL_REDUCER"
}

# uv builds the working tree, so name any packaged file that is not what is
# committed: a release must not carry local edits.
warn_uncommitted() {
    local top dirty
    top=$(git -C "$ROOT" rev-parse --show-toplevel 2>/dev/null) || return 0
    [ "$top" = "$(cd "$ROOT" && pwd -P)" ] || return 0
    dirty=$(LC_ALL=C comm -12 \
        <(tar -tzf "$1" | sed 's|^[^/]*/||' | LC_ALL=C sort) \
        <(git -C "$ROOT" status --porcelain --untracked-files=all | cut -c4- | LC_ALL=C sort))
    [ -n "$dirty" ] || return 0
    echo "smoke: WARNING: the packages hold uncommitted files; do not publish them:" >&2
    sed 's/^/smoke:   /' <<<"$dirty" >&2
}

if [ -n "${LONGHAUL_SMOKE_SDIST_CHECK:-}" ]; then
    warn_uncommitted "$LONGHAUL_SMOKE_SDIST_CHECK"
    exit 0
fi

# A focused reducer-selection check for tests and disposable copies; it needs
# neither uv nor network access.
if [ "${LONGHAUL_SMOKE_REDUCER_CHECK:-0}" = 1 ]; then
    select_reducer
    echo "LONGHAUL_REDUCER=$LONGHAUL_REDUCER"
    exit 0
fi

for tool in uv git tar; do
    command -v "$tool" >/dev/null || fail "$tool is required"
done

UV_FIND_LINKS_ARGS=(--find-links "$ROOT/vendor/wheels")
if [ -n "$WHEELHOUSE" ]; then
    UV_FIND_LINKS_ARGS+=(--find-links "$WHEELHOUSE")
fi
if [ "$OFFLINE" = 1 ]; then
    UV_FIND_LINKS_ARGS+=(--offline --no-index)
fi

mkdir -p "$SCRATCH/dist"
echo "smoke: building longhaul in $SCRATCH"
uv build --wheel --sdist "${UV_FIND_LINKS_ARGS[@]}" --out-dir "$SCRATCH/dist" "$ROOT" >/dev/null

longhaul_wheel=$(find "$SCRATCH/dist" -maxdepth 1 -name 'longhaul-*.whl' -print -quit)
sdist=$(find "$SCRATCH/dist" -maxdepth 1 -name 'longhaul-*.tar.gz' -print -quit)
[ -n "$longhaul_wheel" ] || fail "longhaul wheel was not built"
[ -n "$sdist" ] || fail "longhaul sdist was not built"
warn_uncommitted "$sdist"

echo "smoke: installing into $SCRATCH/venv (resolves open-eda-file-tools from vendor/wheels)"
uv venv --python "$PYTHON" "$SCRATCH/venv" >/dev/null
uv pip install --python "$SCRATCH/venv/bin/python" "${UV_FIND_LINKS_ARGS[@]}" "$longhaul_wheel" >/dev/null

cd "$SCRATCH"
./venv/bin/longhaul --help >/dev/null
./venv/bin/python - <<'PY'
import importlib.util
import sys

from longhaul.cli import main

loaded = [name for name in ("PyQt6", "matplotlib", "plotly", "mplcursors")
          if name in sys.modules or importlib.util.find_spec(name) is not None]
assert not loaded, f"a bare install exposed {loaded}"
print("smoke: the next CLI error is deliberate")
assert main(["solve", "--config", "missing.toml", "--set", "bogus=1"]) == 2
print("smoke: CLI imports stay free of Qt and plotting")
PY

tar -tzf "$sdist" > "$SCRATCH/sdist-files.txt"
grep -q 'configs/sg13cmos5l_slow.toml' "$SCRATCH/sdist-files.txt" \
    || fail "the sdist does not carry the shipped configs"
echo "smoke: sdist carries configs/sg13cmos5l_slow.toml"

# The installed wheel's own reducer is Longhaul's only default, so that is the
# one to smoke: an override is used only when it cannot run on this host.
packaged=$(./venv/bin/python -I -c \
    'from longhaul.config import PACKAGED_REDUCER; print(PACKAGED_REDUCER)')
case "$(realpath -m "$packaged")" in
    "$(realpath "$SCRATCH/venv")"/*) ;;
    *) fail "the packaged RC reducer is not inside the install: $packaged" ;;
esac
[ -x "$packaged" ] || fail "the wheel does not ship an executable RC reducer at $packaged"
if "$packaged" -h >/dev/null 2>&1; then
    unset LONGHAUL_REDUCER
    echo "smoke: packaged RC reducer runs at $packaged"
else
    echo "smoke: the packaged RC reducer does not run on this host; using an override"
    select_reducer
fi

unset XDG_CACHE_HOME MPLCONFIGDIR
export LONGHAUL_ROOT="$SCRATCH/core root"
config="$ROOT/configs/sg13cmos5l_slow.toml"
./venv/bin/longhaul check --config "$config" > check.txt
head -1 check.txt
./venv/bin/longhaul solve --config "$config" --set length_um=50 --json > solve.json
cat > smoke.optimize.toml <<'TOML'
[optimize]
budget_sims = 12
jobs = 1

[objective]
delay = 1.0

[lock]
length_um = 50.0
max_tran_ns = 0.5
TOML
./venv/bin/longhaul optimize --config "$config" --opt smoke.optimize.toml \
    --out optimize-output --json > best.json
./venv/bin/python - <<'PY'
import json
from pathlib import Path

for path in ("solve.json", "best.json"):
    result = json.loads(Path(path).read_text())
    assert result["status"] == "met" and result["route"]["length_um"] == 50.0
assert list(Path("optimize-output").glob("pareto.csv"))
assert not Path("optimize-output/pareto.png").exists()
print("smoke: bare solve and optimizer produced JSON and Pareto CSV")
PY

uv pip install --python "$SCRATCH/venv/bin/python" "${UV_FIND_LINKS_ARGS[@]}" "${longhaul_wheel}[gui,plots]" >/dev/null

check_gui() {
    "$@" ./venv/bin/python - <<'PY'
import os

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import QApplication

from longhaul.cli import main
from longhaul.gui.main_window import MainWindow

app = QApplication([])
assert app.platformName() == os.environ["QT_QPA_PLATFORM"], app.platformName()
app.styleHints().setColorScheme(Qt.ColorScheme.Light)
completed = []

def check_result():
    for window in app.topLevelWidgets():
        if isinstance(window, MainWindow) and window.isVisible() and window.last_result:
            completed.append((window.last_result.status,
                              window.palette().color(QPalette.ColorRole.Window).lightness()))
            window.close()
            poll.stop()
            return

poll = QTimer()
poll.timeout.connect(check_result)
poll.start(50)
# Side routes are always simulated now, so the default 5 mm demo solve
# takes ~50-60 s on a cold cache; allow 180 s for slower hosts.
QTimer.singleShot(180_000, app.closeAllWindows)
assert main(["demo", "--gui"]) == 0
assert completed, "the packaged GUI did not finish its startup solve"
status, lightness = completed[0]
assert status == "met" and lightness < 80, (status, lightness)
print(f"smoke: dark packaged GUI completed a real solve ({app.platformName()})")
PY
}

check_gui env QT_QPA_PLATFORM=offscreen QT_STYLE_OVERRIDE=Windows

# X11 also exercises the xcb plugin's native library dependencies.
if command -v xvfb-run >/dev/null; then
    check_gui env -u QT_QPA_PLATFORM_PLUGIN_PATH QT_QPA_PLATFORM=xcb xvfb-run -a
else
    echo "smoke: xvfb-run not found; skipped the xcb window check"
fi

test -d "$LONGHAUL_ROOT/runs" || fail "LONGHAUL_ROOT/runs was not created"
[ -n "$(find "$LONGHAUL_ROOT/runs" -name "*.log" -print -quit)" ] || fail "no run logs were written under LONGHAUL_ROOT"

echo "smoke: clean install OK"
echo "smoke: artifacts: $SCRATCH"

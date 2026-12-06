#!/usr/bin/env bash
# Build both pinned projects, install them into a fresh venv, and prove that the
# installed commands can solve and search from outside the checkout.
#
#   scripts/smoke_install.sh
#
# Override OPEN_EDA_DIR, OPEN_EDA_COMMIT, PYTHON or SMOKE_DIR when the pinned
# sibling lives elsewhere. The scratch directory is kept for inspection.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OPEN_EDA_DIR=${OPEN_EDA_DIR:-"$ROOT/../open-eda-file-tools"}
OPEN_EDA_COMMIT=${OPEN_EDA_COMMIT:-400af718be47c25345f62543c27688d63569838d}
PYTHON=${PYTHON:-3.14}
SCRATCH=${SMOKE_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/longhaul-smoke.XXXXXX")}
RECIPE="$ROOT/vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce"

fail() {
    echo "smoke: $*" >&2
    exit 1
}

for tool in uv git cargo tar; do
    command -v "$tool" >/dev/null || fail "$tool is required"
done
[ -d "$OPEN_EDA_DIR" ] || fail "missing open-eda-file-tools at $OPEN_EDA_DIR"
actual=$(git -C "$OPEN_EDA_DIR" rev-parse HEAD)
[ "$actual" = "$OPEN_EDA_COMMIT" ] || fail "open-eda-file-tools is at $actual; pin is $OPEN_EDA_COMMIT"

mkdir -p "$SCRATCH/dist"
echo "smoke: building longhaul in $SCRATCH"
uv build --wheel --sdist --out-dir "$SCRATCH/dist" "$ROOT" >/dev/null
echo "smoke: building open-eda-file-tools at $OPEN_EDA_COMMIT"
uv build --wheel --out-dir "$SCRATCH/dist" "$OPEN_EDA_DIR" >/dev/null

eda_wheel=$(find "$SCRATCH/dist" -maxdepth 1 -name 'open_eda_file_tools-*.whl' -print -quit)
longhaul_wheel=$(find "$SCRATCH/dist" -maxdepth 1 -name 'longhaul-*.whl' -print -quit)
sdist=$(find "$SCRATCH/dist" -maxdepth 1 -name 'longhaul-*.tar.gz' -print -quit)
[ -n "$eda_wheel" ] || fail "open-eda-file-tools wheel was not built"
[ -n "$longhaul_wheel" ] || fail "longhaul wheel was not built"
[ -n "$sdist" ] || fail "longhaul sdist was not built"

echo "smoke: installing into $SCRATCH/venv"
uv venv --python "$PYTHON" "$SCRATCH/venv" >/dev/null
uv pip install --python "$SCRATCH/venv/bin/python" "$eda_wheel" "$longhaul_wheel" >/dev/null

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

if [ ! -x "$RECIPE" ]; then
    echo "smoke: building the vendored RC reducer"
    cargo build --release --manifest-path \
        "$ROOT/vendor/spice-subckt-rc-reduce/Cargo.toml" >/dev/null
fi
[ -x "$RECIPE" ] || fail "the RC reducer was not built at $RECIPE"
echo "smoke: RC reducer located at $RECIPE"

export XDG_CACHE_HOME="$SCRATCH/core cache"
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

uv pip install --python "$SCRATCH/venv/bin/python" "${longhaul_wheel}[gui,plots]" >/dev/null
QT_QPA_PLATFORM=offscreen MPLCONFIGDIR="$SCRATCH/matplotlib" ./venv/bin/python - "$config" <<'PY'
import sys

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication

from longhaul.cli import main

app = QApplication([])
QTimer.singleShot(100, app.closeAllWindows)
assert main(["gui", "--config", sys.argv[1]]) == 0
print("smoke: the installed GUI starts with its extra")
PY

echo "smoke: clean install OK"
echo "smoke: artifacts: $SCRATCH"

#!/usr/bin/env bash
# Build a RHEL 8.10-compatible wheel (manylinux_2_28) in AlmaLinux 8.10.
#
# Wheels built on a newer host pick up newer glibc symbols (GLIBC_2.34+)
# and will not import on RHEL 8.10, so release wheels must go through this
# script. The Rust sysroot, CPython, and maturin are bind-mounted read-only;
# all three are verified by docker/build-wheel-in-container.sh to run on
# glibc 2.28, and the script checks the wheel tag, the maximum GLIBC symbol
# version, and that the extension imports inside the container.
#
# Overrides: RUST_SYSROOT, PYTHON_HOME, MATURIN_BIN, WHEEL_OUT, IMAGE.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"

IMAGE=${IMAGE:-open-eda-file-tools-wheel-el8:8.10}
OUT=${WHEEL_OUT:-"$ROOT/dist"}
mkdir -p "$OUT"

# Rust sysroot (real toolchain binaries, not rustup shims).
if [ -z "${RUST_SYSROOT:-}" ]; then
    if [ -x "$HOME/.cargo/bin/rustc" ]; then
        RUST_SYSROOT=$("$HOME/.cargo/bin/rustc" --print sysroot)
    else
        RUST_SYSROOT=$(rustc --print sysroot)
    fi
fi
[ -x "$RUST_SYSROOT/bin/cargo" ] || { echo "error: no cargo under $RUST_SYSROOT" >&2; exit 1; }

# CPython >= 3.14 that runs on glibc 2.28 (uv-managed builds qualify).
if [ -z "${PYTHON_HOME:-}" ]; then
    for cand in "$HOME"/.local/share/uv/python/cpython-3.15*-linux-x86_64-gnu \
                "$HOME"/.local/share/uv/python/cpython-3.14*-linux-x86_64-gnu; do
        if [ -x "$cand/bin/python3.15" ] || [ -x "$cand/bin/python3.14" ]; then
            PYTHON_HOME=$cand
            break
        fi
    done
fi
[ -n "${PYTHON_HOME:-}" ] || { echo "error: set PYTHON_HOME to a CPython >= 3.14 tree" >&2; exit 1; }
WHEEL_PYTHON=/opt/python/bin/python3.15
[ -x "$PYTHON_HOME/bin/python3.15" ] || WHEEL_PYTHON=/opt/python/bin/python3.14

# maturin (the .venv copy is static-pie and runs on glibc 2.28).
MATURIN_BIN=${MATURIN_BIN:-"$ROOT/.venv/bin/maturin"}
if [ ! -x "$MATURIN_BIN" ]; then
    MATURIN_BIN=$(command -v maturin || true)
fi
[ -n "$MATURIN_BIN" ] && [ -x "$MATURIN_BIN" ] || { echo "error: maturin not found (set MATURIN_BIN)" >&2; exit 1; }

echo "rust sysroot: $RUST_SYSROOT"
echo "python home:  $PYTHON_HOME ($WHEEL_PYTHON)"
echo "maturin:      $MATURIN_BIN"
echo "output:       $OUT"

docker build -f docker/build-wheel.Dockerfile -t "$IMAGE" .

# --network none: crates come from vendor/ and the toolchain from mounts.
docker run --rm --network none \
    -v "$ROOT:/src:ro" \
    -v "$OUT:/out" \
    -v "$RUST_SYSROOT:/opt/rust:ro" \
    -v "$PYTHON_HOME:/opt/python:ro" \
    -v "$MATURIN_BIN:/usr/local/bin/maturin:ro" \
    -e WHEEL_PYTHON="$WHEEL_PYTHON" \
    "$IMAGE"

ls -lh "$OUT"/*.whl

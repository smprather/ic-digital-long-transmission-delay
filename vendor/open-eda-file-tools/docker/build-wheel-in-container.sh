#!/usr/bin/env bash
# Build a RHEL 8.10-compatible wheel inside AlmaLinux 8.10 (glibc 2.28).
# Run via scripts/build-wheel-el8.sh, which bind-mounts the toolchain:
#   /opt/rust     rustc/cargo sysroot
#   /opt/python   CPython >= 3.14 (uv-managed CPython 3.15 here)
#   /usr/local/bin/maturin (static-pie, runs on glibc 2.28)
# and the checkout at /src (read-only) plus the output dir at /out.
# The wheel is built and checked in a fresh directory and copied to /out
# only after every gate passes, so /out keeps wheels already there (build
# each interpreter into the same WHEEL_OUT) and never receives a failed one.
set -euo pipefail

export PATH="/opt/rust/bin:/opt/python/bin:$PATH"
export CARGO_HOME=/tmp/cargo-home
export CARGO_TARGET_DIR=/tmp/target
export CARGO_NET_OFFLINE=true

PYTHON=${WHEEL_PYTHON:-/opt/python/bin/python3.15}
MATURIN=${MATURIN:-/usr/local/bin/maturin}

echo "os: $(cat /etc/redhat-release)"
echo "glibc: $(ldd --version | head -1)"
echo "python: $("$PYTHON" --version 2>&1)"
echo "cargo: $(cargo --version)"
echo "rustc: $(rustc --version)"
echo "maturin: $("$MATURIN" --version)"
echo "cc: $(cc --version | head -1)"

cd /src
build=/tmp/wheel-build
rm -rf "$build"
"$MATURIN" build --release --locked --offline \
    --interpreter "$PYTHON" \
    --compatibility manylinux_2_28 \
    --out "$build"

wheels=("$build"/*.whl)
if [ "${#wheels[@]}" -ne 1 ] || [ ! -f "${wheels[0]}" ]; then
    echo "error: expected one wheel in $build, found: ${wheels[*]}" >&2
    exit 1
fi
wheel=${wheels[0]}
case "$wheel" in
    *manylinux_2_28*) ;;
    *)
        echo "error: wheel is not tagged manylinux_2_28: $wheel" >&2
        exit 1
        ;;
esac
echo "wheel: $wheel"

# Verify the extension really only needs glibc <= 2.28, then load it.
smoke=/tmp/smoke
mkdir -p "$smoke"
"$PYTHON" - "$wheel" "$smoke" <<'PY'
import sys, zipfile
wheel, dest = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(wheel) as zf:
    for name in zf.namelist():
        if name.endswith(".so"):
            zf.extract(name, dest)
PY
so=$(echo "$smoke"/liberty_tools/_native*.so)
max_glibc=$(readelf -V "$so" | grep -oE 'GLIBC_[0-9.]+' | sort -Vu | tail -1)
echo "max glibc symbol: ${max_glibc:-none}"
if [ -n "$max_glibc" ] && [ "$(printf '2.28\n%s\n' "${max_glibc#GLIBC_}" | sort -V | tail -1)" != "2.28" ]; then
    echo "error: extension requires ${max_glibc}, newer than RHEL 8.10 glibc 2.28" >&2
    exit 1
fi

"$PYTHON" - "$so" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("_native", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(f"import ok: {sys.argv[1]}")
PY

# Stronger gate: pip must accept the manylinux_2_28 tag on this glibc 2.28
# system and the installed package must import. --no-deps --no-index keeps
# this offline (runtime dependencies are not needed to load _native).
"$PYTHON" -m venv /tmp/wheel-venv
/tmp/wheel-venv/bin/pip install --quiet --no-index --no-deps "$wheel"
# Run from /tmp, not /src: the checkout contains a host-built _native*.so
# that would shadow the installed wheel and require newer glibc symbols.
cd /tmp
site_packages=$(/tmp/wheel-venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
PYTHONPATH="$site_packages" "$PYTHON" -c \
    'import liberty_tools; print(f"package import ok: {liberty_tools.__file__}")'
cp "$wheel" /out/
echo "ok: /out/$(basename "$wheel")"

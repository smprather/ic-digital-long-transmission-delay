#!/usr/bin/env bash
# Re-fetch the bundled libxcb-cursor from EPEL 8 and check it against the pin.
#
#   scripts/fetch_xcb_cursor.sh
#
# Downloads xcb-util-cursor in an almalinux:8.10 container, checks the RPM's
# signature and both pinned sha256 sums (vendor/PINNED.md), then writes the
# library and its license to src/longhaul/gui/native/. Needs Docker and network
# access. A changed hash fails the script and writes nothing.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
DEST="$ROOT/src/longhaul/gui/native"
IMAGE=${IMAGE:-almalinux:8.10}
NEVRA=xcb-util-cursor-0.1.3-9.el8.x86_64
RPM_SHA256=0f24f2646e3b33c46d3c19d0d31c2246f1ca45352e7f1ea80d3c3563874bb369
LIB_SHA256=283f9e71cf0f8ed788a939384dca9333dbe455e8d87956b6529e6a1205cb9bca

command -v docker >/dev/null || { echo "fetch: docker is required" >&2; exit 1; }
OUT=$(mktemp -d "${TMPDIR:-/tmp}/xcb-cursor.XXXXXX")
trap 'rm -rf "$OUT"' EXIT

docker run --rm -v "$OUT:/out" -e NEVRA="$NEVRA" -e RPM_SHA256="$RPM_SHA256" \
    -e LIB_SHA256="$LIB_SHA256" -e HOST_ID="$(id -u):$(id -g)" "$IMAGE" bash -euo pipefail -c '
    trap "chown -R \"$HOST_ID\" /out" EXIT
    dnf install -y -q epel-release cpio >/dev/null
    dnf download -q --destdir /tmp/rpm "$NEVRA" 2>/dev/null \
        || dnf install -y -q --downloadonly --downloaddir /tmp/rpm "$NEVRA" >/dev/null
    rpm=/tmp/rpm/$NEVRA.rpm
    rpm --import /etc/pki/rpm-gpg/RPM-GPG-KEY-EPEL-8
    rpm -K "$rpm" | grep -q "digests signatures OK" || { rpm -K "$rpm"; exit 1; }
    echo "$RPM_SHA256  $rpm" | sha256sum -c --quiet
    mkdir /tmp/tree && cd /tmp/tree && rpm2cpio "$rpm" | cpio -idm --quiet
    echo "$LIB_SHA256  usr/lib64/libxcb-cursor.so.0.0.0" | sha256sum -c --quiet
    cp usr/lib64/libxcb-cursor.so.0.0.0 /out/libxcb-cursor.so.0
    cp usr/share/licenses/xcb-util-cursor/COPYING /out/COPYING.xcb-util-cursor
'

install -m 644 "$OUT/libxcb-cursor.so.0" "$DEST/libxcb-cursor.so.0"
install -m 644 "$OUT/COPYING.xcb-util-cursor" "$DEST/COPYING.xcb-util-cursor"
echo "fetch: $NEVRA checked and written to $DEST"

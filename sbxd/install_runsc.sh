#!/bin/bash
# Fetch gVisor (runsc and its helpers in gvisor-bin/) from the upstream gVisor release bucket and a static busybox
# for the image builder, into <dest>/bin (default: the repository root). Checks the release's sha512 file and
# busybox's sha256. x86_64 gets busybox.net's static build (pinned); on other architectures give BUSYBOX_URL and
# BUSYBOX_SHA256, or BUSYBOX_PATH (a static busybox already on disk, e.g. from a busybox-static package).
# usage: install_runsc.sh [dest dir]
#   env: GVISOR_RELEASE (default 20261116.0), BUSYBOX_URL + BUSYBOX_SHA256, BUSYBOX_PATH
set -euo pipefail
DEST=${1:-$(cd "$(dirname "$0")/.." && pwd)}/bin
REL=${GVISOR_RELEASE:-20261116.0}
ARCH=$(uname -m)
case "$ARCH" in x86_64|aarch64) ;; *) echo "gVisor ships x86_64 and aarch64 only (got $ARCH)" >&2; exit 1;; esac
URL=https://storage.googleapis.com/gvisor/releases/release/$REL/$ARCH
if [ "$ARCH" = x86_64 ]; then
  BUSYBOX_URL=${BUSYBOX_URL:-https://busybox.net/downloads/binaries/1.35.0-x86_64-linux-musl/busybox}
  BUSYBOX_SHA256=${BUSYBOX_SHA256:-6e123e7f3202a8c1e9b1f94d8941580a25135382b99e8d3e34fb858bba311348}
elif [ -z "${BUSYBOX_PATH:-}" ] && { [ -z "${BUSYBOX_URL:-}" ] || [ -z "${BUSYBOX_SHA256:-}" ]; }; then
  echo "on $ARCH set BUSYBOX_PATH, or BUSYBOX_URL and BUSYBOX_SHA256, to a static busybox" >&2; exit 1
fi
mkdir -p "$DEST/tools"
tmp=$(mktemp -d "$DEST/.install.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
curl -fsSL -o gvisor.tar.bz2 "$URL/gvisor.tar.bz2"
curl -fsSL -o gvisor.tar.bz2.sha512 "$URL/gvisor.tar.bz2.sha512"
sha512sum -c gvisor.tar.bz2.sha512
tar xjf gvisor.tar.bz2
rm -rf "$DEST/gvisor-bin"
mv runsc "$DEST/runsc"
mv gvisor-bin "$DEST/gvisor-bin"
if [ -n "${BUSYBOX_PATH:-}" ]; then
  cp "$BUSYBOX_PATH" busybox
else
  curl -fsSL -o busybox "$BUSYBOX_URL"
  echo "$BUSYBOX_SHA256  busybox" | sha256sum -c -
fi
mv busybox "$DEST/tools/busybox"
chmod 755 "$DEST/runsc" "$DEST"/gvisor-bin/* "$DEST/tools/busybox"
"$DEST/runsc" --version | head -1
echo "installed into $DEST"

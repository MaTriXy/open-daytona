#!/bin/bash
# Build the PyPI release of open-daytona: the sdist, a py3-none-any wheel (no binaries; `open-daytona up` installs
# runsc and busybox on its first run with sbxd/install_runsc.sh) and a py3-none-manylinux2014_x86_64 wheel that
# bundles them under open_daytona/_bin/, so `up` needs no download (NOTICE lists what is bundled and under which
# license):
#   _bin/runsc, _bin/gvisor-bin/*   the patched runsc release that sbxd/install_runsc.sh installs (its URL and sha256
#                                   are read from that script), every file checked against the FILES.sha256 inside
#   _bin/tools/busybox              busybox 1.35.0 built here from the release tarball, static, with the musl.cc
#                                   toolchain; the build is reproducible and its sha256 is pinned below
#   _bin/source/                    busybox's corresponding source (the release tarball, the .config, this script)
#                                   and the gVisor patches
#   _bin/licenses/                  gVisor's LICENSE, busybox's LICENSE (GPL-2.0), musl's COPYRIGHT
# The wheel's License-Expression is "Apache-2.0 AND GPL-2.0-only AND MIT"; the other two artifacts' is Apache-2.0.
# Then tests/wheel_check.py checks the three artifacts and twine checks their metadata.
#
# busybox is built from source rather than taken from busybox.net's binary because the configuration published beside
# that binary (binaries/1.35.0-x86_64-linux-musl/config) is that of a single-applet build and does not match it.
#
# usage: scripts/build_wheels.sh [out dir, default ./dist]
#   needs: Linux x86_64, python3 3.9+ with venv, curl, git, make, a host C compiler (busybox's build tools),
#          sha256sum/sha512sum, network access
#   work dir: ./tmp/wheel-build (downloads are cached there, about 500 MB with the toolchain unpacked)
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
out=$(mkdir -p "${1:-$root/dist}" && cd "${1:-$root/dist}" && pwd)
work=$root/tmp/wheel-build
dl=$work/downloads
[ "$(uname -s)-$(uname -m)" = Linux-x86_64 ] || { echo "build on Linux x86_64 (busybox is built here)" >&2; exit 2; }

pin() { sed -n "s/^$1=\([^ ]*\).*/\1/p" "$2" | head -1; }
label=$(pin LABEL "$root/sbxd/install_runsc.sh")
runsc_url=$(pin PATCHED_URL "$root/sbxd/install_runsc.sh"); runsc_url=${runsc_url//\$LABEL/$label}
runsc_sha256=$(pin PATCHED_SHA256 "$root/sbxd/install_runsc.sh")
gvisor_commit=$(pin commit "$root/scripts/build_runsc_patched.sh")
[ -n "$label" ] && [ -n "$runsc_sha256" ] && [ -n "$gvisor_commit" ] || { echo "cannot read the runsc pins" >&2; exit 1; }
busybox_url=https://busybox.net/downloads/busybox-1.35.0.tar.bz2
busybox_src_sha256=faeeb244c35a348a334f4a59e44626ee870fb07b6884d68c10ae8bc19f83a694
busybox_sha256=c8211eaaf7a7ec01c07019e27a5013f0e682f71e946b9ae970c36ab31d3877ed   # the binary build_busybox makes
musl_url=https://musl.cc/x86_64-linux-musl-cross.tgz   # GCC 11.2.1, musl 1.2.2-git-50-gb76f37fd
musl_sha512=52abd1a56e670952116e35d1a62e048a9b6160471d988e16fa0e1611923dd108a581d2e00874af5eb04e4968b1ba32e0eb449a1f15c3e4d5240ebe09caf5a9f3
musl_copyright_url="https://git.musl-libc.org/cgit/musl/plain/COPYRIGHT?id=b76f37fd5625d038141b52184956fb4b7838e9a5"
musl_copyright_sha256=f9bc4423732350eb0b3f7ed7e91d530298476f8fec0c6c427a1c04ade22655af
gvisor_license_url=https://raw.githubusercontent.com/google/gvisor/$gvisor_commit/LICENSE
gvisor_license_sha256=0fbab5c58efbdf6d31e8085214f2dd821659c03d73cff3ed2b08e98826ea1cd9
plat=manylinux2014_x86_64

# fetch <url> <algo> <hash> <name>: download into $dl once, checked every time
fetch() {
  local f=$dl/$4
  if [ ! -f "$f" ] || ! echo "$3  $f" | "$2sum" -c --quiet - 2>/dev/null; then
    curl -fsSL -o "$f.part" "$1"
    echo "$3  $f.part" | "$2sum" -c --quiet -
    mv "$f.part" "$f"
  fi
  echo "$f"
}

build_busybox() {  # <source tarball> <toolchain dir> <build dir>: leaves <build dir>/busybox-1.35.0/busybox
  local cc=$2/bin/x86_64-linux-musl-
  rm -rf "$3"; mkdir -p "$3"
  tar xjf "$1" -C "$3"
  (
    cd "$3/busybox-1.35.0"
    export SOURCE_DATE_EPOCH=1642445822 KCONFIG_NOTIMESTAMP=1   # no build date in the binary or the .config
    make -s CROSS_COMPILE="$cc" defconfig > /dev/null
    sed -i 's/^# CONFIG_STATIC is not set$/CONFIG_STATIC=y/' .config
    make -s CROSS_COMPILE="$cc" oldconfig < /dev/null > /dev/null
    grep -qx CONFIG_STATIC=y .config
    make -s -j"$(nproc)" CROSS_COMPILE="$cc" busybox > ../build.log 2>&1 || { tail -30 ../build.log >&2; exit 1; }
  )
}

mkdir -p "$dl"
runsc_tgz=$(fetch "$runsc_url" sha256 "$runsc_sha256" "runsc-$label-amd64.tar.gz")
busybox_tbz=$(fetch "$busybox_url" sha256 "$busybox_src_sha256" busybox-1.35.0.tar.bz2)
musl_tgz=$(fetch "$musl_url" sha512 "$musl_sha512" x86_64-linux-musl-cross.tgz)
musl_copyright=$(fetch "$musl_copyright_url" sha256 "$musl_copyright_sha256" musl-COPYRIGHT)
gvisor_license=$(fetch "$gvisor_license_url" sha256 "$gvisor_license_sha256" gvisor-LICENSE)

# busybox, from source
if [ ! -x "$work/x86_64-linux-musl-cross/bin/x86_64-linux-musl-gcc" ]; then
  rm -rf "$work/x86_64-linux-musl-cross"; tar xzf "$musl_tgz" -C "$work"
fi
build_busybox "$busybox_tbz" "$work/x86_64-linux-musl-cross" "$work/busybox"
bb=$work/busybox/busybox-1.35.0
echo "$busybox_sha256  $bb/busybox" | sha256sum -c --quiet - || {
  echo "the busybox build differs from the pinned one ($(sha256sum "$bb/busybox" | cut -c1-64))" >&2; exit 1; }

# the bundle
bundle=$work/bundle
rm -rf "$bundle"; mkdir -p "$bundle/tools" "$bundle/source/gvisor-patches" "$bundle/licenses"
tar xzf "$runsc_tgz" -C "$bundle"
(cd "$bundle" && sha256sum -c --quiet FILES.sha256 && rm FILES.sha256)
install -m 755 "$bb/busybox" "$bundle/tools/busybox"
install -m 644 "$busybox_tbz" "$bundle/source/busybox-1.35.0.tar.bz2"
install -m 644 "$bb/.config" "$bundle/source/busybox-1.35.0.config"
install -m 644 "$root/scripts/build_wheels.sh" "$bundle/source/build_wheels.sh"
install -m 644 "$root"/patches/*.patch "$bundle/source/gvisor-patches/"
install -m 644 "$bb/LICENSE" "$bundle/licenses/busybox-LICENSE"
install -m 644 "$musl_copyright" "$bundle/licenses/musl-COPYRIGHT"
install -m 644 "$gvisor_license" "$bundle/licenses/gvisor-LICENSE"
chmod -R u=rwX,go=rX "$bundle"   # modes as the wheel records them, whatever the umask
chmod 755 "$bundle/runsc" "$bundle"/gvisor-bin/* "$bundle/tools/busybox"

# build trees: the package's files as tracked by git, plus NOTICE
copy_tree() {
  rm -rf "$1"; mkdir -p "$1"
  (cd "$root" && { git ls-files pyproject.toml LICENSE NOTICE client sbxd gateway; echo NOTICE; } | sort -u \
     | tar -cf - -T -) | tar -C "$1" -xf -
}
python3 -m venv "$work/venv"
"$work/venv/bin/pip" install -q build==1.2.2.post1 twine==6.1.0
echo "setuptools==80.9.0" > "$work/constraints.txt"
export PIP_CONSTRAINT=$work/constraints.txt   # the isolated build environment's setuptools
SOURCE_DATE_EPOCH=$(git -C "$root" log -1 --format=%ct)
export SOURCE_DATE_EPOCH
rm -rf "$work/out"; mkdir -p "$work/out"

copy_tree "$work/tree-any"
"$work/venv/bin/python" -m build --sdist --wheel --outdir "$work/out" "$work/tree-any" > "$work/build-any.log"

copy_tree "$work/tree-plat"
cp -a "$bundle" "$work/tree-plat/client/open_daytona/_bin"
python3 - "$work/tree-plat/pyproject.toml" <<'EOF'
import sys
p = sys.argv[1]
s = open(p).read()
for a, b in (('license = "Apache-2.0"', 'license = "Apache-2.0 AND GPL-2.0-only AND MIT"'),
             ('license-files = ["LICENSE", "NOTICE"]',
              'license-files = ["LICENSE", "NOTICE", "client/open_daytona/_bin/licenses/*"]')):
    assert s.count(a) == 1, a
    s = s.replace(a, b)
open(p, "w").write(s)
EOF
"$work/venv/bin/python" -m build --wheel --outdir "$work/out" -C--build-option=--plat-name="$plat" \
  "$work/tree-plat" > "$work/build-plat.log"

version=$(sed -n 's/^version = "\(.*\)"/\1/p' "$root/pyproject.toml")
for f in "open_daytona-$version.tar.gz" "open_daytona-$version-py3-none-any.whl" \
         "open_daytona-$version-py3-none-$plat.whl"; do
  cp "$work/out/$f" "$out/$f"
done
python3 -I "$root/tests/wheel_check.py" "$out" "$version" --runsc-tarball "$runsc_tgz" --busybox-sha256 "$busybox_sha256" \
  --busybox-source-sha256 "$busybox_src_sha256"
"$work/venv/bin/twine" check --strict "$out/open_daytona-$version"*
echo "built into $out"

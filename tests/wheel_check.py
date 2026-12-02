"""Check the three release artifacts scripts/build_wheels.sh builds: the sdist, the py3-none-any wheel and the
py3-none-manylinux2014_x86_64 wheel.

- names, wheel tags, versions and License-Expression; every file under PyPI's 100 MB limit
- the any wheel and the sdist carry no _bin/; the platform wheel holds the any wheel's files plus _bin/ and nothing else
- in the platform wheel: runsc and gvisor-bin/* byte for byte the files of the pinned runsc tarball (its sha256 is read
  from sbxd/install_runsc.sh, the files' from the FILES.sha256 inside it), tools/busybox and the busybox source tarball
  at their pinned sha256s, every program executable, the licenses and the source present, NOTICE in the dist-info

usage: python3 tests/wheel_check.py <dist dir> <version> --runsc-tarball <tar.gz> --busybox-sha256 <hex>
                                    --busybox-source-sha256 <hex>
"""
import argparse, hashlib, io, os, re, sys, tarfile, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIMIT = 100 * 10**6
PLAT = "manylinux2014_x86_64"
B = "open_daytona/_bin/"
fails = []


def check(name, ok, detail=""):
    print("%-72s %s %s" % (name, "PASS" if ok else "FAIL", "" if ok else detail), flush=True)
    if not ok:
        fails.append(name)


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def meta(z, name):
    info = [n for n in z.namelist() if n.endswith(".dist-info/" + name)]
    return z.read(info[0]).decode() if info else ""


def field(text, key):
    return [line.split(": ", 1)[1] for line in text.splitlines() if line.startswith(key + ": ")]


ap = argparse.ArgumentParser()
ap.add_argument("dist")
ap.add_argument("version")
ap.add_argument("--runsc-tarball", required=True)
ap.add_argument("--busybox-sha256", required=True)
ap.add_argument("--busybox-source-sha256", required=True)
a = ap.parse_args()

v = a.version
paths = {k: os.path.join(a.dist, n) for k, n in (("sdist", "open_daytona-%s.tar.gz" % v),
                                                 ("any", "open_daytona-%s-py3-none-any.whl" % v),
                                                 ("plat", "open_daytona-%s-py3-none-%s.whl" % (v, PLAT)))}
for k, p in paths.items():
    check("%s exists" % os.path.basename(p), os.path.exists(p))
if fails:
    sys.exit(1)
for k, p in paths.items():
    size = os.path.getsize(p)
    print("  %-56s %6.1f MB" % (os.path.basename(p), size / 1e6))
    check("%s under PyPI's 100 MB" % k, size < LIMIT, size)

anyz, platz = zipfile.ZipFile(paths["any"]), zipfile.ZipFile(paths["plat"])
for k, z, tag, lic in (("any", anyz, "py3-none-any", "Apache-2.0"),
                       ("plat", platz, "py3-none-" + PLAT, "Apache-2.0 AND GPL-2.0-only AND MIT")):
    w, m = meta(z, "WHEEL"), meta(z, "METADATA")
    check("%s: WHEEL tag %s" % (k, tag), field(w, "Tag") == [tag], field(w, "Tag"))
    check("%s: version %s" % (k, v), field(m, "Version") == [v], field(m, "Version"))
    check("%s: License-Expression %s" % (k, lic), field(m, "License-Expression") == [lic], field(m, "License-Expression"))
    check("%s: NOTICE and LICENSE in the dist-info" % k,
          all(any(n.endswith(".dist-info/licenses/" + f) for n in z.namelist()) for f in ("LICENSE", "NOTICE")))
    z.testzip()

with tarfile.open(paths["sdist"]) as t:
    names = t.getnames()
check("sdist: no _bin/", not any("/_bin/" in n for n in names))
check("sdist: NOTICE, LICENSE, pyproject.toml, install_runsc.sh",
      all(any(n.endswith(f) for n in names) for f in ("/NOTICE", "/LICENSE", "/pyproject.toml", "/install_runsc.sh")))

pkg = lambda z: {n for n in z.namelist() if ".dist-info/" not in n}
check("any wheel: no _bin/", not any(n.startswith(B) for n in anyz.namelist()))
extra = pkg(platz) - pkg(anyz)
check("platform wheel = any wheel's files + _bin/", pkg(anyz) <= pkg(platz) and all(n.startswith(B) for n in extra),
      sorted(pkg(anyz) - pkg(platz)) + sorted(n for n in extra if not n.startswith(B)))
check("platform wheel: same bytes as the any wheel outside _bin/",
      all(anyz.read(n) == platz.read(n) for n in pkg(anyz)))

# runsc: the pinned tarball, and the wheel's copy of each file in it
pinned = re.search(r"^PATCHED_SHA256=([0-9a-f]{64})", open(os.path.join(ROOT, "sbxd/install_runsc.sh")).read(), re.M)
tgz = open(a.runsc_tarball, "rb").read()
check("runsc tarball at install_runsc.sh's sha256", pinned and sha256(tgz) == pinned.group(1))
want = {}
with tarfile.open(fileobj=io.BytesIO(tgz)) as t:
    files = {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}
for line in files.pop("FILES.sha256").decode().splitlines():
    h, name = line.split(None, 1)
    want[name.lstrip("*").lstrip("./")] = h
check("tarball files match its FILES.sha256", {n: sha256(b) for n, b in files.items()} == want)
for name, h in sorted(want.items()):
    data = platz.read(B + name) if B + name in platz.namelist() else b""
    mode = platz.getinfo(B + name).external_attr >> 16 if data else 0
    check("  _bin/%s: sha256 and mode 755 (%.1f MB)" % (name, len(data) / 1e6), sha256(data) == h and mode & 0o777 == 0o755,
          (sha256(data)[:12], oct(mode)))

bb = platz.read(B + "tools/busybox")
check("_bin/tools/busybox at the pinned sha256, mode 755", sha256(bb) == a.busybox_sha256
      and (platz.getinfo(B + "tools/busybox").external_attr >> 16) & 0o777 == 0o755, sha256(bb))
check("_bin/tools/busybox is a static x86_64 ELF (no interpreter)", bb[:4] == b"\x7fELF" and bb[18] == 62
      and b"/lib/ld-" not in bb[:4096])
check("_bin/source/busybox-1.35.0.tar.bz2 at the pinned sha256",
      sha256(platz.read(B + "source/busybox-1.35.0.tar.bz2")) == a.busybox_source_sha256)
cfg = platz.read(B + "source/busybox-1.35.0.config").decode()
check("_bin/source/busybox-1.35.0.config: 1.35.0, static", "Busybox version: 1.35.0" in cfg and "\nCONFIG_STATIC=y\n" in cfg)
for f in ["source/build_wheels.sh", "licenses/busybox-LICENSE", "licenses/gvisor-LICENSE", "licenses/musl-COPYRIGHT"] + [
        "source/gvisor-patches/" + p for p in sorted(os.listdir(os.path.join(ROOT, "patches")))]:
    check("_bin/%s present" % f, B + f in platz.namelist())
check("busybox-LICENSE is the GPL v2", b"GNU GENERAL PUBLIC LICENSE" in platz.read(B + "licenses/busybox-LICENSE")
      and b"Version 2, June 1991" in platz.read(B + "licenses/busybox-LICENSE"))
check("_bin/ holds nothing else", {n[len(B):] for n in extra} - set(want) - {
    "tools/busybox", "source/busybox-1.35.0.tar.bz2", "source/busybox-1.35.0.config", "source/build_wheels.sh",
    "licenses/busybox-LICENSE", "licenses/gvisor-LICENSE", "licenses/musl-COPYRIGHT"} - {
    "source/gvisor-patches/" + p for p in os.listdir(os.path.join(ROOT, "patches"))} == set())

print("wheel_check: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

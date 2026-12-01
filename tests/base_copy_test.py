"""build_image's base from the image cache (sbxd.base_from_cache) is a copy, never hard links: gVisor passes each
file's host link count into the sandbox, so a hard-link copy showed every file of a built image with 2 links where
Docker shows 1, and a verifier that refuses hard-linked files rejected the image. Runs anywhere, no sandbox.

usage: python3 tests/base_copy_test.py
"""
import os, shutil, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sbxd"))
import sbxd  # noqa: E402

W = tempfile.mkdtemp(prefix="base-copy-test-")
fails = []


def check(name, ok, detail=""):
    print("%-52s %s %s" % (name, "PASS" if ok else "FAIL", detail if not ok else ""), flush=True)
    if not ok:
        fails.append(name)


class Images:
    def cached_base(self, ref):
        return ("k1", {"image_config": {"WorkingDir": "/app"}}) if ref == "img:1" else (None, None)

    def rootfs(self, key):
        return os.path.join(W, "cache", key, "rootfs")

    def owners(self, key):
        return [[1000, 1000, 0o644, "/home/u/file"]]


class Srv:
    images = Images()


try:
    src = Images().rootfs("k1")
    os.makedirs(os.path.join(src, "etc"))
    os.makedirs(os.path.join(src, "tests/meta/data"))
    for p in ("etc/os-release", "tests/meta/data/eval.npz"):
        with open(os.path.join(src, p), "w") as f:
            f.write("x")
    sbxd.SRV = Srv()
    sbxd.builder.ENV_OUTSIDE = False
    base = os.path.join(W, "work", "base")
    os.makedirs(os.path.dirname(base))
    r = sbxd.base_from_cache("img:1", base, os.path.join(W, "build.log"))
    check("a cached base is used", bool(r) and r["rc"] == 0 and r["uri"] == "cache:k1", r)
    check("owners and config come with it", bool(r) and r["owners"] == {"/home/u/file": (1000, 1000, 0o644)}
          and r["config"].get("WorkingDir") == "/app", r)
    for p in ("etc/os-release", "tests/meta/data/eval.npz"):
        a, b = os.stat(os.path.join(src, p)), os.stat(os.path.join(base, p))
        check("%s: one link, its own inode" % p, b.st_nlink == 1 and a.st_ino != b.st_ino,
              "nlink=%d same_inode=%s" % (b.st_nlink, a.st_ino == b.st_ino))
    check("an uncached base -> None (the caller pulls)",
          sbxd.base_from_cache("img:2", os.path.join(W, "work", "b2"), os.path.join(W, "build.log")) is None)
finally:
    shutil.rmtree(W, ignore_errors=True)
print("base_copy_test: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

"""A sandbox's writable layer holds disk_gb for the sandbox, plus the image's owned files that start copies up, plus
the file API's reserve; a file write that meets a full disk frees the reserve once and writes again. No gVisor or
node needed (runsc calls are recorded, not run).

usage: python3 tests/disk_test.py
"""
import os, sys, tempfile, types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sbxd"))
import sbxd  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print("%-66s %s %s" % (name, "PASS" if ok else "FAIL", detail if not ok else ""), flush=True)
    if not ok:
        fails.append(name)


W = tempfile.mkdtemp(prefix="disk-test-")
sbxd.SRV = types.SimpleNamespace(runsc="runsc", job_dir=W, nvproxy_flags=[],
                                 a=types.SimpleNamespace(platform="systrap"))


def overlay(meta):
    sb = types.SimpleNamespace(meta=dict(meta, gpus=0, net_mode="private"), d=W, state_dir=W,
                               np_sock=lambda: os.path.join(W, "np.sock"))
    a = sbxd.Sandbox.R(sb, "run", "--bundle", W, "cid")
    return [x for x in a if x.startswith("--overlay2=")]


img = {"owners_file_bytes": 3 * (1 << 20) + 5, "owners_n": 100}
m = sbxd.disk_meta(img, 10, 16)
# 3 MiB + 5 bytes of owned files and 100 entries of page rounding (400 KiB): 4 MiB, rounded up
check("owned files and their page rounding round up to whole MiB", m["owned_mb"] == 4, m)
check("the layer is disk_gb + owned + reserve, in MiB", overlay(m) == ["--overlay2=root:dir=%s,size=%dm" % (
    os.path.join(W, "upper"), 10 * 1024 + 4 + 16)], overlay(m))
check("an image with no owned files and no reserve gets disk_gb exactly",
      sbxd.layer_mb(sbxd.disk_meta({}, 10, 0)) == 10 * 1024)
check("a sandbox made before these fields (and a build sandbox) keeps disk_gb",
      overlay({"disk_gb": 200}) == ["--overlay2=root:dir=%s,size=%dm" % (os.path.join(W, "upper"), 200 * 1024)])


class FakeSandbox(sbxd.Sandbox):
    """put_file and fill_reserve against scripted runsc results: each runsc call pops the next result."""

    def __init__(self, results, reserve_mb=16):
        self.meta = {"id": "t", "disk_gb": 1, "disk_reserve_mb": reserve_mb, "env": {}, "gpus": 0,
                     "net_mode": "private"}
        self.id, self.d, self.state_dir, self.cid = "t", W, W, "cid"
        self.results, self.calls, self.lost = list(results), [], None

    def np_sock(self):
        return os.path.join(W, "np.sock")

    def save(self):
        pass

    def alive(self):
        return True


def run_with(sb):
    def fake_run(cmd, timeout=600, input=None, env=None, outfile=None):
        tail = cmd[cmd.index("cid") + 1:]
        sb.calls.append((tail, input))
        return sb.results.pop(0)
    return fake_run


OK = {"rc": 0, "out": ""}
FULL = {"rc": 1, "out": "cat: write error: No space left on device\n"}
real_run = sbxd.builder.run
try:
    sb = FakeSandbox([OK])
    sbxd.builder.run = run_with(sb)
    sb.fill_reserve()
    cmd, _ = sb.calls[0]
    check("start writes 16 MiB of zeros at the reserve path",
          cmd[:2] == ["/bin/sh", "-c"] and cmd[-2:] == [sbxd.DISK_RESERVE_PATH, str(16 << 20)], cmd)

    sb = FakeSandbox([{"rc": 127, "out": "sh: not found"}])
    sbxd.builder.run = run_with(sb)
    sb.fill_reserve()
    check("an image that cannot write the reserve keeps it as free disk", sb.meta["disk_reserve_mb"] == 0, sb.meta)

    sb = FakeSandbox([FULL, OK, OK])
    sbxd.builder.run = run_with(sb)
    sb.put_file("/tests/test.sh", b"echo hi\n", "root")
    seq = [c[0][0] if c[0][0] != "/bin/sh" else "write" for c in sb.calls]
    check("a write that meets a full disk frees the reserve and writes again", seq == ["write", "rm", "write"], seq)
    check("the rm names the reserve path", sb.calls[1][0] == ["rm", "-f", sbxd.DISK_RESERVE_PATH], sb.calls[1])
    check("the second write sends the same bytes", sb.calls[2][1] == b"echo hi\n")
    check("the release is recorded", bool(sb.meta.get("disk_reserve_released")))

    sb.results = [FULL]
    try:
        sb.put_file("/tests/big", b"x" * 100, "root")
        check("once the reserve is gone, a full disk fails the write (500)", False, "no error")
    except sbxd.ApiError as e:
        check("once the reserve is gone, a full disk fails the write (500)", e.code == 500 and len(sb.calls) == 4,
              (e.code, len(sb.calls)))

    sb = FakeSandbox([{"rc": 1, "out": "sh: can't create /proc/x: Permission denied\n"}])
    sbxd.builder.run = run_with(sb)
    try:
        sb.put_file("/proc/x", b"x", "root")
    except sbxd.ApiError:
        pass
    check("another write failure leaves the reserve alone", len(sb.calls) == 1 and "disk_reserve_released" not in sb.meta)

    sb = FakeSandbox([FULL], reserve_mb=0)
    sbxd.builder.run = run_with(sb)
    try:
        sb.put_file("/tests/test.sh", b"x", "root")
    except sbxd.ApiError:
        pass
    check("with --disk-reserve-mb 0 a full disk fails the write at once", len(sb.calls) == 1)
finally:
    sbxd.builder.run = real_run

print("disk: %s" % ("passed" if not fails else "FAILED: %s" % fails))
sys.exit(1 if fails else 0)

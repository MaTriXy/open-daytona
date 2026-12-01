"""The daemon's --platform reaches every runsc call of a sandbox, GPU sandboxes stay on systrap under kvm, and
--platform kvm without a usable /dev/kvm stops the daemon at start. No gVisor, KVM or node needed.

usage: python3 tests/platform_test.py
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


W = tempfile.mkdtemp(prefix="platform-test-")


def argv(platform, gpus=0):
    """The argv Sandbox.R builds for `runsc run` under a daemon started with --platform <platform>."""
    sbxd.SRV = types.SimpleNamespace(runsc="runsc", job_dir=W, nvproxy_flags=[], a=types.SimpleNamespace(platform=platform))
    sb = types.SimpleNamespace(meta={"disk_gb": 10, "gpus": gpus, "net_mode": "private"}, d=W, state_dir=W,
                               np_sock=lambda: os.path.join(W, "np.sock"))
    return sbxd.Sandbox.R(sb, "run", "--bundle", W, "cid")


def platforms(a):
    return [x for x in a if x.startswith("--platform")]


for p in ("systrap", "kvm", "auto"):
    a = argv(p)
    check("--platform %s: runsc run gets --platform=%s once" % (p, p), platforms(a) == ["--platform=" + p], a)
    check("--platform %s: it comes before the subcommand" % p, a.index("--platform=" + p) < a.index("run"), a)
check("--platform kvm: a GPU sandbox runs on systrap", platforms(argv("kvm", gpus=1)) == ["--platform=systrap"],
      argv("kvm", gpus=1))
check("--platform auto: a GPU sandbox is left to gVisor's auto", platforms(argv("auto", gpus=1)) == ["--platform=auto"])

missing = os.path.join(W, "no-kvm")
try:
    sbxd.check_platform("kvm", missing)
    check("--platform kvm without the device stops the daemon", False, "no SystemExit")
except SystemExit as e:
    check("--platform kvm without the device stops the daemon", "no-kvm" in str(e), str(e))
unusable = os.path.join(W, "kvm-ro")
open(unusable, "w").close()
os.chmod(unusable, 0o400)
try:
    sbxd.check_platform("kvm", unusable)
    ok = os.getuid() == 0  # root opens it anyway
except SystemExit:
    ok = True
check("--platform kvm with a read-only device stops the daemon", ok)
usable = os.path.join(W, "kvm-rw")
open(usable, "w").close()
try:
    sbxd.check_platform("kvm", usable)
    sbxd.check_platform("systrap", missing)
    sbxd.check_platform("auto", missing)
    check("a usable device, systrap and auto start", True)
except SystemExit as e:
    check("a usable device, systrap and auto start", False, str(e))

print("platform: %s" % ("passed" if not fails else "FAILED: %s" % fails))
sys.exit(1 if fails else 0)

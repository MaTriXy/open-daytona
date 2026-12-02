"""SIGSEGV codes in a sandbox (patches/segv-maperr-unmapped.patch). A program in the sandbox faults four ways and
reports the si_code its SA_SIGINFO handler receives; each must be what Linux gives: a read, a write and an instruction
fetch at an unmapped address are SEGV_MAPERR (1), a write to a PROT_READ page SEGV_ACCERR (2). Under --platform kvm a
runsc without the patch reports the unmapped write and fetch as SEGV_ACCERR, and valgrind, which grows a program's
stack only on SEGV_MAPERR, then kills every program it runs at start ("Bad permissions for mapped region"). systrap
gives the right codes with or without the patch, so there the test guards against a regression.

Needs a running daemon or gateway: SBX_URL (default http://127.0.0.1:8790) and SBX_TOKEN or SBX_TOKEN_FILE, as
client/sbxclient.py reads them; IMAGE (default python:3.12-slim) is any x86_64 image with python3. The platform is the
daemon's (--platform).
usage: python3 tests/segv_code_test.py          Exit 0 only if every code matches.
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import Client  # noqa: E402

# Each case runs in its own process; the handler exits with 100 + si_code. The unmapped page is the middle one of
# three, so no later small mapping lands in the hole.
PROBE = r'''
import ctypes, os, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
class SigInfo(ctypes.Structure):
    _fields_ = [("signo", ctypes.c_int), ("errno", ctypes.c_int), ("code", ctypes.c_int)]
Handler = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(SigInfo), ctypes.c_void_p)
class SigAction(ctypes.Structure):  # glibc x86_64 struct sigaction
    _fields_ = [("handler", Handler), ("mask", ctypes.c_ulong * 16), ("flags", ctypes.c_int),
                ("restorer", ctypes.c_void_p)]
def on_segv(sig, info, ctx):
    os._exit(100 + info.contents.code)
h = Handler(on_segv)
sa = SigAction(handler=h, flags=4)  # SA_SIGINFO
assert libc.sigaction(11, ctypes.byref(sa), None) == 0
page = 4096
base = libc.mmap(None, 3 * page, 3, 0x22, -1, 0)  # PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANONYMOUS
assert base not in (None, ctypes.c_void_p(-1).value)
hole = base + page
ro = libc.mmap(None, page, 1, 0x22, -1, 0)  # PROT_READ
jump = ctypes.CFUNCTYPE(None)(hole)  # made before the munmap: libffi may map a page for it, which could fill the hole
assert libc.munmap(hole, page) == 0
case = sys.argv[1]
if case == "read_unmapped":
    ctypes.string_at(hole, 1)
elif case == "write_unmapped":
    ctypes.memset(hole, 1, 1)
elif case == "exec_unmapped":
    jump()
elif case == "write_readonly":
    ctypes.memset(ro, 1, 1)
os._exit(3)  # no fault
'''
WANT = {"read_unmapped": 1, "write_unmapped": 1, "exec_unmapped": 1, "write_readonly": 2}

c = Client()
sb = c.create(image=os.environ.get("IMAGE", "python:3.12-slim"), cpu=1, memory=1, disk_gb=1,
              labels={"suite": "segv-code-test"})
got = {}
try:
    c.put(sb["id"], "/tmp/segv_probe.py", PROBE.encode())
    for case in WANT:
        rc, out = c.exec(sb["id"], "python3 /tmp/segv_probe.py %s" % case, timeout=60)
        got[case] = rc - 100 if isinstance(rc, int) and rc >= 100 else "rc=%s %s" % (rc, out.strip()[-200:])
finally:
    c.delete(sb["id"])
ok = got == WANT
print("segv_code  %s  %s" % ("PASS" if ok else "FAIL", "  ".join(
    "%s=%s(want %d)" % (k, got.get(k), v) for k, v in WANT.items())))
sys.exit(0 if ok else 1)

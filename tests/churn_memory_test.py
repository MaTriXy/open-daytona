"""Freed memory under churn (patches/recycle-small-waste.patch). PROCS forked processes each malloc 448 KiB, write
every page and free it, for SECS seconds, with glibc set to serve the block from the brk heap and to trim it on free:
the heap grows and shrinks by brk around a thousand times a second per process, which is what forked NumPy decoders
did with their temporaries in FantasticML's chip-macro-placement-search (strace: 24,263 brk calls in 20 s from one
decoder, nothing else). Each process holds at most 448 KiB at a time. A private anonymous fault allocates the
hugepage-aligned range around it; on a runsc whose uncommitted allocations recycle freed pages only up to 256 KiB
those allocations always take fresh pages, and with enough processes the pages are freed faster than the releaser
decommits them: the sandbox's committed memory climbed by about a GB a second with 54 such decoders on 48 cores. The check passes when the sandbox's committed-memory peak (the daemon's mem_enforced_peak_bytes) stays under
LIMIT_MB.

Needs a running daemon or gateway: SBX_URL (default http://127.0.0.1:8790) and SBX_TOKEN or SBX_TOKEN_FILE, as
client/sbxclient.py reads them; IMAGE (default python:3.12-slim) is any image with python3.
usage: python3 tests/churn_memory_test.py          Exit 0 only if the check passes.
  env: PROCS (default 48), SECS (default 60), LIMIT_MB (default 4096)
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import Client  # noqa: E402

PROCS, SECS, LIMIT_MB = int(os.environ.get("PROCS", 48)), int(os.environ.get("SECS", 60)), int(os.environ.get("LIMIT_MB", 4096))
CHURN = r'''
import ctypes, os, sys, time
procs, secs = int(sys.argv[1]), float(sys.argv[2])
libc = ctypes.CDLL(None)
libc.malloc.restype = ctypes.c_void_p
libc.malloc.argtypes = [ctypes.c_size_t]
libc.free.argtypes = [ctypes.c_void_p]
libc.mallopt(-3, 1 << 30)    # M_MMAP_THRESHOLD: serve the block from the brk heap
libc.mallopt(-1, 128 << 10)  # M_TRIM_THRESHOLD: give it back with brk on free
n = 448 << 10
kids = []
for k in range(procs):
    pid = os.fork()
    if pid == 0:
        end, rounds = time.time() + secs, 0
        while time.time() < end:
            p = libc.malloc(n)
            for i in range(0, n, 4096):
                ctypes.memset(p + i, 1, 1)
            libc.free(p)
            rounds += 1
        os.write(1, b"%d\n" % rounds)
        os._exit(0)
    kids.append(pid)
for p in kids:
    os.waitpid(p, 0)
print("churn ok")
'''

c = Client()
sb = c.create(image=os.environ.get("IMAGE", "python:3.12-slim"), cpu=PROCS, memory=64, disk_gb=4,
              labels={"suite": "churn-memory-test"})
try:
    c.put(sb["id"], "/tmp/churn.py", CHURN.encode())
    rc, out = c.exec(sb["id"], "python3 /tmp/churn.py %d %d" % (PROCS, SECS), timeout=SECS + 300)
    peak = c.info(sb["id"]).get("mem_enforced_peak_bytes") or 0
finally:
    c.delete(sb["id"])
rounds = sum(int(x) for x in out.split() if x.isdigit())
ok = rc == 0 and "churn ok" in out and 0 < peak < LIMIT_MB << 20
print("churn_memory  %s  rc=%s peak_committed_mb=%d limit_mb=%d procs=%d secs=%d rounds=%d" % (
    "PASS" if ok else "FAIL", rc, peak >> 20, LIMIT_MB, PROCS, SECS, rounds))
sys.exit(0 if ok else 1)

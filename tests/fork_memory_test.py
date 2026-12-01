"""Forked workers' memory in a sandbox (patches/cow-break-page-granular.patch). A parent writes every page of a
512 MiB heap, forks 8 children, and each child writes one byte every 64 KiB of it, then holds its copy for 3 s. Linux
copies the written 4 KiB pages, about 1.5x the heap in all (about 770 MB measured natively); upstream gVisor copies
the 2 MiB around each written page, so every child holds a full copy, about 9x (4.7 GB). The check passes when the
sandbox's committed-memory peak (the daemon's mem_enforced_peak_bytes) stays under 3x the heap.

Needs a running daemon or gateway: SBX_URL (default http://127.0.0.1:8790) and SBX_TOKEN or SBX_TOKEN_FILE, as
client/sbxclient.py reads them; IMAGE (default python:3.12-slim) is any image with python3.
usage: python3 tests/fork_memory_test.py          Exit 0 only if the check passes.
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import Client  # noqa: E402

HEAP_MB = 512
FORK = r'''
import os, time
heap = bytearray(%d << 20)
for i in range(0, len(heap), 4096):
    heap[i] = 1
kids = []
for k in range(8):
    pid = os.fork()
    if pid == 0:
        for i in range(k * 8, len(heap), 65536):
            heap[i] = 2
        time.sleep(3)
        os._exit(0)
    kids.append(pid)
for p in kids:
    os.waitpid(p, 0)
print("forked ok")
''' % HEAP_MB

c = Client()
sb = c.create(image=os.environ.get("IMAGE", "python:3.12-slim"), cpu=1, memory=16, disk_gb=4,
              labels={"suite": "fork-memory-test"})
try:
    c.put(sb["id"], "/tmp/fork.py", FORK.encode())
    rc, out = c.exec(sb["id"], "python3 /tmp/fork.py", timeout=300)
    peak = c.info(sb["id"]).get("mem_enforced_peak_bytes") or 0
finally:
    c.delete(sb["id"])
ok = rc == 0 and "forked ok" in out and 0 < peak < 3 * (HEAP_MB << 20)
print("fork_memory  %s  rc=%s peak_committed_mb=%d heap_mb=%d limit_mb=%d" % (
    "PASS" if ok else "FAIL", rc, peak >> 20, HEAP_MB, 3 * HEAP_MB))
sys.exit(0 if ok else 1)

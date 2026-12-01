"""Small reads of an image file in a sandbox (patches/read-through-host-mapping.patch). The image's root filesystem is
the read-only lower layer of the sandbox's overlay, read through the gofer's host file descriptor; a copy of the same
file in /tmp lives in the overlay's upper layer, in sandbox memory. Upstream gVisor serves every read of the image
file with a host read system call, which made random 4 KiB reads of it cost about a fifth more than the same reads of
the copy (6.3 against 5.4 us per read under systrap, 8.8 against 2.1 us under kvm, on one Xeon Gold 5320 node). The
patched runsc copies a file that is read many times from its own mapping of it, so both cost the same.

Checks, in one sandbox:
  1. content: a file of the image read with pread in blocks that cross 2 MiB boundaries, up to its unaligned end,
     hashes the same as the file read through mmap (a separate path in the sandbox's kernel) and as its copy in /tmp;
  2. cost: 4 KiB preads at random offsets of the image file take at most 1.08 times as long as those of the copy
     (the best of 3 alternating rounds of each).

Needs a running daemon or gateway: SBX_URL (default http://127.0.0.1:8790) and SBX_TOKEN or SBX_TOKEN_FILE, as
client/sbxclient.py reads them; IMAGE (default python:3.12-slim) is any image with python3 and a file of at least
4 MiB under /usr.
usage: python3 tests/small_read_test.py          Exit 0 only if both checks pass.
"""
import json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import Client  # noqa: E402

RATIO = 1.08
PROBE = r'''
import hashlib, json, mmap, os, random, shutil, time
big = None
for root in ("/usr/local/lib", "/usr/lib", "/usr"):
    for d, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(d, f)
            if os.path.isfile(p) and not os.path.islink(p) and os.path.getsize(p) >= 4 << 20:
                if big is None or os.path.getsize(p) > os.path.getsize(big):
                    big = p
    if big:
        break
size = os.path.getsize(big)
copy = "/tmp/small-read-copy"
shutil.copyfile(big, copy)

def by_pread(p, bs):
    h, fd, off = hashlib.sha256(), os.open(p, os.O_RDONLY), 0
    while True:
        b = os.pread(fd, bs, off)
        if not b:
            break
        h.update(b)
        off += len(b)
    os.close(fd)
    return h.hexdigest(), off

with open(big, "rb") as f, mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ) as m:
    via_mmap = hashlib.sha256(m).hexdigest()
content = {"file": big, "size": size, "mmap": via_mmap, "copy": by_pread(copy, 1 << 20)[0],
           "pread": [by_pread(big, bs) for bs in (4096, 1000003, 3 << 20)]}

def rounds(p, n=100000):
    fd = os.open(p, os.O_RDONLY)
    blocks = size // 4096
    offs = [random.randrange(blocks) * 4096 for _ in range(n)]
    pread = os.pread
    t = time.perf_counter()
    for o in offs:
        pread(fd, 4096, o)
    t = time.perf_counter() - t
    os.close(fd)
    return t * 1e9 / n

img, tmp = [], []
for _ in range(3):
    img.append(rounds(big))
    tmp.append(rounds(copy))
print("RESULT " + json.dumps({"content": content, "img_ns": img, "tmp_ns": tmp}))
'''

c = Client()
sb = c.create(image=os.environ.get("IMAGE", "python:3.12-slim"), cpu=1, memory=2, disk_gb=4,
              labels={"suite": "small-read-test"})
try:
    c.put(sb["id"], "/tmp/probe.py", PROBE.encode())
    rc, out = c.exec(sb["id"], "python3 /tmp/probe.py", timeout=600)
finally:
    c.delete(sb["id"])
line = [l for l in out.splitlines() if l.startswith("RESULT ")]
if rc != 0 or not line:
    print("small_read  FAIL  rc=%s %s" % (rc, out[-500:]))
    sys.exit(1)
r = json.loads(line[0][len("RESULT "):])
ct = r["content"]
same = all(h == ct["mmap"] and n == ct["size"] for h, n in ct["pread"]) and ct["copy"] == ct["mmap"]
ratio = min(r["img_ns"]) / min(r["tmp_ns"])
ok = same and ratio <= RATIO
print("small_read  %s  file=%s size=%d content_same=%s img_ns=%.0f tmp_ns=%.0f ratio=%.3f limit=%.2f" % (
    "PASS" if ok else "FAIL", ct["file"], ct["size"], same, min(r["img_ns"]), min(r["tmp_ns"]), ratio, RATIO))
sys.exit(0 if ok else 1)

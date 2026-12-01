"""Unit test of the image pull's retry (sbxd/builder.py, pull_image and PULL_RETRY_SECS): a pull whose connection breaks
mid-layer is tried again from the same source and succeeds; a 404 moves to the next source at once; a source that keeps
failing on the network is tried 1 + len(PULL_RETRY_SECS) times. The registry is a fake open_url serving a one-layer
image from memory, and the pauses are recorded instead of slept. Needs no network, no sandbox and no root.
usage: python3 tests/pull_retry_test.py          Exit 0 only if every check passes.
"""
import errno, hashlib, http.client, io, json, os, sys, tarfile, tempfile, time, types, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sbxd"))
import builder  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print("%-40s %s %s" % (name, "PASS" if ok else "FAIL", str(detail)[:300]), flush=True)
    if not ok:
        fails.append(name)


def layer_bytes():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"hello from the layer\n" * 4096  # 86 KB, so a read can break part way through
        ti = tarfile.TarInfo("etc/hello.txt")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


LAYER = layer_bytes()
LAYER_DIGEST = "sha256:" + hashlib.sha256(LAYER).hexdigest()
CONFIG = json.dumps({"config": {"Env": ["PATH=/usr/bin", "GREETING=hi"]}}).encode()
CONFIG_DIGEST = "sha256:" + hashlib.sha256(CONFIG).hexdigest()
MANIFEST = json.dumps({"config": {"digest": CONFIG_DIGEST},
                       "layers": [{"digest": LAYER_DIGEST, "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"}]}).encode()


class Breaking(io.BytesIO):
    """A response body that raises `exc` once `after` bytes have been read."""

    def __init__(self, data, after, exc):
        super().__init__(data)
        self.after, self.exc = after, exc

    def read(self, n=-1):
        if self.tell() >= self.after:
            raise self.exc
        if n is None or n < 0 or self.tell() + n > self.after:
            n = self.after - self.tell()
        return super().read(n)


def fake_registry(plan):
    """plan: {registry: [what each attempt does: "ok", "404", "503", or an exception raised mid-layer]}; every
    open_url call of one attempt shares that attempt's entry. Records (registry, attempt) per attempt in CALLS."""
    def session(registry, repo):
        what = plan[registry].pop(0)
        CALLS.append((registry, what if isinstance(what, str) else type(what).__name__))

        def open_url(url, timeout=60):
            if what in ("404", "503"):
                raise urllib.error.HTTPError(url, int(what), "fake", {}, None)
            if "/manifests/" in url:
                return io.BytesIO(MANIFEST)
            if url.endswith(CONFIG_DIGEST):
                return io.BytesIO(CONFIG)
            if url.endswith(LAYER_DIGEST):
                return io.BytesIO(LAYER) if what == "ok" else Breaking(LAYER, len(LAYER) // 2, what)
            raise AssertionError(url)
        return open_url
    return session


def run(plan, ref="example/img:1"):
    del CALLS[:], PAUSES[:]
    builder._registry_session = fake_registry(plan)
    W = tempfile.mkdtemp(prefix="pull-retry-test-")
    r = builder.pull_image(ref, os.path.join(W, "rootfs"), os.path.join(W, "build.log"))
    return r, W


CALLS, PAUSES = [], []
builder.time = types.SimpleNamespace(time=time.time, sleep=PAUSES.append)
HUB, MIRROR = "registry-1.docker.io", builder.MIRROR

# 1. Docker Hub's connection breaks mid-layer once (the 11-30 failure: BrokenPipeError); the second attempt pulls it
r, W = run({HUB: [BrokenPipeError(errno.EPIPE, "Broken pipe"), "ok"], MIRROR: []})
check("broken pipe once: pulled", r["rc"] == 0 and r["uri"] == "docker://example/img:1", r)
check("broken pipe once: same source again", CALLS == [(HUB, "BrokenPipeError"), (HUB, "ok")], CALLS)
check("broken pipe once: one pause", PAUSES == [builder.PULL_RETRY_SECS[0]], PAUSES)
check("broken pipe once: layer content",
      open(os.path.join(W, "rootfs", "etc", "hello.txt"), "rb").read() == b"hello from the layer\n" * 4096)
check("broken pipe once: image env", "GREETING=hi" in open(os.path.join(
    builder.env_dir(os.path.join(W, "rootfs")), "10-docker2singularity.sh")).read())
log = open(os.path.join(W, "build.log")).read()
check("broken pipe once: build log", "pull failed: BrokenPipeError" in log and "retrying in 5 s" in log, log)

# 2. a 404 is no network failure: no pause, the next source at once
r, W = run({HUB: ["404"], MIRROR: ["ok"]})
check("404: mirror next, no pause", r["rc"] == 0 and CALLS == [(HUB, "404"), (MIRROR, "ok")] and PAUSES == [],
      (r["rc"], CALLS, PAUSES))

# 3. a 503 and a reset are retried; a source that keeps failing gets 1 + len(PULL_RETRY_SECS) attempts, then the next
n = 1 + len(builder.PULL_RETRY_SECS)
r, W = run({HUB: [ConnectionResetError(errno.ECONNRESET, "reset")] * n,
            MIRROR: ["503"] * (n - 1) + ["ok"]})
check("keeps failing: attempts per source", [c[0] for c in CALLS] == [HUB] * n + [MIRROR] * n, CALLS)
check("keeps failing: pauses", PAUSES == list(builder.PULL_RETRY_SECS) * 2, PAUSES)
check("keeps failing: mirror's last attempt pulled", r["rc"] == 0 and r["uri"].startswith("docker://" + MIRROR), r)

# 4. every attempt fails: rc 1 and every error kept in out
r, W = run({HUB: [http.client.IncompleteRead(b"")] * n, MIRROR: ["404"]})
check("all fail: rc 1", r["rc"] == 1 and len(CALLS) == n + 1, (r["rc"], CALLS))
check("all fail: errors in out", r["out"].count("IncompleteRead") == n and "404" in r["out"], r["out"])

# 5. which errors are retried
for e, want in ((BrokenPipeError(errno.EPIPE, "x"), True), (TimeoutError(), True),
                (urllib.error.URLError(OSError(errno.ENETUNREACH, "Network is unreachable")), True),
                (urllib.error.HTTPError("u", 429, "x", {}, None), True), (urllib.error.HTTPError("u", 404, "x", {}, None), False),
                (urllib.error.HTTPError("u", 401, "x", {}, None), False), (EOFError(), True),
                (ValueError("layer sha256:abc digest mismatch"), False), (OSError(errno.ENOSPC, "full"), False)):
    check("transient(%s)" % (getattr(e, "code", None) or type(e).__name__), builder.transient(e) is want, repr(e))

print("FAIL: %s" % ", ".join(fails) if fails else "all passed")
sys.exit(1 if fails else 0)

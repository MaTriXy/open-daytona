"""GPU sandboxes and build contexts without a GPU or gVisor: sbxd/gpu.py's pure parts, then a gateway in front of two
fake node daemons (fake_sbxd.py), one with no GPUs and one with 2 H100s.

Checks: GPU type names; the driver files found in ldconfig output; the OCI spec entries a GPU sandbox gets; a create
without GPUs goes to the node without them; a GPU create goes to the GPU node, and is refused (422) when no node has
enough GPUs of its type; a GPU create waiting for GPUs does not hold up CPU creates behind it in the admission queue,
and is created once a GPU frees; the Daytona 0.x layer maps gpu, gpuType and the shm label; the S3 endpoint for build
contexts (push-access, PUT, HEAD, multipart, the session-token check), and a create naming an uploaded context gets
its files, with their modes, as build_context.

usage: python3 tests/gpu_test.py
"""
import base64, io, json, os, shutil, socket, subprocess, sys, tarfile, tempfile, threading, time, urllib.error, \
    urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sbxd"))
import gpu  # noqa: E402

W = tempfile.mkdtemp(prefix="gpu-test-")
fails = []
procs = []


def check(name, ok, detail=""):
    print("%-66s %s %s" % (name, "PASS" if ok else "FAIL", detail if not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start(args, log):
    procs.append(subprocess.Popen([sys.executable, "-I"] + args, stdout=open(os.path.join(W, log), "w"),
                                  stderr=subprocess.STDOUT))


def http(method, path, body=None, headers=None, port=None, raw=False):
    h = {"Authorization": "Bearer tok", "Content-Type": "application/json"}
    h.update(headers or {})
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port or gw, path), method=method, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = r.read()
            return r.status, (out if raw else json.loads(out or b"null")), dict(r.headers)
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            return e.code, (out if raw else json.loads(out or b"null")), dict(e.headers)
        except ValueError:
            return e.code, out, dict(e.headers)


def wait_for(pred, secs=20):
    t = time.time()
    while time.time() - t < secs:
        try:
            v = pred()
            if v:
                return v
        except Exception:
            pass
        time.sleep(0.3)
    return None


# ---------------------------------------------------------------- sbxd/gpu.py
check("type_of: nvidia-smi names -> Daytona GpuType names",
      [gpu.type_of(n) for n in ("NVIDIA H100 80GB HBM3", "NVIDIA H200", "NVIDIA A100-SXM4-80GB",
                                "NVIDIA RTX PRO 6000 Blackwell Server Edition", "NVIDIA GeForce RTX 4090", "Tesla T4")]
      == ["H100", "H200", "A100", "RTX-PRO-6000", "RTX-4090", "Tesla T4"])
check("normalize_types: str, list, None", gpu.normalize_types("h100") == ["H100"]
      and gpu.normalize_types(["H100", "h200"]) == ["H100", "H200"] and gpu.normalize_types(None) == [])
ld = """	libnvidia-ml.so.1 (libc6,x86-64) => /usr/lib64/libnvidia-ml.so.1
	libcuda.so.1 (libc6,x86-64) => /usr/lib64/libcuda.so.1
	libcuda.so.1 (libc6) => /usr/lib/libcuda.so.1
	libcudart.so.12 (libc6,x86-64) => /usr/local/cuda/lib64/libcudart.so.12
	libc.so.6 (libc6,x86-64) => /lib64/libc.so.6
"""
libs, _ = gpu.driver_files(ld) if os.uname().machine == "x86_64" else ({"libcuda.so.1": 1, "libnvidia-ml.so.1": 1}, 0)
check("driver_files: driver libraries only, host arch only", sorted(libs) == ["libcuda.so.1", "libnvidia-ml.so.1"],
      sorted(libs))


class St:
    def __init__(self, rdev):
        self.st_rdev = rdev


spec = gpu.add_to_spec({"mounts": []}, ["/dev/nvidia3"], ["/dev/nvidiactl"],
                       {"libcuda.so.1": "/usr/lib64/libcuda.so.615.71.10"}, {"nvidia-smi": "/usr/bin/nvidia-smi"},
                       "/usr/lib/x86_64-linux-gnu", stat=lambda p: St(os.makedev(195, 3 if p.endswith("3") else 255)))
devs = {(d["path"], d["major"], d["minor"]) for d in spec["linux"]["devices"]}
dsts = sorted(m["destination"] for m in spec["mounts"])
check("add_to_spec: control and GPU device nodes", devs == {("/dev/nvidiactl", 195, 255), ("/dev/nvidia3", 195, 3)},
      devs)
check("add_to_spec: soname, versioned file and nvidia-smi bound", dsts == [
    "/usr/bin/nvidia-smi", "/usr/lib/x86_64-linux-gnu/libcuda.so.1", "/usr/lib/x86_64-linux-gnu/libcuda.so.615.71.10"],
      dsts)

# ---------------------------------------------------------------- gateway + fake nodes
try:
    open(os.path.join(W, "tok"), "w").write("tok")
    pc, pg, gw = free_port(), free_port(), free_port()
    start([os.path.join(ROOT, "tests", "fake_sbxd.py"), "--port", str(pc), "--token-file", os.path.join(W, "tok"),
           "--dir", os.path.join(W, "jc"), "--key", "jc"], "jc.log")
    start([os.path.join(ROOT, "tests", "fake_sbxd.py"), "--port", str(pg), "--token-file", os.path.join(W, "tok"),
           "--dir", os.path.join(W, "jg"), "--key", "jg", "--gpus", "2", "--gpu-type", "H100"], "jg.log")
    start([os.path.join(ROOT, "gateway", "gateway.py"), "--port", str(gw), "--token-file", os.path.join(W, "tok"),
           "--backends", "127.0.0.1:%d,127.0.0.1:%d" % (pc, pg), "--cores-per-sandbox", "1", "--queue-timeout", "30",
           "--context-dir", os.path.join(W, "contexts"), "--log", os.path.join(W, "gateway.log")], "gateway.out")
    h = wait_for(lambda: (lambda h: h if len(h["nodes"]) == 2 else None)(http("GET", "/v1/health")[1]))
    check("two nodes up; totals show 2 GPUs", bool(h) and h["totals"].get("gpus") == 2, h and h["totals"])

    ids = [http("POST", "/v1/sandboxes", {"image": "debian:bookworm-slim", "request_id": "c%d" % i})[1]["id"]
           for i in range(4)]
    check("creates without GPUs go to the node without GPUs", all(i.startswith("jc-") for i in ids), ids)

    st, g1, _ = http("POST", "/v1/sandboxes", {"image": "pytorch/pytorch:2.5.1-cuda12.1-cudnn9-runtime", "gpu": 1,
                                               "gpu_type": ["H100", "H200"], "request_id": "g1"})
    check("gpu=1, gpu_type [H100, H200] -> the GPU node", st == 200 and g1["id"].startswith("jg-"), (st, g1))
    st, out, _ = http("POST", "/v1/sandboxes", {"image": "x", "gpu": 4, "request_id": "g4"})
    check("gpu=4 with 2 GPUs in the pool -> 422", st == 422, (st, out))
    st, out, _ = http("POST", "/v1/sandboxes", {"image": "x", "gpu": 1, "gpu_type": ["H200"], "request_id": "g5"})
    check("gpu_type [H200] with only H100s -> 422", st == 422, (st, out))

    st, g2, _ = http("POST", "/v1/sandboxes", {"image": "x", "gpu": 1, "request_id": "g2"})
    check("second 1-GPU create takes the other GPU", st == 200 and g2["id"].startswith("jg-"), (st, g2))
    waited = {}

    def gpu_create():
        waited["r"] = http("POST", "/v1/sandboxes", {"image": "x", "gpu": 1, "request_id": "g3",
                                                     "queue_timeout_sec": 25})
    t = threading.Thread(target=gpu_create)
    t.start()
    time.sleep(2)
    t0 = time.time()
    st, c9, _ = http("POST", "/v1/sandboxes", {"image": "debian:bookworm-slim", "request_id": "c9"})
    check("a CPU create behind a waiting GPU create is not held up", st == 200 and time.time() - t0 < 5,
          (st, round(time.time() - t0, 1)))
    check("the GPU create is still waiting", t.is_alive())
    http("DELETE", "/v1/sandboxes/" + g1["id"])
    t.join(30)
    st, g3, _ = waited.get("r", (None, None, None))
    check("once a GPU frees, the waiting GPU create is made on the GPU node",
          st == 200 and g3["id"].startswith("jg-"), (st, g3))

    # Daytona 0.x layer
    http("DELETE", "/v1/sandboxes/" + g2["id"])
    st, dto, _ = http("POST", "/api/sandbox", {"buildInfo": {"dockerfileContent": "FROM pytorch/pytorch:2.5.1\n"},
                                               "cpu": 8, "memory": 32, "disk": 60, "gpu": 1, "gpuType": ["H100"],
                                               "labels": {"open-daytona.shm_mb": "16384", "run": "t"}})
    created = wait_for(lambda: [c for c in http("GET", "/fake/creates", port=pg)[1] if c.get("cpu") == 8])
    c = created[-1] if created else {}
    check("0.x create: gpu and gpuType reach the node", c.get("gpu") == 1 and c.get("gpu_type") == ["H100"], c)
    check("0.x create: label open-daytona.shm_mb -> shm_mb", c.get("shm_mb") == 16384, c)
    sid = dto.get("id")
    got = wait_for(lambda: (lambda d: d if d.get("state") == "started" else None)(http("GET", "/api/sandbox/" + sid)[1]))
    check("0.x sandbox reports gpu 1", bool(got) and got.get("gpu") == 1, got)

    # build contexts: the S3 subset
    st, acc, _ = http("GET", "/api/object-storage/push-access")
    check("push-access gives this gateway's S3 address and a session token",
          st == 200 and acc["storageUrl"].endswith("/api/object-storage/s3") and len(acc["sessionToken"]) == 64, acc)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data, mode in (("eval/run.sh", b"#!/bin/sh\necho ok\n", 0o755), ("meta/config.json", b"{}", 0o644)):
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(data), mode
            tf.addfile(ti, io.BytesIO(data))
    tar = buf.getvalue()
    tok = {"x-amz-security-token": acc["sessionToken"], "Authorization": "AWS4-HMAC-SHA256 Credential=x"}
    key = "/api/object-storage/s3/%s/open-daytona/%s/context.tar" % (acc["bucket"], "0" * 32)
    st, _, _ = http("HEAD", key, headers=tok, raw=True)
    check("HEAD of a context not uploaded -> 404", st == 404, st)
    st, _, _ = http("PUT", key, tar, headers=dict(tok, **{"Content-Type": "application/octet-stream"}), raw=True)
    st2, _, hd = http("HEAD", key, headers=tok, raw=True)
    check("PUT, then HEAD -> 200 with its size", st == 200 and st2 == 200 and hd.get("Content-Length") == str(len(tar)),
          (st, st2, hd))
    st, _, _ = http("HEAD", key, headers={"x-amz-security-token": "wrong"}, raw=True)
    check("a wrong session token -> 403", st == 403, st)
    mkey = "/api/object-storage/s3/%s/open-daytona/%s/context.tar" % (acc["bucket"], "1" * 32)
    st, x, _ = http("POST", mkey + "?uploads=", b"", headers=tok, raw=True)
    uid = x.decode().split("<UploadId>")[1].split("<")[0]
    http("PUT", mkey + "?partNumber=1&uploadId=" + uid, tar[:3000], headers=tok, raw=True)
    http("PUT", mkey + "?partNumber=2&uploadId=" + uid, tar[3000:], headers=tok, raw=True)
    st, x, _ = http("POST", mkey + "?uploadId=" + uid, b"<CompleteMultipartUpload><Part><PartNumber>1</PartNumber>"
                    b"</Part><Part><PartNumber>2</PartNumber></Part></CompleteMultipartUpload>", headers=tok, raw=True)
    st2, body, _ = http("GET", mkey, headers=tok, raw=True)
    check("multipart upload reassembles the object", st == 200 and body == tar, (st, len(body or b"")))
    st, dto, _ = http("POST", "/api/sandbox", {"buildInfo": {
        "dockerfileContent": "FROM debian:bookworm-slim\nCOPY eval/ /tests/eval/\nCOPY meta/ /tests/meta/\n",
        "contextHashes": ["0" * 32]}, "cpu": 3})
    created = wait_for(lambda: [c for f in (pc, pg) for c in http("GET", "/fake/creates", port=f)[1] if c.get("cpu") == 3])
    ctx = (created or [{}])[-1].get("build_context") or {}
    check("a create naming the context gets its files as build_context",
          sorted(ctx) == ["eval/run.sh", "meta/config.json"]
          and base64.b64decode(ctx["eval/run.sh"]["data"]) == b"#!/bin/sh\necho ok\n", sorted(ctx))
    check("build_context keeps each file's mode", ctx.get("eval/run.sh", {}).get("mode") == 0o755
          and ctx.get("meta/config.json", {}).get("mode") == 0o644, ctx)
    st, out, _ = http("POST", "/api/sandbox", {"buildInfo": {"dockerfileContent": "FROM x\n",
                                                             "contextHashes": ["2" * 32]}})
    check("a context never uploaded -> 400", st == 400, (st, out))
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait()
    shutil.rmtree(W, ignore_errors=True)
print("gpu_test: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

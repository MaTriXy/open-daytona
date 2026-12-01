"""A stand-in for one sbxd node daemon, for testing what sits in front of the gateway (trial.py) on a machine without
gVisor. It speaks the /v1 API the gateway uses: health (with a list of cached image keys), create (recorded, so tests
can read the spec the daemon was sent), list/get/delete, exec and files. Commands run under the host's bash in a
per-sandbox directory (the Daytona layer's /tmp/.open-daytona state path is redirected there), so use it only with
commands the test itself sends.

usage: python3 fake_sbxd.py --port P --token-file F --dir D [--cached-images 'python:3.12-slim,...'] [--key jfake]
       [--gpus N --gpu-type H100]   (a GPU node: health reports its GPUs; a create with gpu=k takes k of them, 503 if
       fewer are free or gpu_type does not name its type)
       GET /fake/creates returns every create body received; POST /fake/cache {"image"|"dockerfile"} marks one cached.
       A Dockerfile containing FAKE-LEAKY-BUILD fails to build with an error naming a made-up site's domain and path.
Python 3.9+, standard library only.
"""
import argparse, base64, http.server, json, os, shutil, socketserver, subprocess, sys, threading, time, \
    urllib.parse, uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gateway"))
from gateway import image_key  # noqa: E402

A = None
LOCK = threading.Lock()
SBX = {}        # id -> record
EXECS = {}      # exec_id -> result or None while running
CREATES = []
IMAGES = set()


def describe(s):
    return {k: s[k] for k in ("id", "image_key", "image", "labels", "cpu", "memory_gb", "disk_gb", "created",
                              "last_active", "workdir", "network_block_all", "idle_ttl_sec", "ttl_sec", "gpu")} | {
        "lost": None, "stopped": False, "running_execs": 0, "oom_kills": 0}


def run(sid, eid, cmd, env, timeout):
    d = SBX[sid]["dir"]
    cmd = cmd.replace("/tmp/.open-daytona", d + "/.open-daytona")
    e = dict(os.environ, HOME=d)
    e.update(env or {})
    t0 = time.time()
    try:
        p = subprocess.run(["bash"], input=cmd.encode(), cwd=d, env=e, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        rc, out = p.returncode, p.stdout
    except subprocess.TimeoutExpired as x:
        rc, out = 124, x.stdout or b""
    EXECS[eid] = {"done": True, "rc": rc, "output_b64": base64.b64encode(out).decode(), "secs": round(time.time() - t0, 3),
                  "exec_id": eid}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, obj, ctype="application/json"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        parts = [p for p in u.path.split("/") if p]
        if parts == ["fake", "creates"]:
            return self.send(200, CREATES)
        if parts == ["fake", "cache"]:
            IMAGES.add(image_key(json.loads(body)))
            return self.send(200, {"ok": True})
        if self.headers.get("Authorization") != "Bearer " + A.token:
            return self.send(401, {"error": "unauthorized"})
        if parts == ["v1", "health"]:
            with LOCK:
                n_sb = len(SBX)
                gfree = A.gpus - sum(s["gpu"] for s in SBX.values())
            return self.send(200, {"key": A.key, "node": A.key, "n_cpus": 16, "arch": "amd64",
                                   "gpus": A.gpus, "gpus_free": gfree, "gpu_type": A.gpu_type if A.gpus else "",
                                   "free_bytes": 64 << 30, "mem_alloc_bytes": 64 << 30, "n_sandboxes": n_sb,
                                   "starting": 0, "n_stopped": 0, "images": sorted(IMAGES), "max_sandboxes": 1000})
        if parts == ["v1", "sandboxes"]:
            label = q.get("label")
            k, _, v = (label or "").partition("=")
            with LOCK:
                hits = [s for s in SBX.values() if not label or s["labels"].get(k) == v]
            if method == "GET":
                return self.send(200, {"sandboxes": [describe(s) for s in hits]})
            if method == "DELETE":
                with LOCK:
                    for s in hits:
                        SBX.pop(s["id"], None)
                return self.send(200, {"deleted": [s["id"] for s in hits]})
            spec = json.loads(body)
            CREATES.append(spec)
            if "FAKE-LEAKY-BUILD" in (spec.get("dockerfile") or ""):
                return self.send(422, {"error": "image build failed: RUN failed (rc=1): FAKE-LEAKY-BUILD :: search "
                                                "corp.example.internal\nopen('/home/poolsite/job-1/code/sbxd.py')"})
            ngpu = int(spec.get("gpu") or 0)
            want = [t.upper() for t in spec.get("gpu_type") or []]
            with LOCK:
                gfree = A.gpus - sum(s["gpu"] for s in SBX.values())
            if ngpu and (gfree < ngpu or (want and A.gpu_type.upper() not in want)):
                return self.send(503, {"error": "no capacity: %d GPUs asked, %d free" % (ngpu, gfree)})
            sid = A.key + "-" + uuid.uuid4().hex[:16]
            d = os.path.join(A.dir, sid)
            os.makedirs(d)
            key = image_key(spec)
            IMAGES.add(key)
            s = {"id": sid, "image_key": key, "image": spec.get("image"), "labels": spec.get("labels") or {},
                 "cpu": spec.get("cpu"), "memory_gb": spec.get("memory"), "disk_gb": spec.get("disk_gb"),
                 "created": time.time(), "last_active": time.time(), "workdir": "/", "dir": d,
                 "network_block_all": bool(spec.get("network_block_all")), "idle_ttl_sec": spec.get("idle_ttl_sec"),
                 "ttl_sec": spec.get("ttl_sec"), "gpu": ngpu}
            with LOCK:
                SBX[sid] = s
            return self.send(200, dict(describe(s), build_secs=0, start_secs=0, cached=True))
        if len(parts) >= 3 and parts[:2] == ["v1", "sandboxes"]:
            sid, sub = parts[2], parts[3:]
            s = SBX.get(sid)
            if s is None:
                return self.send(404, {"error": "no such sandbox"})
            if not sub and method == "GET":
                return self.send(200, describe(s))
            if not sub and method == "DELETE":
                with LOCK:
                    SBX.pop(sid, None)
                shutil.rmtree(s["dir"], ignore_errors=True)
                return self.send(200, {"deleted": True})
            if sub == ["exec"] and method == "POST":
                b = json.loads(body)
                eid = b.get("exec_id") or uuid.uuid4().hex
                if eid not in EXECS:
                    EXECS[eid] = None
                    th = threading.Thread(target=run, args=(sid, eid, b["cmd"], b.get("env"), b.get("timeout") or 60),
                                          daemon=True)
                    th.start()
                    th.join(min(float(b.get("wait") or 0), 60))
                return self.send(200, EXECS[eid] or {"done": False, "exec_id": eid})
            if len(sub) == 2 and sub[0] == "exec":
                t = time.time()
                while EXECS.get(sub[1]) is None and time.time() - t < float(q.get("wait") or 0):
                    time.sleep(0.05)
                return self.send(200, EXECS.get(sub[1]) or {"done": False, "exec_id": sub[1]})
            if sub == ["file"]:
                p = os.path.join(s["dir"], "fs", q["path"].lstrip("/"))
                if method == "PUT":
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    open(p, "wb").write(body)
                    return self.send(200, {"ok": True, "bytes": len(body)})
                if os.path.isfile(p):
                    return self.send(200, open(p, "rb").read(), "application/octet-stream")
                return self.send(404, {"error": "no such file"})
            if sub == ["heartbeat"]:
                return self.send(200, {"ok": True})
        return self.send(404, {"error": "no such path"})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_DELETE(self):
        self.handle_any("DELETE")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--cached-images", default="")
    ap.add_argument("--key", default="jfake", help="node key (sandbox id prefix); give each fake its own")
    ap.add_argument("--gpus", type=int, default=0)
    ap.add_argument("--gpu-type", default="")
    A = ap.parse_args()
    A.token = open(A.token_file).read().strip()
    for ref in filter(None, A.cached_images.split(",")):
        IMAGES.update({image_key({"image": ref}), image_key({"dockerfile": "FROM %s\n" % ref})})
    os.makedirs(A.dir, exist_ok=True)
    Server(("127.0.0.1", A.port), H).serve_forever()

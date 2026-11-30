"""The gateway's drain (a registry entry with "drain": true, which slurm/autoscale.py writes before it ends a pilot), on
one machine with two fake node daemons (fake_sbxd.py) and no gVisor: a drained node gets no new creates, keeps serving
its sandboxes, and admission capacity counts only the cores of nodes that take creates plus the sandboxes still on
drained ones.

usage: python3 tests/drain_test.py
"""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
W = tempfile.mkdtemp(prefix="drain-test-")
fails = []
procs = []


def check(name, ok, detail=""):
    print("%-58s %s %s" % (name, "PASS" if ok else "FAIL", detail if not ok else ""), flush=True)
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


def call(method, path, body=None):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (gw, path), method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer tok", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def register(job, port, drain=False):
    e = {"job": job, "node": "n" + job, "ip": "127.0.0.1", "port": port, "slot": 0}
    if drain:
        e["drain"] = True
    with open(os.path.join(W, "registry", job + ".json"), "w") as f:
        json.dump(e, f)


def wait_for(pred, secs=20):
    t = time.time()
    while time.time() - t < secs:
        try:
            v = pred()
            if v:
                return v
        except Exception:
            pass
        time.sleep(0.5)
    return None


try:
    open(os.path.join(W, "tok"), "w").write("tok")
    os.makedirs(os.path.join(W, "registry"))
    pa, pb, gw = free_port(), free_port(), free_port()
    for key, port in (("ja", pa), ("jb", pb)):
        start([os.path.join(ROOT, "tests", "fake_sbxd.py"), "--port", str(port), "--token-file",
               os.path.join(W, "tok"), "--dir", os.path.join(W, key), "--key", key], key + ".log")
    register("a", pa)
    register("b", pb)
    start([os.path.join(ROOT, "gateway", "gateway.py"), "--port", str(gw), "--token-file", os.path.join(W, "tok"),
           "--registry-dir", os.path.join(W, "registry"), "--cores-per-sandbox", "1", "--queue-timeout", "5",
           "--log", os.path.join(W, "gateway.log")], "gateway.out")
    h = wait_for(lambda: (lambda h: h if len(h["nodes"]) == 2 else None)(call("GET", "/v1/health")))
    check("two nodes up, capacity 2 x 16 cores = 32", h and h["admission"]["capacity"] == 32,
          h and h["admission"])
    b_ids = [call("POST", "/v1/sandboxes", {"image": "debian:bookworm-slim", "request_id": "b%d" % i})["id"]
             for i in range(6)]
    check("before the drain both nodes take creates", {i.split("-")[0] for i in b_ids} == {"ja", "jb"}, b_ids)
    on_b = [i for i in b_ids if i.startswith("jb-")]

    register("b", pb, drain=True)
    h = wait_for(lambda: (lambda h: h if h["nodes"]["jb"]["drain"] else None)(call("GET", "/v1/health")))
    check("health shows jb drained", bool(h))
    h = wait_for(lambda: (lambda h: h if h["admission"]["capacity"] == 16 + len(on_b) else None)(
        call("GET", "/v1/health")))
    check("capacity = 16 (ja) + %d sandboxes still on jb" % len(on_b), bool(h),
          call("GET", "/v1/health")["admission"])
    ids = [call("POST", "/v1/sandboxes", {"image": "debian:bookworm-slim", "request_id": "c%d" % i})["id"]
           for i in range(6)]
    check("while drained every create lands on ja", all(i.startswith("ja-") for i in ids), ids)
    got = call("GET", "/v1/sandboxes/" + on_b[0]) if on_b else {}
    check("a sandbox on the drained node is still served", got.get("id") == (on_b[0] if on_b else None), got)
    for i in on_b:
        call("DELETE", "/v1/sandboxes/" + i)
    h = wait_for(lambda: (lambda h: h if h["admission"]["capacity"] == 16 else None)(call("GET", "/v1/health")))
    check("drained node emptied: capacity 16", bool(h))

    register("b", pb)
    h = wait_for(lambda: (lambda h: h if h["admission"]["capacity"] == 32 else None)(call("GET", "/v1/health")))
    check("undrained: capacity 32 again", bool(h))
    ids = [call("POST", "/v1/sandboxes", {"image": "debian:bookworm-slim", "request_id": "d%d" % i})["id"]
           for i in range(8)]
    check("undrained: jb takes creates again", any(i.startswith("jb-") for i in ids), ids)
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait()
    shutil.rmtree(W, ignore_errors=True)
print("drain_test: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

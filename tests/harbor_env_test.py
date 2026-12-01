"""client/harbor_env.py with the real Daytona SDK 0.x and Harbor installed, against a gateway and a fake node daemon
(fake_sbxd.py, no gVisor): the compose files it runs as direct sandboxes and those it leaves to Harbor; and an SDK
create from Image.from_dockerfile with local COPY sources over plain http, whose files reach the node as the create's
build_context with their modes, with a GPU and the shm label.

usage: python3 tests/harbor_env_test.py     (in a venv with harbor and daytona<1, e.g. harbor==0.25.0 daytona==0.234.0)
"""
import asyncio, base64, json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))
W = tempfile.mkdtemp(prefix="harbor-env-test-")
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


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)
    return path


import harbor_env  # noqa: E402

gpu_compose = ("services:\n  main:\n    shm_size: 16384m\n    deploy:\n      resources:\n        reservations:\n"
               "          devices:\n            - driver: nvidia\n              count: 1\n              capabilities: [gpu]\n")
check("compose with shm_size + an NVIDIA reservation -> direct, 16384 MiB",
      harbor_env.single_service_shm(write(os.path.join(W, "c1", "docker-compose.yaml"), gpu_compose)) == 16384)
check("compose with only shm_size: 2g -> direct, 2048 MiB", harbor_env.single_service_shm(
    write(os.path.join(W, "c2", "docker-compose.yaml"), "services:\n  main:\n    shm_size: 2g\n")) == 2048)
check("compose with a second service -> left to Harbor", harbor_env.single_service_shm(write(
    os.path.join(W, "c3", "docker-compose.yaml"), "services:\n  main:\n    shm_size: 2g\n  db:\n    image: x\n")) is None)
check("compose with volumes on main -> left to Harbor", harbor_env.single_service_shm(write(
    os.path.join(W, "c4", "docker-compose.yaml"), "services:\n  main:\n    volumes: [./x:/x]\n")) is None)

try:
    open(os.path.join(W, "tok"), "w").write("tok")
    pg, gw = free_port(), free_port()
    procs.append(subprocess.Popen([sys.executable, "-I", os.path.join(ROOT, "tests", "fake_sbxd.py"), "--port", str(pg),
                                   "--token-file", os.path.join(W, "tok"), "--dir", os.path.join(W, "jg"), "--key", "jg",
                                   "--gpus", "1", "--gpu-type", "H100"], stdout=open(os.path.join(W, "jg.log"), "w"),
                                  stderr=subprocess.STDOUT))
    procs.append(subprocess.Popen([sys.executable, "-I", os.path.join(ROOT, "gateway", "gateway.py"), "--port", str(gw),
                                   "--token-file", os.path.join(W, "tok"), "--backends", "127.0.0.1:%d" % pg,
                                   "--context-dir", os.path.join(W, "contexts"), "--log", os.path.join(W, "gw.log")],
                                  stdout=open(os.path.join(W, "gw.out"), "w"), stderr=subprocess.STDOUT))
    for _ in range(60):
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/v1/health" % gw, headers={"Authorization": "Bearer tok"})
            if json.load(urllib.request.urlopen(req, timeout=5))["nodes"]:
                break
        except Exception:
            pass
        time.sleep(0.5)
    ctx = os.path.join(W, "tests")
    write(os.path.join(ctx, "test.sh"), "#!/bin/bash\necho verify\n", 0o755)
    write(os.path.join(ctx, "meta", "config.json"), "{}\n")
    write(os.path.join(ctx, "Dockerfile"), "FROM debian:bookworm-slim\nENV TASKRT_VERIFIER_MODE=separate\n"
          "COPY meta/ /tests/meta/\nCOPY test.sh /tests/test.sh\n")
    os.environ.update(DAYTONA_API_URL="http://127.0.0.1:%d/api" % gw, DAYTONA_API_KEY="tok")
    from daytona import AsyncDaytona, CreateSandboxFromImageParams, Image, Resources, GpuType  # noqa: E402

    async def go():
        async with AsyncDaytona() as d:
            sb = await d.create(CreateSandboxFromImageParams(
                image=Image.from_dockerfile(os.path.join(ctx, "Dockerfile")), resources=Resources(
                    cpu=8, memory=32, disk=60, gpu=1, gpu_type=[GpuType.H100]),
                labels={harbor_env.SHM_LABEL: "16384"}), timeout=60)
            return sb
    sb = asyncio.run(go())
    check("SDK create from a Dockerfile with local COPY sources over http", bool(sb and sb.id), sb)
    creates = json.load(urllib.request.urlopen("http://127.0.0.1:%d/fake/creates" % pg))
    c = creates[-1] if creates else {}
    bc = c.get("build_context") or {}
    check("the node gets the COPY sources as build_context", sorted(bc) == ["meta/config.json", "test.sh"], sorted(bc))
    check("an executable stays executable", (bc.get("test.sh") or {}).get("mode") == 0o755, bc.get("test.sh"))
    check("test.sh content arrives", base64.b64decode((bc.get("test.sh") or {}).get("data", "")) ==
          b"#!/bin/bash\necho verify\n")
    check("gpu 1 / H100 and shm 16384 reach the node",
          c.get("gpu") == 1 and c.get("gpu_type") == ["H100"] and c.get("shm_mb") == 16384, c)
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait()
    shutil.rmtree(W, ignore_errors=True)
print("harbor_env_test: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

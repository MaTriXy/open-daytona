"""The `open-daytona` command's parts that need no gVisor (client/open_daytona/cli.py): memory and GPU defaults, the
token, the export lines, which runsc up uses (the one bundled in the package, else the state directory's), and how
up, env, status and down treat a pool that is already running, half running or not running (faked with sleeping
processes whose command lines name sbxd.py and gateway.py). Linux only (reads /proc).

usage: python3 tests/cli_test.py
"""
import contextlib, io, json, os, shutil, stat, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))
from open_daytona import cli  # noqa: E402

GB = 1 << 30
W = tempfile.mkdtemp(prefix="cli-test-")
fails = []
procs = []


def check(name, ok, detail=""):
    print("%-66s %s %s" % (name, "PASS" if ok else "FAIL", detail if not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def fake(name):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "/x/%s" % name])
    procs.append(p)
    return p.pid


try:
    # memory
    check("memory: the smallest of cgroup, Slurm and RAM",
          cli.memory_bytes(env={"SLURM_MEM_PER_NODE": "65536"}, cgroup=100 * GB, total=500 * GB) == 64 * GB)
    check("memory: RAM alone", cli.memory_bytes(env={}, cgroup=None, total=32 * GB) == 32 * GB)
    check("--mem-gb auto keeps 10% for the machine", cli.resolve_mem("auto", 100 * GB) == (90, 4.5))
    check("--mem-gb auto keeps at least 2 GB", cli.resolve_mem("auto", 16 * GB) == (14, 1.0))
    check("--mem-gb N is taken as given; reserve 5% up to 8 GB", cli.resolve_mem("400", 0) == (400.0, 8.0))
    for bad in ("2", "lots"):
        try:
            cli.resolve_mem(bad, 0)
            check("--mem-gb %s refused" % bad, False)
        except cli.Fail:
            check("--mem-gb %s refused" % bad, True)

    # GPUs: rows are (nvidia-smi index, uuid, device minor)
    smi = [("0", "GPU-a", 0), ("1", "GPU-b", 1), ("2", "GPU-c", 4), ("3", "GPU-d", 5)]
    check("--gpus auto, no job variables: every GPU it can open",
          cli.resolve_gpus("auto", [0, 1, 4, 5], env={}, smi=smi) == "0,1,4,5")
    check("--gpus auto follows CUDA_VISIBLE_DEVICES indices to device minors",
          cli.resolve_gpus("auto", [0, 1, 4, 5], env={"CUDA_VISIBLE_DEVICES": "2,3"}, smi=smi) == "4,5")
    check("--gpus auto follows CUDA_VISIBLE_DEVICES UUIDs",
          cli.resolve_gpus("auto", [0, 1, 4, 5], env={"CUDA_VISIBLE_DEVICES": "GPU-b"}, smi=smi) == "1")
    check("--gpus auto falls back to SLURM_JOB_GPUS",
          cli.resolve_gpus("auto", [0, 1, 4, 5], env={"SLURM_JOB_GPUS": "0"}, smi=smi) == "0")
    check("--gpus auto in a job that constrains devices (only its GPUs open, renumbered from 0)",
          cli.resolve_gpus("auto", [4, 5], env={"CUDA_VISIBLE_DEVICES": "0,1"},
                           smi=[("0", "GPU-c", 4), ("1", "GPU-d", 5)]) == "4,5")
    check("--gpus auto with CUDA_VISIBLE_DEVICES empty: none",
          cli.resolve_gpus("auto", [0, 1], env={"CUDA_VISIBLE_DEVICES": ""}, smi=smi) == "none")
    check("--gpus auto without GPUs: none", cli.resolve_gpus("auto", [], env={}, smi=[]) == "none")
    check("--gpus 2 takes the first two", cli.resolve_gpus("2", [0, 1, 4, 5], env={}, smi=smi) == "0,1")
    check("--gpus none", cli.resolve_gpus("none", [0, 1], env={}, smi=smi) == "none")
    try:
        cli.resolve_gpus("3", [0, 1], env={}, smi=smi)
        check("--gpus 3 with two GPUs refused", False)
    except cli.Fail:
        check("--gpus 3 with two GPUs refused", True)

    # token
    tok_path = os.path.join(W, "s", "token")
    tok = cli.make_token(tok_path)
    check("token: 64 hex characters, mode 600", len(tok) == 64 and stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600)
    check("token: kept on the next run", cli.make_token(tok_path) == tok)
    check("export lines", cli.env_lines(8790, "t") == ["export DAYTONA_API_URL=http://127.0.0.1:8790/api",
                                                       "export DAYTONA_API_KEY=t"])

    # runsc: the bundled one when this install has it (made executable), else <state>/bin from install_runsc.sh
    b = os.path.join(W, "bundled")
    os.makedirs(os.path.join(b, "gvisor-bin"))
    os.makedirs(os.path.join(b, "tools"))
    check("no bundled runsc: None", cli.bundled_runsc(b) is None)
    for f in ("runsc", "gvisor-bin/runsc-netgofer", "tools/busybox"):
        open(os.path.join(b, f), "w").close()
        os.chmod(os.path.join(b, f), 0o644)
    got = cli.bundled_runsc(b)
    check("bundled runsc found and made executable", got == os.path.join(b, "runsc") and all(
        os.access(os.path.join(b, f), os.X_OK) for f in ("runsc", "gvisor-bin/runsc-netgofer", "tools/busybox")), got)
    sbin = os.path.join(W, "st", "bin")
    os.makedirs(os.path.join(sbin, "tools"))
    open(os.path.join(sbin, "runsc"), "w").close()
    open(os.path.join(sbin, "tools", "busybox"), "w").close()
    check("installed runsc in the state directory is kept",
          cli.install_runsc(os.path.join(W, "st")) == os.path.join(sbin, "runsc"))

    # not running
    empty = os.path.join(W, "empty")
    rc, out, err = run(["env", "--state-dir", empty])
    check("env without a pool fails", rc == 1 and "no pool running" in err, (rc, err))
    rc, out, _ = run(["status", "--state-dir", empty])
    check("status without a pool: exit 3", rc == 3 and "not running" in out, (rc, out))
    rc, _, err = run(["down", "--state-dir", empty])
    check("down without a pool: exit 0", rc == 0 and "not running" in err, (rc, err))

    # running (faked): up prints the lines and starts nothing
    state = os.path.join(W, "s")
    pids = {"sbxd": fake("sbxd.py"), "gateway": fake("gateway.py")}
    json.dump({"port": 8800, "daemon_port": 8801, "pids": pids}, open(os.path.join(state, "pool.json"), "w"))
    rc, out, err = run(["up", "--state-dir", state])
    check("up on a running pool: exit 0, the export lines, nothing started",
          rc == 0 and "already running" in err and out.split("\n")[:2] == cli.env_lines(8800, tok), (rc, out, err))
    rc, out, _ = run(["env", "--state-dir", state])
    check("env on a running pool", rc == 0 and out.split("\n")[:2] == cli.env_lines(8800, tok), out)
    procs[1].kill()
    procs[1].wait()
    rc, _, err = run(["up", "--state-dir", state])
    check("up on a half-running pool refuses", rc == 1 and "half running" in err, (rc, err))
    json.dump({"port": 8800, "pids": {"sbxd": procs[1].pid, "gateway": os.getpid()}},
              open(os.path.join(state, "pool.json"), "w"))
    _, up = cli.running(state)
    check("a pid whose command line is not ours does not count as running", up == {}, up)
    json.dump({"port": 8800, "pids": {"sbxd": pids["sbxd"]}}, open(os.path.join(state, "pool.json"), "w"))
    rc, _, err = run(["down", "--state-dir", state])
    check("down stops what runs and removes pool.json", rc == 0 and procs[0].wait(timeout=10) is not None
          and not os.path.exists(os.path.join(state, "pool.json")), (rc, err))
finally:
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.wait()
    shutil.rmtree(W, ignore_errors=True)
print("cli_test: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

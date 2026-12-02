"""`open-daytona`: a one-node pool on this machine (one sbxd daemon and a gateway in front of it, both on 127.0.0.1).

    open-daytona up [--gpus auto|N] [--mem-gb auto|N] [--port 8790] [--state-dir DIR] [--shared-cache DIR]
    eval "$(open-daytona env)"        # DAYTONA_API_URL and DAYTONA_API_KEY for the Daytona SDK and Harbor
    open-daytona status
    open-daytona down

`up` uses the runsc and busybox bundled in this package (_bin/, in the Linux x86_64 wheel; scripts/build_wheels.sh),
else installs them into the state directory on its first run (the pinned patched release, checked by sha256;
sbxd/install_runsc.sh); then it writes a token (mode 600), checks the machine, starts the daemon and the gateway in the
background and waits for the gateway to see the daemon. Everything else lives in the state directory (default
~/.local/share/open-daytona): bin/ (runsc and busybox when not bundled), token, pool.json (ports and pids), logs/, job/
(sandboxes), images/, contexts/. The daemon listens on the gateway's port plus one. The server code is the
repository's sbxd/ and gateway/, shipped in this package under _server/.
Python 3.10+, standard library only.
"""
import argparse, json, os, platform, re, signal, secrets, shutil, subprocess, sys, time, urllib.request

SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_server")
BUNDLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_bin")  # only in the Linux x86_64 wheel
DEFAULT_STATE = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "open-daytona")
GB = 1 << 30


class Fail(Exception):
    pass


# ---- defaults ------------------------------------------------------------------------------------------------------

def _cgroup_limit():
    """This process's cgroup memory limit in bytes (the smallest along its cgroup v2 path, or the v1 limit); None
    if there is none."""
    try:
        lines = open("/proc/self/cgroup").read().splitlines()
    except OSError:
        return None
    limits = []
    for line in lines:
        _, ctrl, path = line.split(":", 2)
        if ctrl == "":  # v2: every level from the process's cgroup up to the root may set memory.max
            p = path
            while True:
                try:
                    v = open("/sys/fs/cgroup%s/memory.max" % p.rstrip("/")).read().strip()
                    if v != "max":
                        limits.append(int(v))
                except (OSError, ValueError):
                    pass
                if p in ("/", ""):
                    break
                p = os.path.dirname(p.rstrip("/")) or "/"
        elif "memory" in ctrl.split(","):
            try:
                v = int(open("/sys/fs/cgroup/memory%s/memory.limit_in_bytes" % path.rstrip("/")).read())
                if v < 1 << 60:  # v1 writes a huge number for no limit
                    limits.append(v)
            except (OSError, ValueError):
                pass
    return min(limits) if limits else None


def _mem_total():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def memory_bytes(env=None, cgroup=None, total=None):
    """Memory this pool may use: the smallest of the cgroup limit, a Slurm allocation (SLURM_MEM_PER_NODE, MiB) and
    the machine's RAM."""
    env = os.environ if env is None else env
    cands = [x for x in (cgroup, total) if x]
    if env.get("SLURM_MEM_PER_NODE", "").isdigit():
        cands.append(int(env["SLURM_MEM_PER_NODE"]) << 20)
    if not cands:
        raise Fail("cannot tell this machine's memory; pass --mem-gb")
    return min(cands)


def resolve_mem(arg, limit_bytes):
    """--mem-gb (auto or a number) -> (mem_gb, reserve_gb) for sbxd. auto keeps 10% (at least 2 GB) of the limit
    for everything else on the machine; the daemon holds back reserve_gb of mem_gb for itself (5%, 1 to 8 GB)."""
    if arg == "auto":
        gb = limit_bytes / GB
        mem = int(gb - max(2.0, 0.1 * gb))
    else:
        try:
            mem = float(arg)
        except ValueError:
            raise Fail("--mem-gb takes a number or auto, not %r" % arg)
    if mem < 4:
        raise Fail("%s GB of memory for sandboxes is too little (at least 4)" % mem)
    return mem, round(min(8.0, max(1.0, 0.05 * mem)), 1)


def _visible_ids(env):
    """GPU ids a job was given (CUDA_VISIBLE_DEVICES, else Slurm's SLURM_STEP_GPUS / SLURM_JOB_GPUS): a list of
    indices or UUIDs, [] for none, None when nothing says."""
    for k in ("CUDA_VISIBLE_DEVICES", "SLURM_STEP_GPUS", "SLURM_JOB_GPUS"):
        if k in env:
            v = env[k].strip()
            if v in ("", "-1", "NoDevFiles"):
                return []
            return [x.strip() for x in v.split(",") if x.strip()]
    return None


def nvidia_smi_gpus():
    """[(index, uuid, minor)] from nvidia-smi, [] when it cannot tell."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,uuid,pci.bus_id", "--format=csv,noheader"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60).stdout.decode()
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) == 3 and parts[0].isdigit():
            minor = _minor_of(parts[2])
            if minor is not None:
                rows.append((parts[0], parts[1], minor))
    return rows


def _minor_of(bus_id):
    """The N of /dev/nvidia<N> for a PCI bus id, from /proc/driver/nvidia/gpus/<bus id>/information (nvidia-smi
    prints a 8-digit domain, 00000000:17:00.0; /proc names it with 4, 0000:17:00.0)."""
    domain, _, rest = bus_id.lower().partition(":")
    try:
        for line in open("/proc/driver/nvidia/gpus/%04x:%s/information" % (int(domain, 16), rest)):
            if line.startswith("Device Minor:"):
                return int(line.split(":")[1])
    except (OSError, ValueError):
        pass
    return None


def resolve_gpus(arg, openable, env=None, smi=None):
    """--gpus (auto, a count N, or none) -> the comma list of device minors for sbxd's --gpus, or "none".
    `openable`: minors of the /dev/nvidia<N> this process can open (inside a Slurm job that constrains devices, the
    job's GPUs). auto narrows that to the GPUs CUDA_VISIBLE_DEVICES (or Slurm's GPU variables) name, mapped to device
    minors through nvidia-smi's index and UUID; N takes the first N of what auto finds."""
    env = os.environ if env is None else env
    if arg in ("none", "0"):
        return "none"
    if arg != "auto" and not arg.isdigit():
        raise Fail("--gpus takes auto, none or a count, not %r" % arg)
    found = sorted(openable)
    ids = _visible_ids(env)
    if ids is not None and found:
        rows = nvidia_smi_gpus() if smi is None else smi
        if rows:
            by_id = {r[0]: r[2] for r in rows}
            by_id.update({r[1]: r[2] for r in rows})
            want = {by_id[i] for i in ids if i in by_id}
            found = [m for m in found if m in want]
        elif len(ids) < len(found):  # no nvidia-smi to map ids to devices: trust indices as minors
            want = {int(i) for i in ids if i.isdigit()}
            found = [m for m in found if m in want]
    if arg != "auto":
        n = int(arg)
        if n > len(found):
            raise Fail("--gpus %d: only %d GPU(s) usable here (%s)" % (n, len(found), found or "none"))
        found = found[:n]
    return ",".join(map(str, found)) if found else "none"


def openable_gpus(dev="/dev"):
    out = []
    if not os.path.exists(os.path.join(dev, "nvidiactl")):
        return out
    for name in os.listdir(dev):
        if re.fullmatch(r"nvidia\d+", name):
            try:
                os.close(os.open(os.path.join(dev, name), os.O_RDWR))
                out.append(int(name[6:]))
            except OSError:
                pass
    return sorted(out)


# ---- state ---------------------------------------------------------------------------------------------------------

def make_token(path):
    """The pool token at `path` (mode 600), created on first use; -> the token."""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32) + "\n")
    os.chmod(path, 0o600)
    return open(path).read().strip()


def read_pool(state):
    try:
        return json.load(open(os.path.join(state, "pool.json")))
    except (OSError, ValueError):
        return None


def alive(pid, marker):
    """Whether `pid` runs and its command line holds `marker` (so a recycled pid is not taken for ours)."""
    try:
        cmd = open("/proc/%d/cmdline" % pid, "rb").read().replace(b"\0", b" ").decode("utf-8", "replace")
    except (OSError, TypeError):
        return False
    return marker in cmd


def running(state):
    """pool.json and the names of its processes still running ({} when none)."""
    pool = read_pool(state)
    if not pool:
        return None, {}
    up = {k: pool["pids"][k] for k, marker in (("sbxd", "sbxd.py"), ("gateway", "gateway.py"))
          if k in pool.get("pids", {}) and alive(pool["pids"][k], marker)}
    return pool, up


def env_lines(port, token):
    return ["export DAYTONA_API_URL=http://127.0.0.1:%d/api" % port, "export DAYTONA_API_KEY=%s" % token]


def health(port, token, timeout=5):
    req = urllib.request.Request("http://127.0.0.1:%d/v1/health" % port, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


# ---- prerequisites -------------------------------------------------------------------------------------------------

def check_machine():
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise Fail("open-daytona runs on Linux x86_64 (this is %s %s)" % (platform.system(), platform.machine()))
    if not shutil.which("unshare"):
        raise Fail("unshare is missing (needed to start sandboxes)")
    r = subprocess.run(["unshare", "-Ur", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise Fail("unprivileged user namespaces are off here (`unshare -Ur true` failed: %s); gVisor needs them "
                   "(sysctl kernel.unprivileged_userns_clone=1, or user.max_user_namespaces > 0)"
                   % r.stderr.decode().strip())


def check_driver(runsc):
    """A GPU sandbox needs a runsc whose nvproxy supports the host driver."""
    try:
        drv = subprocess.run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60).stdout.decode().split()
    except (OSError, subprocess.TimeoutExpired):
        raise Fail("GPUs are present but nvidia-smi does not run; pass --gpus none to start without them")
    if not drv:
        raise Fail("nvidia-smi reports no driver version; pass --gpus none to start without GPUs")
    out = subprocess.run([runsc, "nvproxy", "list-supported-drivers"], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT).stdout.decode()
    if drv[0] not in out.split():
        raise Fail("NVIDIA driver %s is not one this runsc's nvproxy supports (`%s nvproxy list-supported-drivers`); "
                   "pass --gpus none to start without GPUs" % (drv[0], runsc))
    return drv[0]


def bundled_runsc(bundled=None):
    """The runsc bundled in this package (with gvisor-bin/ and tools/busybox beside it, where sbxd looks for them),
    made executable if an installer dropped the mode bits; None when this install has none."""
    bundled = BUNDLED if bundled is None else bundled
    runsc = os.path.join(bundled, "runsc")
    if not (os.path.exists(runsc) and os.path.exists(os.path.join(bundled, "tools", "busybox"))):
        return None
    gbin = os.path.join(bundled, "gvisor-bin")
    for f in [runsc, os.path.join(bundled, "tools", "busybox")] + [os.path.join(gbin, n) for n in os.listdir(gbin)]:
        if not os.access(f, os.X_OK):
            try:
                os.chmod(f, 0o755)
            except OSError as e:
                raise Fail("the bundled %s is not executable and cannot be made so (%s)" % (f, e))
    return runsc


def install_runsc(state):
    """<state>/bin/runsc, installed by sbxd/install_runsc.sh on the first run (no runsc bundled in this install)."""
    bindir = os.path.join(state, "bin")
    runsc = os.path.join(bindir, "runsc")
    if os.path.exists(runsc) and os.path.exists(os.path.join(bindir, "tools", "busybox")):
        return runsc
    for tool in ("curl", "sha256sum", "tar"):
        if not shutil.which(tool):
            raise Fail("%s is missing (needed to install runsc)" % tool)
    print("installing runsc into %s (first run)" % bindir, file=sys.stderr)
    r = subprocess.run(["bash", os.path.join(SERVER, "sbxd", "install_runsc.sh"), state], stdout=sys.stderr)
    if r.returncode != 0:
        raise Fail("installing runsc failed (exit %d)" % r.returncode)
    return runsc


# ---- commands ------------------------------------------------------------------------------------------------------

def cmd_up(a):
    state = os.path.abspath(os.path.expanduser(a.state_dir))
    pool, up = running(state)
    if up:
        if len(up) < 2:
            raise Fail("the pool in %s is half running (%s); run `open-daytona down` first" % (state, ", ".join(up)))
        print("already running on port %d (state %s)" % (pool["port"], state), file=sys.stderr)
        print("\n".join(env_lines(pool["port"], make_token(os.path.join(state, "token")))))
        return 0
    check_machine()
    mem_gb, reserve_gb = resolve_mem(a.mem_gb, memory_bytes(cgroup=_cgroup_limit(), total=_mem_total())
                                     if a.mem_gb == "auto" else 0)
    gpus = resolve_gpus(a.gpus, openable_gpus())
    os.makedirs(state, mode=0o700, exist_ok=True)
    runsc = bundled_runsc()
    if runsc:
        ver = subprocess.run([runsc, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
        print("runsc bundled with the package: %s (%s)" % (runsc, (ver.splitlines() or ["no version"])[0]),
              file=sys.stderr)
    else:
        runsc = install_runsc(state)
    if gpus != "none":
        print("GPUs %s, NVIDIA driver %s" % (gpus, check_driver(runsc)), file=sys.stderr)
    token_file = os.path.join(state, "token")
    token = make_token(token_file)
    logs = os.path.join(state, "logs")
    os.makedirs(logs, exist_ok=True)
    gport, dport = a.port, a.port + 1
    py = [sys.executable, "-I"]
    daemon = py + [os.path.join(SERVER, "sbxd", "sbxd.py"), "--bind", "127.0.0.1", "--port", str(dport),
                   "--job-dir", os.path.join(state, "job"), "--images-dir", os.path.join(state, "images"),
                   "--runsc", runsc, "--token-file", token_file, "--mem-gb", str(mem_gb),
                   "--reserve-gb", str(reserve_gb), "--min-free-gb", "20", "--gpus", gpus,
                   "--log", os.path.join(logs, "sbxd.log")]
    if a.shared_cache:
        daemon += ["--shared-cache", os.path.abspath(os.path.expanduser(a.shared_cache))]
    gateway = py + [os.path.join(SERVER, "gateway", "gateway.py"), "--bind", "127.0.0.1", "--port", str(gport),
                    "--token-file", token_file, "--backends", "127.0.0.1:%d" % dport,
                    "--context-dir", os.path.join(state, "contexts"), "--log", os.path.join(logs, "gateway.log")]
    pids = {}
    for name, argv in (("sbxd", daemon), ("gateway", gateway)):
        with open(os.path.join(logs, name + ".stderr"), "ab") as err:
            pids[name] = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=err, stderr=err,
                                          start_new_session=True).pid
    with open(os.path.join(state, "pool.json"), "w") as f:
        json.dump({"port": gport, "daemon_port": dport, "pids": pids, "mem_gb": mem_gb, "gpus": gpus}, f)
    deadline = time.time() + a.wait
    while True:
        try:
            if any(n.get("key") for n in health(gport, token).get("nodes", {}).values()):
                break
        except (OSError, ValueError):
            pass
        _, now_up = running(state)
        if len(now_up) < 2 or time.time() > deadline:
            stop(state)
            raise Fail("the pool did not come up (%s); logs in %s" % (
                "the %s exited" % ", ".join(sorted(set(pids) - set(now_up))) if len(now_up) < 2 else
                "no healthy daemon after %ds" % a.wait, logs))
        time.sleep(1)
    print("open-daytona is up on 127.0.0.1:%d: %s GB for sandboxes, GPUs %s; state and logs in %s"
          % (gport, mem_gb, gpus, state), file=sys.stderr)
    print("\n".join(env_lines(gport, token)))
    return 0


def cmd_env(a):
    state = os.path.abspath(os.path.expanduser(a.state_dir))
    pool, up = running(state)
    if not up:
        raise Fail("no pool running in %s; start one with `open-daytona up`" % state)
    print("\n".join(env_lines(pool["port"], make_token(os.path.join(state, "token")))))
    return 0


def cmd_status(a):
    state = os.path.abspath(os.path.expanduser(a.state_dir))
    pool, up = running(state)
    if not up:
        print("not running (state %s)" % state)
        return 3
    print("sbxd %s, gateway %s; port %d; state %s" % (
        "pid %d" % up["sbxd"] if "sbxd" in up else "DOWN", "pid %d" % up["gateway"] if "gateway" in up else "DOWN",
        pool["port"], state))
    try:
        h = health(pool["port"], make_token(os.path.join(state, "token")))
        for n in h.get("nodes", {}).values():
            print("daemon %s: %s sandboxes, %.1f of %.1f GB free, %s cores, %s of %s GPUs free" % (
                n.get("addr"), n.get("n_sandboxes"), (n.get("free_bytes") or 0) / GB,
                (n.get("mem_alloc_bytes") or 0) / GB, n.get("n_cpus"), n.get("gpus_free"), n.get("gpus")))
    except (OSError, ValueError) as e:
        print("gateway health: %s" % e)
        return 1
    return 0 if len(up) == 2 else 1


def stop(state, wait=150):
    """TERM the gateway and the daemon (it drains commands, up to 120 s), then kill what is left of the sandboxes
    (every runsc of this pool carries --root=<state>/job/...)."""
    pool, up = running(state)
    for name in ("gateway", "sbxd"):
        if name in up:
            os.kill(up[name], signal.SIGTERM)
    deadline = time.time() + wait
    while running(state)[1] and time.time() < deadline:
        time.sleep(0.5)
    for name, pid in running(state)[1].items():
        os.kill(pid, signal.SIGKILL)
    root = "--root=%s/" % os.path.join(state, "job")
    for p in os.listdir("/proc"):
        if p.isdigit() and alive(int(p), root):
            try:
                os.kill(int(p), signal.SIGKILL)
            except OSError:
                pass
    try:
        os.remove(os.path.join(state, "pool.json"))
    except OSError:
        pass
    return pool


def cmd_down(a):
    state = os.path.abspath(os.path.expanduser(a.state_dir))
    _, up = running(state)
    if not up:
        print("not running (state %s)" % state, file=sys.stderr)
        return 0
    stop(state)
    print("stopped (state %s)" % state, file=sys.stderr)
    return 0


def parser():
    ap = argparse.ArgumentParser(prog="open-daytona", description="Run a one-node open-daytona pool on this machine.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cmds = {}
    for name, fn, help_ in (("up", cmd_up, "start the pool and print DAYTONA_API_URL and DAYTONA_API_KEY"),
                            ("env", cmd_env, "print the export lines for a running pool"),
                            ("status", cmd_status, "show whether the pool runs and its capacity"),
                            ("down", cmd_down, "stop the pool and its sandboxes")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--state-dir", default=os.environ.get("OPEN_DAYTONA_STATE", DEFAULT_STATE),
                       help="runsc, token, logs, images and sandboxes (default %(default)s; env OPEN_DAYTONA_STATE)")
        p.set_defaults(fn=fn)
        cmds[name] = p
    up = cmds["up"]
    up.add_argument("--gpus", default="auto",
                    help="auto (the GPUs this job may use: CUDA_VISIBLE_DEVICES or Slurm's allocation, else every "
                         "GPU it can open), a count N, or none")
    up.add_argument("--mem-gb", default="auto",
                    help="memory for sandboxes in GB; auto: the cgroup or Slurm allocation, else the machine's RAM, "
                         "minus 10%% (at least 2 GB)")
    up.add_argument("--port", type=int, default=8790, help="gateway port on 127.0.0.1; the daemon takes port+1")
    up.add_argument("--shared-cache", default="",
                    help="a directory of built images shared by several pools (sbxd --shared-cache)")
    up.add_argument("--wait", type=int, default=120, help="seconds to wait for the pool to be healthy")
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        return a.fn(a)
    except Fail as e:
        print("open-daytona: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

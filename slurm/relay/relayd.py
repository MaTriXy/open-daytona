"""relayd: keep one reverse SSH tunnel per live pilot, for clusters where the gateway cannot reach the compute nodes
directly (docs/relay.md). Runs on a host that can reach the nodes' daemon ports (usually a login node).

Each pilot writes $SBX_HOME/registry/<job>.json ({job, node, ip, port, slot}). For every entry whose Slurm job is
running, relayd holds `relay_ssh.sh <SBX_RELAY_PORT_BASE + slot> <ip> <port>`: the gateway host's
127.0.0.1:<base + slot> then reaches the daemon, and the gateway is started with
--backends 127.0.0.1:<base>-<base + SBX_MAX_SLOTS - 1>. A tunnel that drops is restarted (5 s, doubling to 120 s while
it keeps failing fast; 15 min after an authentication refusal); a registry entry whose job is no longer running is
removed with its tunnel. Python 3.9+, standard library only. Configuration comes from the environment (slurm/common.sh
exports it; relay/open-daytona-relay.service.example runs it under systemd --user).
"""
import json, os, signal, subprocess, sys, time

HOME = os.environ.get("SBX_HOME") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REG = os.environ.get("SBX_REGISTRY") or os.path.join(HOME, "registry")
LOGD = os.environ.get("SBX_LOGS") or os.path.join(HOME, "logs")
LOG = os.path.join(LOGD, "relayd.log")
RELAY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay_ssh.sh")
PORT_BASE = int(os.environ.get("SBX_RELAY_PORT_BASE", "9100"))
USER = os.environ.get("USER") or str(os.getuid())


def log(msg):
    with open(LOG, "a") as f:
        f.write("[%s] %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg))


def running_jobs():
    try:
        out = subprocess.run(["squeue", "-h", "-u", USER, "-t", "RUNNING", "-o", "%i"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=60).stdout.decode()
        return set(out.split())
    except Exception:
        return None  # unknown: change nothing this pass


class Tunnel:
    def __init__(self, ent):
        self.ent = ent
        self.rport = PORT_BASE + int(ent["slot"])
        self.proc = None
        self.started = 0.0
        self.backoff = 5.0
        self.next_try = 0.0
        self.errlog = os.path.join(LOGD, "relay-%s.err" % ent["job"])

    def key(self):
        return (self.ent["ip"], int(self.ent["port"]), self.rport)

    def tick(self):
        now = time.time()
        if self.proc is not None and self.proc.poll() is not None:
            up = now - self.started
            err = open(self.errlog, "rb").read()[-400:].decode("utf-8", "replace").replace("\n", " | ")
            log("tunnel job=%s rport=%d exited rc=%s after %.0fs: %s" % (self.ent["job"], self.rport,
                                                                     self.proc.returncode, up, err))
            self.proc = None
            self.backoff = 5.0 if up > 120 else min(self.backoff * 2, 120.0)
            if "denied" in err.lower() or "not allowed" in err.lower():
                self.backoff = 900.0
            self.next_try = now + self.backoff
        if self.proc is None and now >= self.next_try:
            self.started = now
            self.proc = subprocess.Popen([RELAY, str(self.rport), self.ent["ip"], str(self.ent["port"])],
                                         stdin=subprocess.DEVNULL, stdout=open(self.errlog, "ab"),
                                         stderr=subprocess.STDOUT, start_new_session=True)
            log("tunnel job=%s node=%s rport=%d -> %s:%s pid=%d" % (self.ent["job"], self.ent["node"], self.rport,
                                                                    self.ent["ip"], self.ent["port"], self.proc.pid))

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc = None


def main():
    os.makedirs(REG, exist_ok=True)
    os.makedirs(LOGD, exist_ok=True)
    tunnels = {}
    log("relayd start pid=%d port_base=%d" % (os.getpid(), PORT_BASE))

    def stop(signum, frame):
        for t in tunnels.values():
            t.stop()
        log("relayd stop signal=%d" % signum)
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    n = 0
    jobs = None
    while True:
        if n % 6 == 0:
            jobs = running_jobs()
        n += 1
        ents = {}
        for fn in os.listdir(REG):
            if not fn.endswith(".json"):
                continue
            try:
                e = json.load(open(os.path.join(REG, fn)))
            except Exception:
                continue
            if jobs is not None and e["job"] not in jobs:
                # the job list can predate a pilot that just registered: decide only on a fresh list and an entry
                # older than 2 minutes
                fresh = running_jobs()
                if fresh is not None:
                    jobs = fresh
                age = time.time() - os.path.getmtime(os.path.join(REG, fn))
                if fresh is not None and e["job"] not in fresh and age > 120:
                    log("registry %s: job not running, removing" % fn)
                    os.unlink(os.path.join(REG, fn))
                    continue
                if e["job"] not in (fresh or ()):
                    continue
            ents[e["job"]] = e
        for job in list(tunnels):
            if job not in ents or tunnels[job].key() != Tunnel(ents[job]).key():
                tunnels.pop(job).stop()
                log("tunnel job=%s stopped (registry gone or changed)" % job)
        for job, e in ents.items():
            if job not in tunnels:
                tunnels[job] = Tunnel(e)
            tunnels[job].tick()
        time.sleep(5)


if __name__ == "__main__":
    main()

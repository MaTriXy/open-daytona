"""Per-sandbox memory limit of one daemon, in its own process (started and restarted by sbxd.py, inside sbxd's user
namespace so runsc's rootless calls work). It is a process, not a thread of sbxd: a daemon serving ~300 sandboxes
starved a thread, and a few sandboxes ran to 16-84 GB against 2-3 GB limits before a kill landed, taking their nodes
down with them.

The limit behaves as a cgroup memory.max with no swap does under the kernel OOM killer: past the declared memory the
largest process in the sandbox is SIGKILLed (the shell reports "Killed", rc 137) while the sandbox and its other
processes live on. No cgroup here, so every POLL_SEC the sandbox's committed gVisor memory (its runsc-memory and
systrap-memory files) plus --rest-charge-mb is compared with memory_gb GiB x factor. Polling means a fast allocator
can get somewhat past the limit before the kill lands.

Past it (oom_kill), the victim is chosen and killed from the host with runsc control calls only, which take tens of
milliseconds: `runsc ps` for the PIDs, `runsc read` of each /proc/<pid>/status (VmRSS, State) and oom_score_adj
(read in parallel), scored as the kernel's oom_badness weighs them (VmRSS + adj x limit / 1000), never PID 1 (the
keep-alive shell), adj -1000 or a zombie; then `runsc kill --pid`. Not a scan script run in the sandbox with
`runsc exec`: that takes 15-25 s to start on a loaded or emulated host, and an allocator that finishes in the meantime
(dd exits 0) leaves a bystander to be killed, or the chosen PID is gone by the `kill`.
(`runsc pause` cannot hold the allocator meanwhile: runsc refuses to signal a paused container, and a pause waits for
every task's current system call to return.)

No other victim is chosen until this one has left the process table (or is a zombie) and the charge has stopped
falling, or the charge is back under the limit, as the kernel picks no new victim while one is still exiting. A
SIGKILL lands only when the victim's current system call returns, so a process inside one large read() keeps filling
memory for seconds after it is killed, and judging again on a timer would kill a bystander. For the same reason
nothing is killed while the live processes' VmRSS together is under the limit: the charge is then memory a process
that exited (an allocator that finished while its victim was being chosen) has not yet released. Control calls on a
sandbox busy in a large system call can take seconds (10-40 s seen on an emulated host), and an allocator that
finishes meanwhile ends normally.

Backstop: a sandbox past HARD_FACTOR x limit + HARD_EXTRA (it kept growing while the kill was in flight or the
victim was dying, or the kill took the wrong process) gets its busiest process (most CPU time in the `runsc ps`
table, never PID 1) SIGKILLed from outside with `runsc kill --pid`, one attempt at a time, at most once a second, while
it stays past that. A runaway allocator is the busy process; this departs from the OOM killer's choice of victim only
for a sandbox already far past its limit, to keep the node alive. (`runsc ps --format json` lists PIDs only, so the
table.)

Last resort: when `runsc ps` cannot name a victim (it fails, times out, or lists nothing but PID 1), or the sandbox
stays past the hard line HARD_GRACE seconds whatever was killed, the whole sandbox is SIGKILLed from the host: its
runsc-sandbox processes (the sentry first) and its runsc-gofer, found by their --root in /proc. That needs nothing from
the sandbox, whose own control calls (exec, ps, kill) can all hang once it is far enough gone: one 8 GB sandbox reached
41 GB while its runsc exec and then its runsc ps timed out for half an hour, and the other sandboxes on its node died
with it. The kill is recorded as sandbox_kill in enforce_state.json, and sbxd reports the sandbox lost with cause oom.

Input: <job dir>/sbx/<id>/enforce.json, written by sbxd when a sandbox starts or is adopted:
  {"id", "memory_gb", "state_dir", "runsc": [runsc and its global flags], "cid"}.
Output: <id>/enforce_state.json (mem_enforced_bytes, mem_enforced_peak_bytes, oom_kills, hard_kills, sandbox_kills,
sandbox_kill: {t, used_mb, limit_mb, why, pids} of the whole-sandbox kill), rewritten when it changes (at most once a
second), which sbxd reads for its records; events as JSON lines in --log.
Control: <job dir>/mem_limit, "off" or a factor (read every 5 s).
usage: memenforce.py --job-dir D --log F [--factor 1.0] [--rest-charge-mb 36] [--off]
"""
import argparse, json, os, signal, subprocess, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor

POLL_SEC = 0.05
HARD_FACTOR, HARD_EXTRA = 1.5, 1 << 30
HARD_GRACE = 10.0  # seconds past the hard line, whatever was killed, before the whole sandbox is
PS_TIMEOUT = 10
GB = 1 << 30
READ_WORKERS = 16  # runsc read calls at a time while choosing a victim
SETTLE_MAX = 120.0  # longest wait for a victim to exit and its memory to leave before judging again (measured: 28 s
# for a dd killed inside a 1.5 GiB read on a loaded host); the backstop covers growth meanwhile
READ_RETRY_TIMEOUT = 30  # `runsc kill`, and a second try at `runsc ps` or a status read that timed out

ap = argparse.ArgumentParser()
ap.add_argument("--job-dir", required=True)
ap.add_argument("--log", required=True)
ap.add_argument("--factor", type=float, default=1.0)
ap.add_argument("--off", action="store_true")
# a cgroup sandbox's memory.current at rest (measured ~36 MiB on a hosted backend) minus gVisor's files at rest (~0.5 MiB)
ap.add_argument("--rest-charge-mb", type=float, default=36)
a = SBX = REST_CHARGE = None  # set in __main__ (the module imports without them for tests/memenforce_test.py)
_log_lock = threading.Lock()


def LOG(ev, **kw):
    line = json.dumps(dict(t=round(time.time(), 3), ev=ev, **kw))
    with _log_lock, open(a.log, "a") as f:
        f.write(line + "\n")


def proc_cmdlines():
    out = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open("/proc/%s/cmdline" % d, "rb") as f:
                    out[int(d)] = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                pass
    return out


class Sb:
    def __init__(self, spec):
        self.spec, self.id = spec, spec["id"]
        self.d = os.path.join(SBX, self.id)
        self.memfd = None
        self.sentry = None  # host pid of its runsc-sandbox (the sentry), found with memfd
        self.used = self.peak = self.oom_kills = self.hard_kills = self.sandbox_kills = 0
        self.sandbox_kill = None
        self.busy = self.hard_busy = False
        self.last_hard = 0.0
        self.hard_since = None  # when it went past the hard line (None while under it)
        self.written = None
        st = self.read_state()
        if st:  # a restarted enforcer keeps the counts
            self.peak, self.oom_kills = st.get("mem_enforced_peak_bytes", 0), st.get("oom_kills", 0)
            self.hard_kills = st.get("hard_kills", 0)
            self.sandbox_kills, self.sandbox_kill = st.get("sandbox_kills", 0), st.get("sandbox_kill")

    def read_state(self):
        try:
            return json.load(open(os.path.join(self.d, "enforce_state.json")))
        except (OSError, ValueError):
            return None

    def write_state(self):
        st = {"mem_enforced_bytes": self.used, "mem_enforced_peak_bytes": self.peak, "oom_kills": self.oom_kills,
              "hard_kills": self.hard_kills, "sandbox_kills": self.sandbox_kills, "sandbox_kill": self.sandbox_kill}
        if st == self.written:
            return
        try:
            tmp = os.path.join(self.d, "enforce_state.json.tmp")
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.rename(tmp, os.path.join(self.d, "enforce_state.json"))
            self.written = st
        except OSError:
            pass

    def runsc(self, *args, timeout=30):
        return subprocess.run(self.spec["runsc"] + list(args), capture_output=True, text=True, timeout=timeout)

    def proc_status(self, pid, timeout=None):
        """{rss_kb, adj, comm, state} of a process in the sandbox, from /proc through runsc read; None if it is gone,
        "timeout" if the read did not answer in time (a dying process's can take 8-17 s on a loaded host)."""
        timeout = timeout or PS_TIMEOUT
        try:
            r = self.runsc("read", self.spec["cid"], "/proc/%d/status" % pid, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "timeout"
        if r.returncode != 0:
            return None
        st = {"rss_kb": 0, "adj": 0, "comm": "", "state": ""}
        for ln in r.stdout.splitlines():
            k, _, v = ln.partition(":")
            if k == "VmRSS":
                st["rss_kb"] = int(v.split()[0])
            elif k == "Name":
                st["comm"] = v.strip()
            elif k == "State":
                st["state"] = v.strip()[:1]
        try:
            r = self.runsc("read", self.spec["cid"], "/proc/%d/oom_score_adj" % pid, timeout=timeout)
            st["adj"] = int(r.stdout.strip())
        except (subprocess.TimeoutExpired, ValueError):
            pass
        return st

    def choose_victim(self, limit):
        """The process the kernel's OOM killer would take: largest VmRSS + adj x limit / 1000, never PID 1, adj -1000
        or a zombie. (pid, status, PIDs whose status could not be read, VmRSS of every live process read in bytes) or
        None. `runsc ps` or a read that times out
        (a sandbox busy in a large system call answers late on a loaded host) is tried once more with
        READ_RETRY_TIMEOUT; a process still unreadable is left out (and named in the log)."""
        try:
            r = self.runsc("ps", self.spec["cid"], timeout=PS_TIMEOUT)
        except subprocess.TimeoutExpired:
            r = self.runsc("ps", self.spec["cid"], timeout=READ_RETRY_TIMEOUT)
        pids = [p["PID"] for p in parse_ps(r.stdout) if p["PID"] > 1]
        with ThreadPoolExecutor(max_workers=READ_WORKERS) as ex:
            sts = dict(zip(pids, ex.map(self.proc_status, pids)))
            slow = [p for p, st in sts.items() if st == "timeout"]
            sts.update(zip(slow, ex.map(lambda p: self.proc_status(p, READ_RETRY_TIMEOUT), slow)))
        unread = [p for p, st in sts.items() if st == "timeout"]
        held = sum(st["rss_kb"] for st in sts.values() if isinstance(st, dict)) << 10
        best, best_score = None, None
        for pid, st in sts.items():
            if not isinstance(st, dict) or st["state"] == "Z" or st["adj"] == -1000:
                continue
            score = st["rss_kb"] + st["adj"] * (limit // 1024) // 1000
            if best_score is None or score > best_score:
                best, best_score = (pid, st, unread, held), score
        return best

    def oom_kill(self, used, limit):
        """Past the limit: choose the victim, SIGKILL it, then wait until it is gone and its memory released. When the
        victim is already gone by the kill (it exited while it was being chosen), the memory it leaves is still charged
        for a second or two: that is waited out too, or the next judgement would kill a bystander for it. Runs in its
        own thread; self.busy holds off another judgement until it returns."""
        t0 = time.time()
        try:
            v = self.choose_victim(limit)
            t_chosen = time.time()
            if not v:
                LOG("oom_kill_none", id=self.id, used_mb=used >> 20, limit_mb=limit >> 20, why="no process to kill",
                    choose_secs=round(t_chosen - t0, 3))
                self.wait_released(limit, t0)
                return
            pid, st, unread, held = v
            if held + (REST_CHARGE or 0) <= limit and not unread:
                # the processes left hold too little to be over the limit: the charge is memory of a process that
                # exited meanwhile, not yet released (tmpfs, which no RSS shows, is left to the backstop)
                LOG("oom_kill_none", id=self.id, used_mb=used >> 20, limit_mb=limit >> 20, held_mb=held >> 20,
                    why="live processes hold less than the limit", choose_secs=round(t_chosen - t0, 3))
                self.wait_released(limit, t0)
                return
            try:
                r = self.runsc("kill", "--pid", str(pid), self.spec["cid"], "KILL", timeout=READ_RETRY_TIMEOUT)
            except subprocess.TimeoutExpired:  # the signal may still land (seen on an emulated host): wait as after one
                r = None
            if r is not None and r.returncode != 0:
                why = "runsc kill rc %s: %s" % (r.returncode, (r.stdout + r.stderr).strip()[-200:])
                LOG("oom_kill_none", id=self.id, pid=str(pid), comm=st["comm"], used_mb=used >> 20,
                    limit_mb=limit >> 20, why=why, choose_secs=round(t_chosen - t0, 3),
                    kill_secs=round(time.time() - t0, 3))
                self.wait_released(limit, t0)
                return
            self.oom_kills += 1
            LOG("oom_kill", id=self.id, pid=str(pid), comm=st["comm"], rss_mb=st["rss_kb"] >> 10, used_mb=used >> 20,
                limit_mb=limit >> 20, choose_secs=round(t_chosen - t0, 3), kill_secs=round(time.time() - t0, 3),
                peak_mb=self.peak >> 20, unread=unread, confirmed=r is not None)
            self.wait_gone(pid, limit, t0)
            self.wait_released(limit, t0)
            LOG("oom_settled", id=self.id, pid=str(pid), used_mb=self.used >> 20, secs=round(time.time() - t0, 3))
        except Exception:
            LOG("oom_kill_error", id=self.id, error=traceback.format_exc()[-300:], kill_secs=round(time.time() - t0, 3))
        finally:
            self.busy = False

    def wait_gone(self, pid, limit, t0):
        """Until the victim has left the process table (or is a zombie), or the charge is under the limit, or SETTLE_MAX
        seconds from t0. A status read that times out counts as still there."""
        while time.time() - t0 < SETTLE_MAX and self.used > limit:
            st = self.proc_status(pid)
            if st is None or isinstance(st, dict) and st["state"] == "Z":
                return
            time.sleep(0.2)

    def wait_released(self, limit, t0):
        """Until the charge has stopped falling for 0.5 s or is under the limit, or SETTLE_MAX seconds from t0."""
        low, t_low = self.used, time.time()
        while time.time() - t0 < SETTLE_MAX and self.used > limit and time.time() - t_low < 0.5:
            time.sleep(POLL_SEC)
            if self.used < low - (1 << 20):
                low, t_low = self.used, time.time()

    def backstop(self, used, limit, t):
        """Past the hard line: the busiest process (hard_kill), and past HARD_GRACE seconds there the whole sandbox
        (kill_sandbox). Each runs in its own thread, at most once a second."""
        if used <= HARD_FACTOR * limit + HARD_EXTRA:
            self.hard_since = None
            return
        if self.hard_since is None:
            self.hard_since = t
        if self.hard_busy or t - self.last_hard < 1.0:
            return
        self.hard_busy, self.last_hard = True, t
        if t - self.hard_since >= HARD_GRACE:
            why = "past %d MB for %.0f s whatever was killed" % ((HARD_FACTOR * limit + HARD_EXTRA) // (1 << 20),
                                                                t - self.hard_since)
            threading.Thread(target=self.kill_sandbox, args=(used, limit, why), daemon=True).start()
        else:
            threading.Thread(target=self.hard_kill, args=(used, limit), daemon=True).start()

    def hard_kill(self, used, limit):
        """The busiest process from outside: `runsc ps` (host side, no exec in the sandbox), then runsc kill --pid.
        A ps that names no victim hands over to kill_sandbox."""
        t0 = time.time()
        try:
            try:
                r = self.runsc("ps", self.spec["cid"], timeout=PS_TIMEOUT)
                procs = [p for p in parse_ps(r.stdout) if p["PID"] > 1]
                why = None if procs else "runsc ps (rc %s) named no process but PID 1: %s" % (
                    r.returncode, (r.stdout + r.stderr).strip()[-200:])
            except subprocess.TimeoutExpired:
                procs, why = [], "runsc ps timed out after %g s" % PS_TIMEOUT
            if not procs:
                self.kill_sandbox(used, limit, why)
                return
            p = max(procs, key=lambda p: (_cpu_secs(p["Time"]), p["PID"]))
            r = self.runsc("kill", "--pid", str(p["PID"]), self.spec["cid"], "KILL", timeout=10)
            self.hard_kills += 1
            LOG("hard_kill", id=self.id, pid=p["PID"], cmd=p["Cmd"][:60], cpu=p["Time"],
                used_mb=used >> 20, limit_mb=limit >> 20, rc=r.returncode, secs=round(time.time() - t0, 3))
        except Exception:
            LOG("hard_kill_error", id=self.id, error=traceback.format_exc()[-300:])
        finally:
            self.hard_busy = False

    def kill_sandbox(self, used, limit, why):
        """SIGKILL the sandbox's host processes: its runsc-sandbox ones (the sentry first) and its runsc-gofer."""
        t0 = time.time()
        try:
            tag = "--root=%s " % self.spec["state_dir"]
            pids = sorted((p for p, c in proc_cmdlines().items()
                           if c.startswith(("runsc-sandbox", "runsc-gofer")) and tag in c + " "),
                          key=lambda p: (p != self.sentry, p))
            killed, errors = [], []
            for p in pids:
                try:
                    os.kill(p, signal.SIGKILL)
                    killed.append(p)
                except ProcessLookupError:
                    pass
                except OSError as e:
                    errors.append("%d: %s" % (p, e))
            if killed:
                self.sandbox_kills += 1
                self.sandbox_kill = {"t": round(time.time(), 3), "used_mb": used >> 20, "limit_mb": limit >> 20,
                                     "why": why, "pids": killed}
                self.memfd = None
                self.write_state()
            LOG("sandbox_kill" if killed else "sandbox_kill_none", id=self.id, why=why, pids=killed, errors=errors,
                used_mb=used >> 20, limit_mb=limit >> 20, secs=round(time.time() - t0, 3))
        except Exception:
            LOG("sandbox_kill_error", id=self.id, why=why, error=traceback.format_exc()[-300:])
        finally:
            self.hard_busy = False


def parse_ps(out):
    """The `runsc ps` table (UID PID PPID PGID C TTY STIME TIME CMD; CMD may hold spaces) -> [{PID, Time, Cmd}]."""
    procs = []
    for ln in out.splitlines():
        f = ln.split(None, 8)
        if len(f) >= 8 and f[1].isdigit():
            procs.append({"PID": int(f[1]), "Time": f[7], "Cmd": f[8] if len(f) > 8 else ""})
    return procs


def _cpu_secs(t):
    """runsc ps's TIME ("1m2.5s", "350ms", "0s") in seconds."""
    total, num = 0.0, ""
    i = 0
    while i < len(t):
        c = t[i]
        if c.isdigit() or c == ".":
            num += c
        else:
            unit = c
            if t[i:i + 2] in ("ms", "us", "µs", "ns"):
                unit = t[i:i + 2]
                i += 1
            v = float(num or 0)
            total += {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}.get(unit, 0) * v
            num = ""
        i += 1
    return total


def main():
    sbs, factor, off = {}, a.factor, a.off
    t_scan = t_ctl = t_write = t_stat = 0.0
    passes = []
    ppid = os.getppid()
    LOG("start", pid=os.getpid(), factor=factor, off=off, poll_sec=POLL_SEC)
    while True:
        t = time.time()
        if os.getppid() != ppid:  # sbxd is gone (stopped or reloaded): the next one starts its own enforcer
            LOG("exit", reason="parent gone")
            return
        if t - t_ctl > 5:
            t_ctl = t
            try:
                v = open(os.path.join(a.job_dir, "mem_limit")).read().strip()
                off, factor = (True, factor) if v == "off" else (False, float(v))
            except (OSError, ValueError):
                factor, off = a.factor, a.off
        if t - t_scan > 0.5:  # new and removed sandboxes
            t_scan = t
            try:
                names = set(os.listdir(SBX))
            except OSError:
                names = set()
            for n in list(sbs):
                if n not in names or not os.path.exists(os.path.join(SBX, n, "enforce.json")):
                    sbs.pop(n)
            new = []
            for n in names - set(sbs):
                try:
                    sbs[n] = Sb(json.load(open(os.path.join(SBX, n, "enforce.json"))))
                    new.append(sbs[n])
                except (OSError, ValueError, KeyError):
                    pass
            unlocated = [s for s in sbs.values() if s.memfd is None]
            if unlocated:
                cmd = proc_cmdlines()
                for s in unlocated:
                    pid = next((p for p, c in cmd.items() if c.startswith("runsc-sandbox")
                                and "--root=%s " % s.spec["state_dir"] in c + " "), None)
                    if pid:
                        s.sentry = pid
                        try:
                            s.memfd = ["/proc/%d/fd/%s" % (pid, fd) for fd in os.listdir("/proc/%d/fd" % pid)
                                       if os.readlink("/proc/%d/fd/%s" % (pid, fd)).startswith(
                                           ("/memfd:runsc-memory", "/memfd:systrap-memory"))] or None
                        except OSError:
                            pass
        for s in list(sbs.values()):
            if not s.memfd:
                continue
            try:
                used = sum(os.stat(f).st_blocks * 512 for f in s.memfd) + REST_CHARGE
            except OSError:
                s.memfd = None  # gone or restarted: located again at the next scan
                continue
            s.used, s.peak = used, max(s.peak, used)
            if off:
                continue
            limit = int(float(s.spec["memory_gb"]) * GB * factor)
            s.backstop(used, limit, time.time())
            if s.busy:
                continue
            if used > limit:
                s.busy = True
                threading.Thread(target=s.oom_kill, args=(used, limit), daemon=True).start()
        if time.time() - t_write > 1.0:
            t_write = time.time()
            for s in list(sbs.values()):
                s.write_state()
        passes.append(time.time() - t)
        if time.time() - t_stat > 60:
            ps = sorted(passes)
            LOG("stats", sandboxes=len(sbs), passes=len(ps), pass_ms_p50=round(1000 * ps[len(ps) // 2], 2),
                pass_ms_p99=round(1000 * ps[int(len(ps) * .99)], 2))
            passes, t_stat = [], time.time()
        time.sleep(max(0.0, POLL_SEC - (time.time() - t)))


if __name__ == "__main__":
    a = ap.parse_args()
    REST_CHARGE = int(a.rest_charge_mb * (1 << 20))
    SBX = os.path.join(a.job_dir, "sbx")
    main()

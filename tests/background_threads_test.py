"""The daemon's background threads outlive transient errors. A full log or job filesystem (ENOSPC) once ended the reaper
of every daemon writing there, while the API stayed up and nothing noticed: no more ttl reaping, loss detection,
meta.json saves or status lines. Here, with no node and no runsc (a stub sandbox and image cache stand in):

  - the log's own write fails with ENOSPC: nothing raises, and the first line after recovery is `log_dropped`
  - the reaper meets ENOSPC in the status line and in every sandbox's save(): it keeps running, logs each failing step
    once (rate limited), and saves and writes status again once the disk recovers; /v1/health's thread report shows it
  - the sampler meets ENOSPC on two passes: it keeps running and its next clean pass resets its error count
  - a thread function that raises is restarted (`thread_died`, restarts=1)
  - a thread whose last iteration is old reports stale
  - memenforce's log write fails: nothing raises, and `log_dropped` follows

usage: python3 tests/background_threads_test.py      (about 10 s)
"""
import argparse, errno, json, os, re, sys, tempfile, threading, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sbxd"))
import sbxd  # noqa: E402
import memenforce  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print("%-36s %s %s" % (name, "PASS" if ok else "FAIL", detail), flush=True)
    if not ok:
        fails.append(name)


def wait_for(cond, secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def enospc():
    return OSError(errno.ENOSPC, "No space left on device")


class FlakyLog(sbxd.Log):
    """The daemon's Log with its write() replaced: lines kept in memory, or ENOSPC while `full`."""
    def __init__(self):
        sbxd.Log.__init__(self, None)
        self.lines, self.full = [], False

    def _write(self, data):
        if self.full:
            raise enospc()
        self.lines.append(data.decode())

    def events(self, ev):
        return [ln for ln in self.lines if ln.split(" ", 2)[1:2] == [ev]]


class StubSandbox:
    def __init__(self, sid):
        self.id, self.deleted, self.lost, self.sentry_pid, self.running_execs = sid, False, None, 1, 0
        self.last_active = time.time()
        self.meta = {"idle_ttl_sec": 3600, "ttl_sec": 0, "created": time.time()}
        self.full, self.saves, self.save_errors = False, 0, 0

    def save(self):
        if self.full:
            self.save_errors += 1
            raise enospc()
        self.saves += 1


class StubImages:
    def __init__(self):
        self.published = 0

    def publish_inuse(self):
        self.published += 1

    def enforce_cap(self):
        pass


def stub_server():
    srv = sbxd.Server.__new__(sbxd.Server)  # no __init__: no node, runsc or cgroup needed
    srv.a = argparse.Namespace(stopped_ttl=3600, sample_sec=0.01)
    srv.sandboxes = {"s1": StubSandbox("s1"), "s2": StubSandbox("s2")}
    srv.images = StubImages()
    srv.counters = {}
    srv.cg = None
    srv.REAPER_SEC = 0.005
    srv.capacity = lambda: {"n_sandboxes": len(srv.sandboxes), "starting": 0, "charged_bytes": 0,
                            "cgroup_nonfile_bytes": 0, "free_bytes": 0, "loadavg": ["0.00"]}
    return srv


log = sbxd.LOG = FlakyLog()
sbxd.THREADS = threads = sbxd.Threads()

# --- the log itself: a failed write is dropped and counted, never raised
log.full = True
try:
    sbxd.LOG("probe", x=1)
    sbxd.LOG("probe", x=2)
    raised = None
except Exception as e:
    raised = e
log.full = False
sbxd.LOG("probe", x=3)
check("log_write_enospc_not_raised", raised is None, repr(raised))
check("log_dropped_after_recovery", any("log_dropped lines=2" in ln for ln in log.lines), log.lines[-2:])

# --- reaper: ENOSPC in the status line's write and in every save()
srv = stub_server()
threads.start("reaper", srv.reaper, period=srv.REAPER_SEC)
check("reaper_runs", wait_for(lambda: len(log.events("status")) >= 2, 5), "status lines=%d" % len(log.events("status")))

log.full = True
for sb in srv.sandboxes.values():
    sb.full = True
errs_before = threads.st["reaper"]["errors"]
time.sleep(0.6)  # ~100 passes, ~16 status lines and 32 saves attempted while the disk is full
st = threads.report()["reaper"]
check("reaper_alive_while_full", st["alive"] and st["restarts"] == 0, st)
check("reaper_save_errors_recorded", threads.st["reaper"]["errors"] > errs_before and
      all(sb.save_errors > 2 for sb in srv.sandboxes.values()),
      "errors=%d save_errors=%s" % (threads.st["reaper"]["errors"], [sb.save_errors for sb in srv.sandboxes.values()]))
check("reaper_health_shows_errors", st["last_loop_age_secs"] < 0.2 and st["last_error_age_secs"] < 0.3 and
      "No space left" in st["last_error"], st)

# status step raising (a log that does raise, as the one before this fix did) is caught as a step error
plain = sbxd.LOG


def raising_log(msg, **kv):
    if msg == "status":
        raise enospc()
    plain(msg, **kv)


log.full = False
sbxd.LOG = raising_log
time.sleep(0.3)
st = threads.report()["reaper"]
check("reaper_alive_when_status_raises", st["alive"] and st["restarts"] == 0 and "status" in (st["last_error"] or ""),
      st["last_error"])
sbxd.LOG = log

# recovery
saves_before = [sb.saves for sb in srv.sandboxes.values()]
status_before = len(log.events("status"))
for sb in srv.sandboxes.values():
    sb.full = False
check("reaper_saves_again", wait_for(lambda: all(sb.saves > b for sb, b in zip(srv.sandboxes.values(), saves_before)),
                                     5), [sb.saves for sb in srv.sandboxes.values()])
check("reaper_status_again", wait_for(lambda: len(log.events("status")) > status_before, 5))
time.sleep(0.05)
st = threads.report()["reaper"]
check("reaper_health_clean_after", st["alive"] and st["consecutive_errors"] == 0 and st["last_ok_age_secs"] < 0.5
      and not st["stale"], st)
errs = log.events("reaper_error")
steps = sorted(re.search(r" step=(\S+)", ln).group(1) for ln in errs)
# one line per failing step: the sandbox step's first line is lost to the full disk and the next one lands at once
check("reaper_errors_rate_limited", steps == ["sandbox", "status"], "logged=%s" % steps)
check("reaper_error_counts_suppressed", any(" step=sandbox suppressed=" in ln and " suppressed=0 " not in ln
                                            for ln in errs), errs[:1])
check("reaper_published_inuse", srv.images.published > 0)

# --- sampler: two failed passes, then clean
calls = {"n": 0}
real_cmdlines = sbxd.proc_cmdlines


def flaky_cmdlines():
    calls["n"] += 1
    if calls["n"] in (2, 3):
        raise enospc()
    return {}


sbxd.proc_cmdlines = flaky_cmdlines
sampled = stub_server()
sampled.sandboxes = {}
threads.start("sampler", sampled.sampler, period=sampled.a.sample_sec)
check("sampler_failed_passes", wait_for(lambda: threads.st["sampler"]["errors"] >= 2, 5),
      threads.st["sampler"]["errors"])
check("sampler_recovers", wait_for(lambda: calls["n"] >= 4 and threads.st["sampler"]["consecutive_errors"] == 0, 8),
      threads.report()["sampler"])
check("sampler_alive", threads.report()["sampler"]["alive"] and threads.st["sampler"]["restarts"] == 0)
sbxd.proc_cmdlines = real_cmdlines

# --- a thread that raises out of its function is restarted
runs = {"n": 0}


def boom():
    runs["n"] += 1
    if runs["n"] == 1:
        raise RuntimeError("injected")
    while True:
        threads.done("boom")
        time.sleep(0.01)


threads.start("boom", boom, period=0.01)
check("died_thread_restarted", wait_for(lambda: runs["n"] == 2, 5) and threads.st["boom"]["restarts"] == 1,
      threads.report()["boom"])
check("thread_died_logged", any("thread=boom" in ln for ln in log.events("thread_died")))

# --- stale: a thread whose last iteration is older than max(5 periods, 120 s)
threads.st["boom"]["last_loop"] = None
threads.st["boom"]["started"] = time.time() - 300
stuck = threading.Event()
threads.start("stuck", stuck.wait, period=10)
threads.st["stuck"]["last_loop"] = time.time() - 200
rep = threads.report()
check("stuck_thread_stale", rep["stuck"]["stale"] and rep["stuck"]["alive"], rep["stuck"])
check("health_report_fields", {"alive", "last_loop_age_secs", "last_ok_age_secs", "errors", "restarts", "stale"}
      <= set(rep["reaper"]), sorted(rep["reaper"]))

# --- memenforce: its log write fails (a directory stands in for the full file), then lands
d = tempfile.mkdtemp()
memenforce.a = argparse.Namespace(log=d)
try:
    memenforce.LOG("probe")
    raised = None
except Exception as e:
    raised = e
memenforce.a = argparse.Namespace(log=os.path.join(d, "memenforce.jsonl"))
memenforce.LOG("probe2")
recs = [json.loads(ln) for ln in open(memenforce.a.log)]
check("memenforce_log_not_raised", raised is None, repr(raised))
check("memenforce_log_dropped", [r["ev"] for r in recs] == ["log_dropped", "probe2"] and recs[0]["lines"] == 1, recs)

print("%d failed" % len(fails))
sys.exit(1 if fails else 0)

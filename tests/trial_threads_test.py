"""The trial front's background thread outlives transient errors, as the gateway's and the daemon's do
(gateway_threads_test.py, background_threads_test.py). A log write that raised (ENOSPC on a full or over-quota disk)
ended the watcher, and with it the kill switch's purge and the charging of commands nobody polled. Here, with a stub
pool and a stub database in place of the inner gateway and trial.db:

  - the front's log write fails with ENOSPC: nothing raises, and the first line after recovery is `log_dropped`
  - with the kill switch on and every log write failing, the watcher keeps purging, pass after pass
  - with the database refusing writes (sqlite's "database or disk is full"), each purge and each charge fails: the
    watcher stays alive, counts the errors, logs them at most once a minute, and purges and charges again once the
    database takes writes
  - a thread function that raises is restarted (`thread_died` in the front's log, restarts=1)
  - GET /healthz carries `threads` (alive, errors, restarts, stale) and no error text, since the page is public

usage: python3 tests/trial_threads_test.py      (about 5 s)
"""
import errno, json, os, sqlite3, sys, tempfile, threading, time, urllib.error, urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gateway"))
import gateway  # noqa: E402
import trial  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print("%-36s %s %s" % (name, "PASS" if ok else "FAIL", str(detail)[:300]), flush=True)
    if not ok:
        fails.append(name)


def wait_for(cond, secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class FlakyLog(gateway.Log):
    """The front's Log with its write() replaced: lines kept in memory, or ENOSPC while `full`."""
    def __init__(self):
        gateway.Log.__init__(self, None)
        self.lines, self.full = [], False

    def _write(self, data):
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        self.lines.append(data.decode())

    def events(self, ev):
        return [ln for ln in self.lines if ln.split(" ", 2)[1:2] == [ev]]


class StubDB:
    """trial.DB's write calls; while `full`, each raises as sqlite does on a full disk."""
    def __init__(self):
        self.full, self.updates, self.charged = False, 0, []

    def _check(self):
        if self.full:
            raise sqlite3.OperationalError("database or disk is full")

    def q(self, sql, args=()):
        self._check()
        self.updates += 1
        return []

    def bump(self, gh_id, field, n=1):
        self._check()
        self.charged.append((gh_id, field, n))


log = FlakyLog()
trial.LOG = log

# -------- the log
log.full = True
raised = None
try:
    trial.log("lost_one", x=1)
    trial.log("lost_two", x=2)
except Exception as e:  # noqa: BLE001
    raised = e
check("log_write_enospc_not_raised", raised is None, repr(raised))
log.full = False
trial.log("after")
check("log_dropped_after_recovery", any("log_dropped lines=2" in ln for ln in log.lines), log.lines[-2:])

# -------- the watcher: a stub front (no config file, token or database on disk)
tmp = tempfile.mkdtemp(prefix="trial-threads-")
f = trial.Front.__new__(trial.Front)
f.cfg = dict(trial.DEFAULTS)
f.lock = threading.Lock()
f.pending = {}
f.buckets = {}
f.db = StubDB()
f.kill_file = os.path.join(tmp, "KILL")
deletes = {"n": 0}


def call_inner(method, path, body=None, headers=None, timeout=600):
    if method == "GET":
        return 200, "application/json", json.dumps({"items": [{"id": "s1", "state": "started"}]}).encode()
    deletes["n"] += 1
    return 200, "application/json", b"{}"


f.call_inner = call_inner
trial.FRONT = f
trial.Front.WATCH_SEC = 0.02
threads = trial.THREADS
open(f.kill_file, "w").close()

log.full = True
threads.start("watcher", f.watcher, period=trial.Front.WATCH_SEC)
n0 = deletes["n"]
check("watcher_purges_with_log_full", wait_for(lambda: deletes["n"] >= n0 + 10, 5), "deletes=%d" % deletes["n"])
st = threads.report()["watcher"]
check("watcher_alive_with_log_full", st["alive"] and st["restarts"] == 0, st)
log.full = False
check("purge_logged_after_recovery", wait_for(lambda: log.events("kill_switch_purge"), 5))

f.db.full = True
errs = threads.st["watcher"]["errors"]
check("purge_error_recorded", wait_for(lambda: threads.st["watcher"]["errors"] >= errs + 3, 5),
      threads.report()["watcher"])
with f.lock:
    f.pending[("s1", "c1")] = (1001, time.time() - 3600)   # a command nobody polled, past the hard TTL
check("charge_error_recorded", wait_for(lambda: any('step="charge"' in ln for ln in log.events("watcher_error")), 5),
      log.events("watcher_error")[-1:])
st = threads.report()["watcher"]
check("watcher_alive_while_failing", st["alive"] and st["restarts"] == 0 and st["consecutive_errors"] > 0, st)
steps = sorted({ln.split("step=")[1].split()[0].strip('"') for ln in log.events("watcher_error")})
check("watcher_errors_rate_limited", steps == ["charge", "purge"] and len(log.events("watcher_error")) == 2,
      "logged=%d %s" % (len(log.events("watcher_error")), steps))

f.db.full = False
updates = f.db.updates
check("watcher_recovers", wait_for(lambda: threads.st["watcher"]["consecutive_errors"] == 0 and
                                   f.db.updates > updates, 5), threads.report()["watcher"])
with f.lock:
    f.pending[("s1", "c2")] = (1001, time.time() - 3600)
check("charges_after_recovery", wait_for(lambda: (1001, "exec_ms", f.cfg["max_ttl_min"] * 60 * 1000) in f.db.charged, 5),
      f.db.charged)

# -------- a thread that raises is restarted, and says so in the front's log
runs = {"n": 0}


def boom():
    runs["n"] += 1
    if runs["n"] == 1:
        raise RuntimeError("injected thread failure")
    time.sleep(3600)


threads.start("boom", boom)
check("died_thread_restarted", wait_for(lambda: runs["n"] == 2, 5) and threads.st["boom"]["restarts"] == 1,
      threads.report()["boom"])
check("thread_died_in_front_log", any("\"boom\"" in ln or "thread=boom" in ln for ln in log.events("thread_died")),
      log.events("thread_died")[-1:])

# -------- /healthz
os.unlink(f.kill_file)
srv = trial.ThreadingServer(("127.0.0.1", 0), trial.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    r = urllib.request.urlopen("http://127.0.0.1:%d/healthz" % srv.server_address[1], timeout=10)
    code, h = r.status, json.load(r)
except urllib.error.HTTPError as e:
    code, h = e.code, json.loads(e.read() or b"{}")
w = (h.get("threads") or {}).get("watcher") or {}
check("healthz_reports_threads", code == 200 and h.get("ok") is True and w.get("alive") is True and
      w.get("errors", 0) >= 3 and "restarts" in w and "stale" in w, h)
check("healthz_has_no_error_text", all("last_error" not in t for t in (h.get("threads") or {}).values()),
      sorted(w))

print("FAILED: %s" % ", ".join(fails) if fails else "all passed")
sys.exit(1 if fails else 0)

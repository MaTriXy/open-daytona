"""Unit test of the memory enforcer (sbxd/memenforce.py): the OOM kill's choice of victim, the backstop (parsing the
`runsc ps` table, choosing the victim, and escalating to a whole-sandbox kill when `runsc ps` cannot name one or the
sandbox stays past the hard line). runsc is a fake script here. For the OOM kill it is a simulated sandbox (SIM below)
on a virtual clock, where a control call (ps, read, kill) costs 0.05 s and a `runsc exec` 3 s, as on a loaded or
emulated host: an allocator that ends 1 s after the limit is crossed must still be the victim, and no second victim
may be chosen while the first is still exiting, even when `runsc ps` or a status read answers late. The whole-sandbox
kill is run against stand-in processes whose command lines look like a sandbox's runsc-sandbox and runsc-gofer (Linux
only: it reads /proc). Needs no sandbox, no runsc and no root.
usage: python3 tests/memenforce_test.py          Exit 0 only if every check passes.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sbxd"))
import memenforce as me  # noqa: E402

fails = []
W = tempfile.mkdtemp(prefix="memenforce-test-")
me.a = argparse.Namespace(log=os.path.join(W, "enforce.jsonl"))
me.SBX = os.path.join(W, "sbx")


class FakeChannel:
    def __init__(self):
        self.sent = []

    def send(self, obj):
        self.sent.append(obj)


if hasattr(me, "Channel"):  # the copy that reports kills to sbxd over a channel
    me.CH = FakeChannel()


def check(name, ok, detail=""):
    print("%-34s %s %s" % (name, "PASS" if ok else "FAIL", str(detail)[:300]), flush=True)
    if not ok:
        fails.append(name)


def sandbox(name, runsc_script="exit 1"):
    """An Sb whose runsc is a shell script (its arguments: the runsc subcommand and the rest)."""
    d = os.path.join(me.SBX, name)
    os.makedirs(os.path.join(d, "state"), exist_ok=True)
    fake = os.path.join(d, "fake-runsc.sh")
    with open(fake, "w") as f:
        f.write('echo "$@" >> %s/runsc-calls\n%s\n' % (d, runsc_script))
    return me.Sb({"id": name, "memory_gb": 1, "state_dir": os.path.join(d, "state"), "runsc": ["/bin/sh", fake],
                  "cid": "c-" + name})


def calls(s):
    try:
        return open(os.path.join(s.d, "runsc-calls")).read().splitlines()
    except OSError:
        return []


# --- parse_ps on the table runsc ps prints (release-20261116.0-devpts-isig1, 2026-12-01)
TABLE = """UID       PID       PPID      PGID      C         TTY       STIME     TIME      CMD
0         1         0         1         0         ?         01:42     0s        sleep
0         7         0         7         0         ?         01:42     10ms      bash
0         12        7         7         98        ?         01:42     1m2.5s    python3
0         13        7         7         0         pts/0     01:42     350ms     my worker
"""
ps = me.parse_ps(TABLE)
check("ps_rows", [p["PID"] for p in ps] == [1, 7, 12, 13], ps)
check("ps_cmd_with_space", ps[-1]["Cmd"] == "my worker", ps[-1])
check("ps_json_pids_only", me.parse_ps("[1,7,12]\n") == [], "the --format json output names no process")
check("ps_empty", me.parse_ps("") == [])
secs = [me._cpu_secs(t) for t in ("0s", "350ms", "1m2.5s", "1h0m1s", "1.5µs", "20ns")]
check("cpu_secs", all(abs(x - y) <= 1e-12 * max(1, y) for x, y in zip(secs, [0, 0.35, 62.5, 3601, 1.5e-6, 2e-8])), secs)

# --- OOM kill on a simulated sandbox. SIM is the fake runsc: its state file holds the processes and a virtual clock
# (sandbox seconds) that each call advances, by COST[call]. A process ends by itself after `ends` seconds (an
# allocator finishing: outcome "exited"), or `dies` seconds after a SIGKILL (a kill lands when its system call
# returns: outcome "killed"). `exec` kills the largest process at the end of its 3 s, as a scan script started in the
# sandbox would. A process with `slow` > 0 answers a read of its status that many real seconds late once it has been
# killed (a dying process's /proc read stalls on a loaded host).
SIM = r"""
import fcntl, json, os, sys, time
state, args = sys.argv[1], sys.argv[2:]
delay = 0
COST = {"exec": 3.0}
with open(state + ".lock", "w") as lk:
    fcntl.flock(lk, fcntl.LOCK_EX)
    S = json.load(open(state))
    S["clock"] += COST.get(args[0], 0.05)
    run = S["clock"]
    S["calls"].append(args[0])
    def alive(p):
        if p["killed_at"] is not None and run >= p["killed_at"] + p["dies"]:
            p["outcome"] = p["outcome"] or "killed"
        elif p["ends"] is not None and run >= p["ends"]:
            p["outcome"] = p["outcome"] or "exited"
        return not p["outcome"]
    live = {int(k): p for k, p in S["procs"].items() if alive(p)}
    rc, out = 0, ""
    if args[0] == "ps":
        delay, S["ps_delay_once"] = S.get("ps_delay_once", 0), 0
        out = "UID PID PPID PGID C TTY STIME TIME CMD\n" + "".join(
            "0 %d 0 1 0 ? 01:42 0s %s\n" % (k, p["comm"]) for k, p in sorted(live.items()))
    elif args[0] == "read":
        pid, f = int(args[2].split("/")[2]), args[2].split("/")[3]
        if pid not in live:
            rc, out = 1, "no such process"
        elif f == "status":
            delay = live[pid]["slow"] if live[pid]["killed_at"] is not None else 0
            out = "Name:\t%s\nState:\tS (sleeping)\nVmRSS:\t%d kB\n" % (live[pid]["comm"], live[pid]["rss_kb"])
        else:
            out = "%d\n" % live[pid]["adj"]
    elif args[0] == "kill":
        delay = S.get("kill_delay", 0)
        pid = int(args[2])
        if pid in live:
            if live[pid]["killed_at"] is None:
                live[pid]["killed_at"] = run
            S["kills"].append(pid)
        else:
            rc, out = 1, "no such process"
    elif args[0] == "exec":
        cand = [(p["rss_kb"], k) for k, p in live.items() if k != 1]
        if cand:
            k = max(cand)[1]
            live[k]["killed_at"] = run
            S["kills"].append(k)
            out = "killed %d %d %s\n" % (k, live[k]["rss_kb"], live[k]["comm"])
        else:
            rc, out = 3, "none\n"
    json.dump(S, open(state + ".tmp", "w"))
    os.rename(state + ".tmp", state)
time.sleep(delay)
print(out, end="")
sys.exit(rc)
"""


def simbox(name, procs):
    """An Sb on a simulated sandbox. procs: {pid: (comm, rss_kb, ends, dies[, slow])}."""
    d = os.path.join(me.SBX, name)
    os.makedirs(os.path.join(d, "state"), exist_ok=True)
    with open(os.path.join(W, "sim.py"), "w") as f:
        f.write(SIM)
    st = os.path.join(d, "sim.json")
    json.dump({"clock": 0.0, "calls": [], "kills": [],
               "procs": {str(k): {"comm": v[0], "rss_kb": v[1], "adj": 0, "ends": v[2], "dies": v[3],
                                  "slow": v[4] if len(v) > 4 else 0, "killed_at": None, "outcome": None}
                         for k, v in procs.items()}}, open(st, "w"))
    sb = me.Sb({"id": name, "memory_gb": 1, "state_dir": os.path.join(d, "state"),
                "runsc": [sys.executable, os.path.join(W, "sim.py"), st], "cid": "c-" + name})
    return sb, lambda: json.load(open(st))


def call_cost():
    """Real seconds one fake runsc call takes here (an interpreter start: much slower on an emulated host)."""
    s, _ = simbox("calibrate", {1: ("sh", 4000, None, 0.1)})
    t = time.time()
    for _ in range(3):
        s.runsc("ps", s.spec["cid"])
    return (time.time() - t) / 3


# a timeout several calls long, and a late answer twice that: slow on every host, never slow by accident
SLOW_TIMEOUT = max(0.3, 4 * call_cost())
LATE = 2 * SLOW_TIMEOUT


def outcomes(S):
    return {k: p["outcome"] for k, p in S["procs"].items()}


# dd crosses the limit and finishes 1 s later; a scan script in the sandbox would start only after 3 s
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, 1.0, 0.1)}
s, sim = simbox("slow-exec", procs)
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
S = sim()
check("slow_exec_victim_is_allocator", S["kills"] == [15] and outcomes(S) == {"1": None, "3": None, "15": "killed"},
      (S["kills"], outcomes(S)))
check("slow_exec_no_exec", "exec" not in S["calls"], S["calls"])
check("slow_exec_counted", s.oom_kills == 1 and not s.busy)

# the victim takes 1.5 s to die (inside one large read()) while the charge stays over the limit: no second victim,
# and oom_kill returns only once the victim is gone
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, None, 1.5)}
s, sim = simbox("dying", procs)
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
S = sim()
check("dying_victim_waited_for", S["kills"] == [15] and outcomes(S) == {"1": None, "3": None, "15": "killed"}
      and S["clock"] >= 1.5, (S["kills"], outcomes(S), S["clock"]))

# the dying victim's status reads time out (PS_TIMEOUT cut to SLOW_TIMEOUT, its reads answer LATE): it still counts
# as there, and nothing else is killed until it is gone
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, None, 0.2, LATE)}
s, sim = simbox("slow-read", procs)
s.used, s.busy = 1100 << 20, True
me.PS_TIMEOUT, ps_timeout = SLOW_TIMEOUT, me.PS_TIMEOUT
s.oom_kill(1100 << 20, me.GB)
me.PS_TIMEOUT = ps_timeout
S = sim()
check("slow_read_victim_still_waited_for", S["kills"] == [15] and outcomes(S) == {"1": None, "3": None, "15": "killed"},
      (S["kills"], outcomes(S), "timeout %.2fs" % SLOW_TIMEOUT))

# the first `runsc ps` times out (it answers LATE, PS_TIMEOUT SLOW_TIMEOUT): tried again, and dd is still the victim
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, None, 0.1)}
s, sim = simbox("slow-ps", procs)
S = sim()
S["ps_delay_once"] = LATE
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
me.PS_TIMEOUT, ps_timeout = SLOW_TIMEOUT, me.PS_TIMEOUT
s.oom_kill(1100 << 20, me.GB)
me.PS_TIMEOUT = ps_timeout
S = sim()
check("slow_ps_retried", S["kills"] == [15] and S["calls"][:2] == ["ps", "ps"], (S["kills"], S["calls"]))

# dd finishes while it is being chosen and the charge (its memory, being released) falls over the next second: no
# bystander is killed, neither by this judgement nor by the next one the enforcer's loop would make
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, 0.12, 0.1)}
s, sim = simbox("exited", procs)
s.used, s.busy = 1400 << 20, True


def release(s=s):
    for mb in range(1400, 899, -50):
        s.used = mb << 20
        time.sleep(0.1)


import threading  # noqa: E402
threading.Thread(target=release, daemon=True).start()
s.oom_kill(1400 << 20, me.GB)
if s.used > me.GB:  # what main() does next
    s.busy = True
    s.oom_kill(s.used, me.GB)
S = sim()
check("exited_allocator_no_bystander", S["kills"] == [] and outcomes(S)["15"] == "exited" and outcomes(S)["3"] is None,
      (S["kills"], outcomes(S), s.used >> 20))

# `runsc kill` queues the signal but answers too late (READ_RETRY_TIMEOUT cut to SLOW_TIMEOUT): the kill counts,
# unconfirmed, and the enforcer waits for the victim as after any kill
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, None, 0.2)}
s, sim = simbox("slow-kill", procs)
S = sim()
S["kill_delay"] = LATE
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
me.READ_RETRY_TIMEOUT, retry_timeout = SLOW_TIMEOUT, me.READ_RETRY_TIMEOUT
s.oom_kill(1100 << 20, me.GB)
me.READ_RETRY_TIMEOUT = retry_timeout
S = sim()
check("slow_kill_waited_for", S["kills"] == [15] and outcomes(S) == {"1": None, "3": None, "15": "killed"}
      and s.oom_kills == 1, (S["kills"], outcomes(S)))

# adj: oom_score_adj 1000 outweighs a larger RSS; -1000 is never taken; PID 1 never
procs = {1: ("sh", 9 << 20, None, 0.1), 3: ("big", 900 << 10, None, 0.1), 4: ("adj", 100 << 10, None, 0.1),
         5: ("immune", 950 << 10, None, 0.1)}
s, sim = simbox("adj", procs)
S = sim()
S["procs"]["4"]["adj"], S["procs"]["5"]["adj"] = 1000, -1000
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 900 << 20  # under the limit: settle returns at once
check("adj_weighs_like_oom_badness", s.choose_victim(me.GB)[0] == 4, s.choose_victim(me.GB))

# nothing but PID 1: no kill
s, sim = simbox("alone", {1: ("sh", 4000, None, 0.1)})
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
check("only_pid1_no_kill", sim()["kills"] == [] and s.oom_kills == 0 and not s.busy, sim()["calls"])

# --- backstop: hard_kill once a second, kill_sandbox after HARD_GRACE seconds past the hard line
s = sandbox("decide")
made = []
s.hard_kill = lambda used, limit: (made.append("hard"), setattr(s, "hard_busy", False))
s.kill_sandbox = lambda used, limit, why: (made.append("sandbox:" + why), setattr(s, "hard_busy", False))
G, LIM = me.GB, me.GB
hard = int(me.HARD_FACTOR * LIM + me.HARD_EXTRA)


def step(used, t):
    n = len(made)
    s.backstop(used, LIM, t)
    time.sleep(0.05)  # the action runs in its own thread
    return made[n:]


check("under_hard_line_nothing", step(hard, 100.0) == [])
check("past_hard_line_hard_kill", step(hard + G, 100.0) == ["hard"])
check("once_a_second", step(hard + G, 100.5) == [])
check("again_after_a_second", step(hard + G, 101.0) == ["hard"])
check("dip_resets_grace", step(hard, 105.0) == [] and s.hard_since is None)
check("grace_counts_from_return", step(hard + G, 106.0) == ["hard"] and s.hard_since == 106.0)
check("before_grace_still_hard", step(hard + G, 106.0 + me.HARD_GRACE - 0.5) == ["hard"])
out = step(hard + G, 106.0 + me.HARD_GRACE + 0.5)
check("past_grace_kills_sandbox", len(out) == 1 and out[0].startswith("sandbox:past"), out)
s.hard_busy = True
check("one_at_a_time", step(hard + G, 200.0) == [])
s.hard_busy = False

# --- hard_kill: the busiest process from the ps table, or the whole sandbox when ps names none
s = sandbox("victim", 'case "$1" in ps) cat <<"EOF"\n%sEOF\n;; esac' % TABLE)
s.hard_busy = True
s.hard_kill(3 * G, LIM)
kills = [c for c in calls(s) if c.startswith("kill")]
check("hard_kill_busiest", kills == ["kill --pid 12 c-victim KILL"], calls(s))
check("hard_kill_counted", s.hard_kills == 1 and not s.hard_busy)

for name, script, why in [
        ("ps_timeout", 'case "$1" in ps) exec sleep 5;; esac', "timed out"),
        ("ps_fails", 'case "$1" in ps) echo "urpc: connection reset by peer" >&2; exit 128;; esac', "rc 128"),
        ("ps_only_pid1", 'case "$1" in ps) printf "UID PID PPID PGID C TTY STIME TIME CMD\\n0 1 0 1 0 ? 01:42 9s x\\n";; esac',
         "rc 0")]:
    s = sandbox(name, script)
    got = []
    s.kill_sandbox = lambda used, limit, w, got=got: got.append(w)
    me.PS_TIMEOUT, ps_timeout = 0.5, me.PS_TIMEOUT
    t0 = time.time()
    s.hard_kill(3 * G, LIM)
    me.PS_TIMEOUT = ps_timeout
    check("escalate_" + name, len(got) == 1 and why in got[0] and not any(c.startswith("kill") for c in calls(s))
          and time.time() - t0 < 5, (got, calls(s)))

# --- kill_sandbox: SIGKILL the sandbox's runsc-sandbox and runsc-gofer, nothing else; record it
if os.path.isdir("/proc/self"):
    s = sandbox("whole")
    other = sandbox("other")

    def standin(argv0, sb):  # a process whose /proc cmdline reads "<argv0> --root=<state dir> ..."
        return subprocess.Popen(["bash", "-c", 'exec -a "%s --root=%s " sleep 600' % (argv0, sb.spec["state_dir"])])

    sentry, stub, gofer = standin("runsc-sandbox", s), standin("runsc-sandbox", s), standin("runsc-gofer", s)
    decoy = standin("runsc-sandbox", other)
    time.sleep(0.3)
    s.sentry = sentry.pid
    s.memfd = ["/nonexistent"]
    s.hard_busy = True
    s.kill_sandbox(40 * G, LIM, "test")
    dead = [p.wait(timeout=5) for p in (sentry, stub, gofer)]
    check("sandbox_killed", dead == [-9, -9, -9], dead)
    check("sentry_first", s.sandbox_kill and s.sandbox_kill["pids"][0] == sentry.pid, s.sandbox_kill)
    check("decoy_alive", decoy.poll() is None)
    decoy.kill()
    decoy.wait()
    st = json.load(open(os.path.join(s.d, "enforce_state.json")))
    check("state_records_kill", st["sandbox_kills"] == 1 and st["sandbox_kill"]["why"] == "test"
          and st["sandbox_kill"]["used_mb"] == 40 * 1024, st)
    check("state_after_kill", s.memfd is None and not s.hard_busy)
    if hasattr(me, "Channel"):
        ev = [e for e in me.CH.sent if e.get("kind") == "sandbox"]
        check("channel_kill_event", [e["ev"] for e in ev] == ["killing", "kill"] and ev[1]["pid"] == sentry.pid, ev)
    s2 = me.Sb(s.spec)
    check("restart_keeps_record", s2.sandbox_kills == 1 and s2.sandbox_kill["why"] == "test")
    s3 = sandbox("nothing-left")
    s3.kill_sandbox(40 * G, LIM, "test")
    check("nothing_to_kill", s3.sandbox_kills == 0 and s3.sandbox_kill is None)
else:
    print("kill_sandbox checks skipped: no /proc (Linux only)")

shutil.rmtree(W)
print("memenforce_test: %s" % ("FAILED: " + ", ".join(fails) if fails else "passed"))
sys.exit(1 if fails else 0)

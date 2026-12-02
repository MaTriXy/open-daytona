"""Unit test of the memory enforcer (sbxd/memenforce.py): the OOM kill's choice of victim, the backstop (parsing the
`runsc ps` table, choosing the victim, and escalating to a whole-sandbox kill when `runsc ps` cannot name one or the
sandbox stays past the hard line). runsc is a fake script here. For the OOM kill it is a simulated sandbox (SIM
below) on a virtual clock, where a control call (ps, read, kill) costs 0.05 s and a `runsc exec` 3 s, as on a loaded
or emulated host: an allocator that ends 1 s after the limit is crossed must still be the victim, and no second
victim may be chosen while the first is still exiting, even when `runsc ps` or a status read answers late. A fast
allocator (dd ending 0.6 s after half the limit) must be killed from a snapshot with one `runsc kill`, and processes
whose status reads stall are judged by what the others hold and by `ps`'s CPU columns, never by a guess at a
bystander. The whole-sandbox kill is run against stand-in processes whose command lines look like a sandbox's
runsc-sandbox and runsc-gofer (Linux only: it reads /proc). Needs no sandbox, no runsc and no root.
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
# killed, or always when `stalled` is set (a process inside one large system call on its memory). `ps` shows each
# process's `c` (C, default 0) and `cpu` (TIME, default 5s).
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
            "0 %d 0 1 %d ? 01:42 %s %s\n" % (k, p.get("c", 0), p.get("cpu", "5s"), p["comm"])
            for k, p in sorted(live.items()))
    elif args[0] == "read":
        pid, f = int(args[2].split("/")[2]), args[2].split("/")[3]
        if pid not in live:
            rc, out = 1, "no such process"
        elif f == "status":
            delay = live[pid]["slow"] if live[pid]["killed_at"] is not None or live[pid].get("stalled") else 0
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
SLOW_TIMEOUT = max(1.0, 8 * call_cost())  # 8 fake calls can start at once
LATE = 2 * SLOW_TIMEOUT
me.READ_FAST = SLOW_TIMEOUT  # a status read slower than this counts as unreadable
me.READ_BUDGET = 20 * SLOW_TIMEOUT  # all reads of one choice: never the limit here unless a test sets it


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

# fast allocator: dd's whole buffer shows in its VmRSS from the start, and it ends 0.6 s (virtual) after the charge
# passes half the limit. A snapshot taken there (ps and 4 reads: calls 0-4) names it, and at the limit only
# `runsc kill` is left (call 5): dd is killed. Choosing then instead (ps and the reads, 0.35 s) comes after dd's end.
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, 0.6, 0.1)}
s, sim = simbox("fast-alloc", procs)
s.used = 600 << 20
check("snapshot_wanted_past_fraction", s.want_snapshot(s.used, me.GB, 100.0))
s.snapshot(s.used, me.GB)
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
S = sim()
check("fast_allocator_killed_from_snapshot", S["kills"] == [15] and outcomes(S)["15"] == "killed"
      and outcomes(S)["3"] is None and S["calls"][5] == "kill", (S["kills"], outcomes(S), S["calls"][:7]))
s, sim = simbox("fast-alloc-nosnap", procs)
for _ in range(7):  # the same virtual time as the snapshot above, spent elsewhere
    s.runsc("ps", s.spec["cid"])
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
S = sim()
check("fast_allocator_missed_without_snapshot", S["kills"] == [] and outcomes(S)["15"] == "exited",
      (S["kills"], outcomes(S)))

# the snapshot's process has gone since: the victim is chosen at the limit, the guard included
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, None, 0.1),
         16: ("dd2", 1100 << 10, None, 0.1)}
s, sim = simbox("snap-gone", procs)
s.snapshot(600 << 20, me.GB)
S = sim()
S["procs"]["15"]["outcome"] = "exited"
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
check("snapshot_gone_chooses_again", sim()["kills"] == [16] and outcomes(sim())["3"] is None, (sim()["kills"]))

# when snapshots are taken: none under SNAP_FRACTION of the limit; SNAP_SLOW apart while the charge is flat;
# SNAP_FAST apart while it climbs; none while one is being taken
s, sim = simbox("snap-when", {1: ("sh", 4000, None, 0.1)})
G = me.GB
s.snap_used, s.snap_t = 600 << 20, 100.0
check("snap_none_under_fraction", not s.want_snapshot(int(me.SNAP_FRACTION * G) - 1, G, 200.0))
check("snap_flat_waits_slow", not s.want_snapshot(610 << 20, G, 100.0 + me.SNAP_SLOW - 0.1)
      and s.want_snapshot(610 << 20, G, 100.0 + me.SNAP_SLOW + 1e-6))
rise = (600 << 20) + int(me.SNAP_RISE * G) + (1 << 20)
check("snap_climbing_fast", not s.want_snapshot(rise, G, 100.0 + me.SNAP_FAST / 2)
      and s.want_snapshot(rise, G, 100.0 + me.SNAP_FAST + 1e-6))
s.snap_busy = True
check("snap_one_at_a_time", not s.want_snapshot(rise, G, 200.0))

# dd's status never answers within READ_FAST (it is inside its one large read()): the charge the readable processes
# do not explain is its estimated VmRSS, so it is the victim, without waiting for its read
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 15: ("dd", 1536 << 10, None, 0.1, LATE)}
s, sim = simbox("stalled", procs)
S = sim()
S["procs"]["15"]["stalled"] = True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
v = s.choose_victim(me.GB)
check("stalled_allocator_estimated", v and v[0] == 15 and v[1]["state"] == "estimated" and v[2] == [15]
      and v[1]["rss_kb"] > 1000 << 10, v)
s.oom_kill(1100 << 20, me.GB)
check("stalled_allocator_killed", sim()["kills"] == [15] and outcomes(sim())["3"] is None, sim()["kills"])

# every status read stalls (the whole sandbox is busy): processes read before count with their last status, and the
# one never read (dd, which started since) holds the rest; the sleeping bystander is never the victim
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1, LATE), 15: ("dd", 1536 << 10, None, 0.1, LATE)}
s, sim = simbox("all-stalled", procs)
s.known = {3: {"rss_kb": 2600, "adj": 0, "comm": "sleep", "state": "S"}}  # read by an earlier snapshot
S = sim()
for k in ("3", "15"):
    S["procs"][k]["stalled"] = True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
check("all_stalled_unknown_one_killed", sim()["kills"] == [15] and outcomes(sim())["3"] is None, sim()["kills"])

# two processes never read and both stalled: neither is guessed at, so nothing is killed on a guess
s, sim = simbox("two-unknown", procs)
S = sim()
for k in ("3", "15"):
    S["procs"][k]["stalled"] = True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
v = s.choose_victim(me.GB)
check("two_unknown_no_guess", v is None or v[0] not in (3, 15), v)

# dd started with its shells (timeout, bash), none of them read yet, and every read stalls: of the three never read,
# only dd is running (C 98 in `ps`), so it holds the rest and is the victim; the shells (C 0-1) are not guessed at
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1, LATE), 13: ("timeout", 1000, None, 0.1, LATE),
         14: ("bash", 3000, None, 0.1, LATE), 18: ("dd", 1536 << 10, None, 0.1, LATE)}
s, sim = simbox("busy-unknown", procs)
s.known = {3: {"rss_kb": 2600, "adj": 0, "comm": "sleep", "state": "S"}}
S = sim()
for k, c in (("3", 0), ("13", 0), ("14", 1), ("18", 98)):
    S["procs"][k]["stalled"], S["procs"][k]["c"] = True, c
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
check("busy_unknown_killed", sim()["kills"] == [18] and outcomes(sim())["3"] is None, sim()["kills"])
S = sim()
S["procs"]["14"]["c"] = 90  # two running and never read: no verdict
for k in ("18",):
    S["procs"][k]["killed_at"], S["procs"][k]["outcome"] = None, None
S["kills"] = []
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.known = {3: {"rss_kb": 2600, "adj": 0, "comm": "sleep", "state": "S"}}
check("two_busy_unknown_no_guess", s.choose_victim(me.GB) is None)

# a running process (C 98) is not read when the others decide it: reading its status would block behind its call
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 14: ("bash", 3000, None, 0.1),
         18: ("dd", 1536 << 10, None, 0.1)}
s, sim = simbox("busy-not-read", procs)
S = sim()
S["procs"]["18"]["c"] = 98
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 1100 << 20
v = s.choose_victim(me.GB)
check("running_process_not_read", v and v[0] == 18 and v[1]["state"] == "estimated"
      and sim()["calls"].count("read") == 4, (v and v[:2], sim()["calls"]))

# a snapshot with two running processes never read leaves them unread (no verdict) rather than stall on them
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 14: ("bash", 3000, None, 0.1),
         18: ("dd", 1536 << 10, None, 0.1)}
s, sim = simbox("snap-undecided", procs)
S = sim()
S["procs"]["14"]["c"], S["procs"]["18"]["c"] = 90, 98
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 400 << 20
s.snapshot(s.used, me.GB)
S = sim()
check("snapshot_undecided_reads_no_running", s.snap and s.snap[1] is None and S["calls"].count("read") == 2,
      (s.snap, S["calls"]))

# a snapshot below the limit judges as if at the limit: an idle 300 MB process does not outweigh a running process
# never read, which may hold the other 700 MB by the time the snapshot is used
procs = {1: ("sh", 4000, None, 0.1), 3: ("holder", 300 << 10, None, 0.1), 18: ("alloc", 50 << 10, None, 0.1)}
s, sim = simbox("snap-at-limit", procs)
S = sim()
S["procs"]["18"]["c"] = 98
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 360 << 20
s.snapshot(s.used, me.GB)
check("snapshot_judged_at_the_limit", s.snap and s.snap[1] and s.snap[1][0] == 18, s.snap)

# dd has exited and its memory, still charged, is being released (the charge falls); a shell just started (C 99) is
# never read: it is not blamed for that memory, and nothing is killed
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 21: ("timeout", 1000, None, 0.1, LATE)}
s, sim = simbox("released-not-new", procs)
S = sim()
S["procs"]["21"]["c"], S["procs"]["21"]["cpu"], S["procs"]["21"]["stalled"] = 99, "0s", True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
now = time.time()
s.hist.extend([(now - 0.3, 1500 << 20), (now - 0.2, 1450 << 20), (now - 0.1, 1420 << 20), (now, 1400 << 20)])
s.used = 1400 << 20
check("new_process_not_blamed_for_released_memory", not s.charge_rising() and s.choose_victim(me.GB) is None)

# a process writing fresh memory by page faults (python's b'x' * (6 << 30)): C 95, but TIME only 30 ms, as gVisor
# charges no fault time to it; never read, the charge rising: a snapshot names it (one judging CPU time named nobody)
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 24: ("python3", 1500 << 10, None, 0.1, LATE)}
s, sim = simbox("fault-allocator", procs)
S = sim()
S["procs"]["24"]["c"], S["procs"]["24"]["cpu"], S["procs"]["24"]["stalled"] = 95, "30ms", True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
now = time.time()
s.hist.extend([(now - 0.3, 1200 << 20), (now - 0.2, 1500 << 20), (now - 0.1, 1800 << 20), (now, 2100 << 20)])
s.used = 2100 << 20
s.snapshot(s.used, 4 * me.GB)
check("fault_allocator_named_by_snapshot", s.snap and s.snap[1] and s.snap[1][0] == 24
      and s.snap[1][1]["state"] == "estimated", s.snap)

# a running allocator read long ago (census: 50 MB) and an idle 300 MB holder: the allocator's old VmRSS is stale, so
# it counts as never read and holds the rest (~700 MB), more than the holder: it is the victim, as for the kernel
procs = {1: ("sh", 4000, None, 0.1), 3: ("holder", 300 << 10, None, 0.1), 18: ("alloc", 700 << 10, None, 0.1, LATE)}
s, sim = simbox("stale-running", procs)
s.known = {18: {"rss_kb": 50 << 10, "adj": 0, "comm": "alloc", "state": "S"}}
S = sim()
S["procs"]["18"]["c"], S["procs"]["18"]["stalled"] = 98, True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 1050 << 20
v = s.choose_victim(me.GB)
check("stale_running_counts_as_unknown", v and v[0] == 18 and v[1]["state"] == "estimated", v and v[:2])

# dd has exited, its memory still charged; the processes left are idle and known from before, their reads stalling
# now: together they hold far less than the limit, so the sleeping bystander is not the victim
procs = {1: ("sh", 4000, None, 0.1), 2: ("sleep", 2600, None, 0.1, LATE), 16: ("sleep", 4000, None, 0.1, LATE)}
s, sim = simbox("exited-all-cached", procs)
s.known = {2: {"rss_kb": 2600, "adj": 0, "comm": "sleep", "state": "S"},
           16: {"rss_kb": 4000, "adj": 0, "comm": "sleep", "state": "S"}}
S = sim()
for k in ("2", "16"):
    S["procs"][k]["stalled"] = True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used, s.busy = 1100 << 20, True
s.oom_kill(1100 << 20, me.GB)
check("exited_allocator_cached_bystanders_kept", sim()["kills"] == [], sim()["kills"])

# a process that allocates in bursts (C 30, idle-looking) read at 100 MB earlier, at 1 GB now: the last reads give no
# victim, so it is read again at the limit, and it is the victim
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 20: ("python3", 1000 << 10, None, 0.1)}
s, sim = simbox("bursty", procs)
s.known = {3: {"rss_kb": 2600, "adj": 0, "comm": "sleep", "state": "S"},
           20: {"rss_kb": 100 << 10, "adj": 0, "comm": "python3", "state": "S"}}
S = sim()
S["procs"]["20"]["c"] = 30
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 1100 << 20
v = s.choose_victim(me.GB)
check("bursty_allocator_reread_at_limit", v and v[0] == 20 and v[1]["rss_kb"] == 1000 << 10, v and v[:2])

# dd writing a 6 GiB buffer in one read() (~4.3 s): snapshots taken during it take 0.6-0.8 s, so the freshest can be
# 1.4 s old at the limit; it still names dd, and the kill is the first call (a 1.0 s cap made it choose again, and dd
# exited 0 while that choice stalled)
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 45: ("dd", 4 << 20, None, 0.1)}
s, sim = simbox("dd6-old-snapshot", procs)
s.snap = (time.time() - 1.4, (45, {"rss_kb": 4 << 20, "adj": 0, "comm": "dd", "state": "estimated"}, [45], 4 << 30))
s.used, s.busy = 4200 << 20, True
s.oom_kill(4200 << 20, 4 * me.GB)
S = sim()
check("dd6_older_snapshot_used", S["kills"] == [45] and S["calls"][0] == "kill" and outcomes(S)["3"] is None,
      (S["kills"], S["calls"][:3]))

# a snapshot does not read again an idle process read SNAP_REREAD ago or less (its reads can stall), but does read a
# process never read
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 4: ("bash", 3000, None, 0.1)}
s, sim = simbox("snap-no-reread", procs)
s.known = {3: {"rss_kb": 2600, "adj": 0, "comm": "sleep", "state": "S"}}
s.read_t = {3: time.time() - 0.5}
s.used = 400 << 20
s.snapshot(s.used, me.GB)
check("snapshot_skips_recent_reads", sim()["calls"].count("read") == 2, sim()["calls"])

# a read whose output a stray child of runsc holds open past the kill (a session of its own, 3 s) still ends at its
# timeout
d = os.path.join(me.SBX, "held-pipe")
os.makedirs(os.path.join(d, "state"), exist_ok=True)
held = os.path.join(d, "held.sh")
with open(held, "w") as f:
    f.write('python3 -c "import os, time; os.setsid(); time.sleep(3)" &\nsleep 10\n')
s = me.Sb({"id": "held-pipe", "memory_gb": 1, "state_dir": os.path.join(d, "state"), "runsc": ["/bin/sh", held],
           "cid": "c-held"})
t0 = time.time()
st = s.proc_status(15, 0.3)
check("timeout_not_held_by_child_pipe", st == "timeout" and time.time() - t0 < 1.5, (st, round(time.time() - t0, 2)))

# while the last snapshot's victim (named for the unaccounted charge) still runs and the charge climbs, a snapshot
# keeps it after a `ps` alone, with no status read that could hold up the kill
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 45: ("dd", 1 << 20, None, 0.1)}
s, sim = simbox("keep-victim", procs)
S = sim()
S["procs"]["45"]["c"] = 97
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.snap = (time.time() - 0.1, (45, {"rss_kb": 500 << 10, "adj": 0, "comm": "dd", "state": "estimated"}, [45], 510 << 20))
s.used = 700 << 20
s.snapshot(s.used, me.GB)
check("snapshot_keeps_running_victim_with_ps_only", s.snap[1] and s.snap[1][0] == 45 and sim()["calls"] == ["ps"],
      (s.snap[1] and s.snap[1][:2], sim()["calls"]))

# a census starts under a quarter of the limit and its `ps` stalls; an allocator then passes the quarter: a snapshot
# starts at once, not after the census (they shared one busy flag, and a dd at 1.6 GB/s reached the limit first)
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1)}
s, sim = simbox("census-and-snapshot", procs)
S = sim()
S["ps_delay_once"] = LATE
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.background(100 << 20, me.GB, 1000.0)
time.sleep(0.2)
census_running = s.census_busy
s.background(400 << 20, me.GB, 1000.1)
check("snapshot_starts_while_census_runs", census_running and s.snap_busy, (census_running, s.snap_busy))
while s.census_busy or s.snap_busy:
    time.sleep(0.05)

# a status read from before an exec (pid 20 was a shell, now dd) is not used for dd
procs = {1: ("sh", 4000, None, 0.1), 3: ("sleep", 2600, None, 0.1), 20: ("dd", 1536 << 10, None, 0.1, LATE)}
s, sim = simbox("exec-cache", procs)
s.known = {20: {"rss_kb": 3000, "adj": 0, "comm": "bash", "state": "S"}}
S = sim()
S["procs"]["20"]["stalled"] = True
json.dump(S, open(os.path.join(s.d, "sim.json"), "w"))
s.used = 1100 << 20
v = s.choose_victim(me.GB)
check("cache_not_used_across_exec", v and v[0] == 20 and v[1]["state"] == "estimated", v)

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

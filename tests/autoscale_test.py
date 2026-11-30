"""slurm/autoscale.py's decisions (decide()), on made-up pilots and load. No Slurm or gateway needed.

usage: python3 tests/autoscale_test.py
"""
import argparse, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "slurm"))
from autoscale import decide  # noqa: E402

fails = []
T0 = 1_000_000.0
DAY = 86400


def check(name, ok, detail=""):
    print("%-58s %s %s" % (name, "PASS" if ok else "FAIL", detail if not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def cfg(**kw):
    c = dict(baseline=2, baseline_shape="16:64", baseline_time="7-00:00:00", shape="32:64", time="1-00:00:00",
             partitions=["main", "shared"], ceiling=300, up=0.7, down=0.5, idle_min=30, pending_max_min=5,
             cooldown_min=10, retire_min=40, interval=15)
    c.update(kw)
    return argparse.Namespace(**c)


def pilot(job, slot, cores=16, state="RUNNING", used=0, live=True, warming=False, drain=False, gw_drain=None,
          submit=T0 - 3600, end=T0 + 5 * DAY, parts=("main",)):
    return {"job": job, "slot": slot, "state": state, "parts": set(parts), "submit": submit, "end": end,
            "cores": cores, "live": live and state == "RUNNING", "warming": warming,
            "n_cpus": (cores - max(4, cores // 8)) if live and state == "RUNNING" else None, "used": used,
            "drain": drain, "gw_drain": drain if gw_drain is None else gw_drain}


def base(used=(0, 0)):
    return [pilot("100", 0, used=used[0]), pilot("101", 1, used=used[1])]


def adm(running, queued=0):
    return {"running": running, "queued": queued, "cores_per_sandbox": 0.8}


FITS = {"main": True, "shared": True}


def kinds(acts):
    return [a[0] for a in acts]


# baseline: 2 x 16 cores -> 12 usable each -> capacity 30
acts = decide(T0, base(), adm(10), cfg(), set(), FITS, {})
check("light load on the baseline: nothing to do", acts == [], acts)

acts = decide(T0, base(), adm(21), cfg(), set(), FITS, {})
check("demand 21 = 0.7 x 30: not over, no submit", acts == [], acts)

acts = decide(T0, base(), adm(20, queued=2), cfg(), set(), FITS, {})
check("demand 22 > 0.7 x 30: one elastic pilot in main, slot 2",
      acts == [("submit", 2, 32, 64, "main", "1-00:00:00")], acts)

acts = decide(T0, base(), adm(30, queued=40), cfg(), {"main"}, FITS, {})
check("another pool pending in main: the pilot goes to shared", acts == [("submit", 2, 32, 64, "shared", "1-00:00:00")], acts)

acts = decide(T0, base(), adm(30, queued=40), cfg(), {"main"}, {"main": True, "shared": False}, {})
check("main yielded and shared has no room: no submit, a note", kinds(acts) == ["note"], acts)

acts = decide(T0, base(), adm(30, queued=40), cfg(), set(), {"main": False, "shared": True}, {})
check("main has no node with room: shared", acts[0][4] == "shared", acts)

acts = decide(T0, base(), adm(30, queued=40), cfg(time="main=1-00:00:00,shared=1:00:00"), {"main"}, FITS, {})
check("per-partition walltime: shared gets 1:00:00", acts == [("submit", 2, 32, 64, "shared", "1:00:00")], acts)

p = base() + [pilot("102", 2, cores=32, state="PENDING", submit=T0 - 60)]
acts = decide(T0, p, adm(30, queued=40), cfg(), set(), FITS, {})
check("a pilot already queued: no second one (one at a time)", acts == [], acts)

p = base() + [pilot("102", 2, cores=32, warming=True)]
acts = decide(T0, p, adm(30, queued=40), cfg(), set(), FITS, {})
check("a pilot still warming: no second one", acts == [], acts)

p = base() + [pilot("102", 2, cores=32, used=30)]
acts = decide(T0, p, adm(50, queued=10), cfg(), set(), FITS, {})
check("ready elastic pilot, demand 60 > 0.7 x 65: next one is slot 3",
      acts == [("submit", 3, 32, 64, "main", "1-00:00:00")], acts)

p = base() + [pilot("102", 2, cores=32, state="PENDING", submit=T0 - 60)]
acts = decide(T0, p, adm(30, queued=40), cfg(), {"main"}, FITS, {})
check("our pilot queued in main while another pool pends there: cancelled",
      acts[0][:2] == ("cancel", "102") and "yield" in acts[0][2], acts)
check("... and the replacement goes to shared in the same tick", acts[1:] == [("submit", 2, 32, 64, "shared", "1-00:00:00")],
      acts)

mem = {}
p = base() + [pilot("102", 2, cores=32, state="PENDING", submit=T0 - 6 * 60)]
acts = decide(T0, p, adm(30, queued=40), cfg(), set(), FITS, mem)
check("queued over 5 min: cancelled, main cools down, shared instead",
      acts == [("cancel", "102", "queued over 5 min"), ("submit", 2, 32, 64, "shared", "1-00:00:00")], acts)
acts = decide(T0 + 60, base(), adm(30, queued=40), cfg(), set(), FITS, mem)
check("main still cooling down a minute later: shared", acts[0][4] == "shared", acts)
acts = decide(T0 + 11 * 60, base(), adm(30, queued=40), cfg(), set(), FITS, mem)
check("cooldown over: main again", acts[0][4] == "main", acts)

p = [pilot("100", 0), pilot("101", 1)] + [pilot(str(200 + i), 2 + i, cores=32, used=35) for i in range(8)]
acts = decide(T0, p, adm(300, queued=50), cfg(), set(), FITS, {})
check("capacity 30 + 8 x 35 = 310 >= ceiling 300: no submit", acts == [], acts)

# scale down
mem = {}
p = base(used=(3, 2)) + [pilot("102", 2, cores=32, used=0)]
acts = decide(T0, p, adm(5), cfg(), set(), FITS, mem)
check("demand 5 <= 0.5 x 30: surplus starts, nothing drained yet", acts == [] and mem["surplus_since"] == T0, acts)
acts = decide(T0 + 29 * 60, p, adm(5), cfg(), set(), FITS, mem)
check("29 min of surplus: still nothing", acts == [], acts)
acts = decide(T0 + 30 * 60, p, adm(5), cfg(), set(), FITS, mem)
check("30 min of surplus: the elastic pilot is drained", kinds(acts) == ["drain"] and acts[0][1] == "102", acts)

mem = {}
decide(T0, p, adm(5), cfg(), set(), FITS, mem)
decide(T0 + 20 * 60, p, adm(20), cfg(), set(), FITS, mem)
acts = decide(T0 + 31 * 60, p, adm(5), cfg(), set(), FITS, mem)
check("surplus interrupted at 20 min: the 30 min start over", acts == [], acts)

mem = {}
acts = decide(T0, base(), adm(0), cfg(), set(), FITS, mem)
acts += decide(T0 + DAY, base(), adm(0), cfg(), set(), FITS, mem)
check("baseline only, no load for a day: never drained", acts == [], acts)

mem = {}
p = base() + [pilot("102", 2, cores=32, used=4, submit=T0 - 7200), pilot("103", 3, cores=32, used=1, submit=T0 - 3600)]
decide(T0, p, adm(5), cfg(), set(), FITS, mem)
acts = decide(T0 + 30 * 60, p, adm(5), cfg(), set(), FITS, mem)
check("of two elastic pilots the one with fewer sandboxes is drained", acts == [acts[0]] and acts[0][1] == "103", acts)

mem = {}
p = base() + [pilot("102", 2, cores=32, used=10)]
decide(T0, p, adm(22), cfg(), set(), FITS, mem)
acts = decide(T0 + 3600, p, adm(22), cfg(), set(), FITS, mem)
check("demand 22 > 0.5 x 30 left without it: kept", acts == [], acts)

# drained pilots
mem = {}
p = base() + [pilot("102", 2, cores=32, used=0, drain=True)]
acts = decide(T0, p, adm(5), cfg(), set(), FITS, mem)
check("drained and empty, first seen: wait one interval", acts == [], acts)
acts = decide(T0 + 15, p, adm(5), cfg(), set(), FITS, mem)
check("drained and empty one interval later: cancelled", acts == [("cancel", "102", "drained and empty")], acts)

mem = {}
p = base() + [pilot("102", 2, cores=32, used=3, drain=True)]
decide(T0, p, adm(5), cfg(), set(), FITS, mem)
acts = decide(T0 + 600, p, adm(5), cfg(), set(), FITS, mem)
check("drained with 3 sandboxes left: not cancelled", acts == [], acts)

mem = {}
p = base() + [pilot("102", 2, cores=32, used=0, drain=True, gw_drain=False)]
decide(T0, p, adm(5), cfg(), set(), FITS, mem)
acts = decide(T0 + 600, p, adm(5), cfg(), set(), FITS, mem)
check("drain written but the gateway has not seen it: not cancelled", acts == [], acts)

p = base(used=(12, 12)) + [pilot("102", 2, cores=32, used=3, drain=True)]
acts = decide(T0, p, adm(27, queued=5), cfg(), set(), FITS, {})
check("load back while a pilot drains: it is undrained, nothing submitted",
      acts == [("undrain", "102", acts[0][2])] if acts else False, acts)

# baseline upkeep and walltime
acts = decide(T0, [pilot("100", 0)], adm(0), cfg(), set(), {"main": False, "shared": False}, {})
check("a baseline pilot gone: resubmitted (queued if no room)",
      acts == [("submit", 1, 16, 64, "main", "7-00:00:00")], acts)

acts = decide(T0, [pilot("100", 0), pilot("101", 1, end=T0 + 30 * 60)], adm(0), cfg(), set(), FITS, {})
check("a baseline pilot 30 min from its walltime: drained and replaced",
      acts == [("drain", "101", "walltime ends in 30 min"), ("submit", 1, 16, 64, "main", "7-00:00:00")], acts)

p = base() + [pilot("102", 2, cores=32, state="PENDING", submit=T0 - 60)]
acts = decide(T0, p, adm(3), cfg(), set(), FITS, {})
check("an elastic pilot still queued when load fell: cancelled", kinds(acts) == ["cancel"] and acts[0][1] == "102", acts)

p = base() + [pilot("102", 0, state="PENDING", submit=T0 - 3600)]
acts = decide(T0, [pilot("100", 1), pilot("102", 0, state="PENDING", submit=T0 - 3600)], adm(0), cfg(), set(), FITS, {})
check("a queued baseline pilot is never cancelled for waiting", acts == [], acts)

print("autoscale_test: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

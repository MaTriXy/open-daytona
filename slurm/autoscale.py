"""Elastic pilots for a pool whose gateway reads the registry (--registry-dir): keeps a baseline of pilots, adds one
pilot at a time when admitted plus queued sandboxes pass a share of the capacity that takes creates, and ends surplus
pilots after draining them. Run it on a login node, beside the gateway, as a long-running service.

usage: bash -c '. slurm/common.sh && exec python3 -I slurm/autoscale.py [--once] [--dry-run]'
       (common.sh loads open-daytona.env; the SBX_AS_* variables below can live there)

Every --interval seconds it reads the gateway's /v1/health (admission: running, queued, cores per sandbox; each node's
cores, sandboxes and drain state), squeue (our jobs), the registry, and, before a submit, the nodes' free cores and
memory (scontrol). Then (decide(), which tests/autoscale_test.py covers):
- Baseline: slots 0..BASELINE-1 always have a pilot of BASELINE_SHAPE, running or queued; one that ends is resubmitted.
- Scale up: when running + queued > UP x the capacity of the ready, undrained pilots, and no pilot is queued or warming
  (one at a time), first undrain a draining pilot, else submit one pilot of SHAPE to the first partition of
  PARTITIONS that has a node with room for it now. Not past CEILING sandboxes of capacity.
- Yield: no submit to a partition where a job of ours matching YIELD_TO (another pool's pilots) is pending; that
  partition's nodes are excluded from submits to the others (partitions can share nodes); a pilot of ours queued there
  is cancelled. A queued elastic pilot that has not started after PENDING_MAX minutes is cancelled and its partition
  skipped for COOLDOWN minutes, so a pilot never sits in a queue ahead of other work.
- Scale down: when running + queued <= DOWN x the capacity left without the least-loaded elastic pilot, for IDLE minutes
  in a row, that pilot is drained ("drain": true in its registry entry: the gateway gives it no new creates and stops
  counting its cores) and cancelled (stop_pilots.sh, which packs its traces first) once the gateway reports it drained
  and empty. Sandboxes live at most the pool's TTL, so a drain ends within it. Baseline pilots are never drained for
  load.
- Retire: a pilot within RETIRE minutes of its walltime is drained, so its sandboxes end before Slurm kills it, and
  (if a baseline slot) replaced at once.
A pilot it submitted that ends within FAILED_START minutes without its daemon ever reaching the gateway counts as a
failed start: its node is excluded from submits for a day and its partition cools down, so a broken node or setting
cannot make it resubmit every tick.
Cancels touch only pilots of this pool: entries of its registry and jobs this scaler submitted (STATE file).
Assumes the gateway reaches the daemons directly (no relay): a replacement may reuse a retiring pilot's slot.

env (flag): SBX_AS_GATEWAY (--gateway, http://127.0.0.1:8790), SBX_AS_BASELINE (2), SBX_AS_BASELINE_SHAPE (16:64),
  SBX_AS_SHAPE (32:64: cores:GB of an elastic pilot), SBX_AS_TIME (1-00:00:00: its walltime, or part=time pairs
  for partitions with different limits; keep each over RETIRE), SBX_AS_PARTITIONS
  (SBX_PARTITION: in order of preference), SBX_AS_CEILING (300), SBX_AS_UP (0.7), SBX_AS_DOWN (0.5), SBX_AS_IDLE_MIN
  (30), SBX_AS_PENDING_MAX_MIN (5), SBX_AS_COOLDOWN_MIN (10), SBX_AS_RETIRE_MIN (40), SBX_AS_INTERVAL (15),
  SBX_AS_FAILED_START_MIN (5),
  SBX_AS_YIELD_TO (regex on job names; empty: yield to nothing). Log: $SBX_LOGS/autoscale.jsonl. State (the jobs it
  submitted): $SBX_LOGS/autoscale-state.json.
Python 3.9+, standard library only.
"""
import argparse, json, os, re, subprocess, sys, time, urllib.request

SLURM_TIME = "%Y-%m-%dT%H:%M:%S"
BAD_NODE = re.compile(r"DOWN|DRAIN|FAIL|MAINT|RESERVED|NOT_RESPONDING|POWER", re.I)


def shape(s):
    c, m = s.split(":")
    return int(c), int(m)


def usable(cores):
    """Cores a pilot's daemon gives sandboxes: it keeps the last eighth, at least 4, for image builds (sbxd.py)."""
    return cores - max(4, cores // 8) if cores >= 16 else cores


def cap_of(cores, cps):
    return int(cores / cps + 1e-9)


def walltime(spec, part):
    """SBX_AS_TIME is one walltime, or part=time pairs ("main=1-00:00:00,short=1:00:00": a site may send long jobs
    only to some partitions); a partition not named gets the unnamed entry, else the first."""
    pairs = [x.split("=", 1) if "=" in x else ["", x] for x in spec.split(",") if x]
    d = dict(pairs)
    return d.get(part) or d.get("") or pairs[0][1]


def decide(now, pilots, adm, cfg, yield_parts, fits, mem):
    """One tick's actions. Pure: everything it reads is in its arguments, everything it remembers is in `mem`.
    pilots: [{job, slot, state (PENDING|RUNNING), parts (set), submit, end, cores, live, warming, n_cpus, used,
              drain (registry), gw_drain (the gateway's view)}]
    adm: {running, queued, cores_per_sandbox}; cfg: argparse namespace; yield_parts: partitions where a YIELD_TO job
    is pending; fits: {partition: True if a node there has room for an elastic pilot now}; mem: {"surplus_since",
    "cooldown": {part: until}, "drain_seen": {job: t}}.
    -> [(action, ...)]: ("submit", slot, cores, mem_gb, part, time), ("cancel", job, reason), ("drain", job, reason),
       ("undrain", job, reason), ("note", what) for a scale-up that found no room."""
    acts = []
    cps = adm["cores_per_sandbox"]
    B = cfg.baseline
    mem.setdefault("cooldown", {})
    mem.setdefault("drain_seen", {})
    gone = set()

    def cancel(p, why):
        acts.append(("cancel", p["job"], why))
        gone.add(p["job"])

    def pcap(p):
        return cap_of(p["n_cpus"] if p.get("n_cpus") else usable(p["cores"]), cps)

    for p in pilots:
        if p["state"] != "PENDING":
            continue
        if p["parts"] & yield_parts:
            cancel(p, "yield: another pool's pilot is pending in %s" % ",".join(sorted(p["parts"] & yield_parts)))
        elif p["slot"] >= B and now - p["submit"] > cfg.pending_max_min * 60:
            cancel(p, "queued over %d min" % cfg.pending_max_min)
            for part in p["parts"]:
                mem["cooldown"][part] = now + cfg.cooldown_min * 60
    pending = [p for p in pilots if p["state"] == "PENDING" and p["job"] not in gone]
    running = [p for p in pilots if p["state"] == "RUNNING"]

    # drained pilots: cancel once the gateway has given them no creates for a tick and they are empty
    for p in running:
        if p["gw_drain"]:
            seen = mem["drain_seen"].setdefault(p["job"], now)
            if p["live"] and p["used"] == 0 and now - seen >= cfg.interval:
                cancel(p, "drained and empty")
        else:
            mem["drain_seen"].pop(p["job"], None)
    retiring = [p for p in running if p["end"] - now < cfg.retire_min * 60]
    for p in retiring:
        if not p["drain"] and p["job"] not in gone:
            acts.append(("drain", p["job"], "walltime ends in %d min" % ((p["end"] - now) // 60)))
            p["drain"] = True
    serving = [p for p in running if p not in retiring and p["job"] not in gone]
    ready = [p for p in serving if p["live"] and not p["warming"]]
    in_progress = pending + [p for p in serving if p not in ready]
    used_slots = {p["slot"] for p in pilots if p["job"] not in gone}

    def choose(need_fit=True):
        for part in cfg.partitions:
            if part in yield_parts or mem["cooldown"].get(part, 0) > now:
                continue
            if fits.get(part) or not need_fit:
                return part
        return None

    # baseline slots
    have = {p["slot"] for p in pending + serving}
    bc, bm = shape(cfg.baseline_shape)
    for s in range(B):
        if s not in have:
            part = choose() or choose(need_fit=False)
            if part:
                acts.append(("submit", s, bc, bm, part, cfg.baseline_time))
                in_progress.append({"slot": s})

    open_ = [p for p in ready if not p["drain"]]
    cap_open = sum(pcap(p) for p in open_)
    demand = adm["running"] + adm["queued"]
    if demand > cfg.up * cap_open:
        mem["surplus_since"] = None
        if not in_progress and cap_open < cfg.ceiling:
            drained = [p for p in serving if p["drain"]]
            if drained:
                p = max(drained, key=lambda p: p["used"])
                acts.append(("undrain", p["job"], "demand %d > %.2f x %d" % (demand, cfg.up, cap_open)))
            else:
                part = choose()
                ec, em = shape(cfg.shape)
                if part:
                    slot = min(s for s in range(B, 10 ** 6) if s not in used_slots)
                    acts.append(("submit", slot, ec, em, part, walltime(cfg.time, part)))
                else:
                    acts.append(("note", "scale-up wanted (demand %d > %.2f x %d) but no partition has room for %d "
                                         "cores / %d GB" % (demand, cfg.up, cap_open, ec, em)))
        return acts
    # not needed: an elastic pilot still queued while demand is low
    for p in pending:
        if p["slot"] >= B and demand <= cfg.down * cap_open:
            cancel(p, "no longer needed (demand %d)" % demand)
    elastic = [p for p in open_ if p["slot"] >= B]
    if not elastic:
        mem["surplus_since"] = None
        return acts
    cand = min(elastic, key=lambda p: (p["used"], -p["submit"]))
    if demand <= cfg.down * (cap_open - pcap(cand)):
        mem["surplus_since"] = mem.get("surplus_since") or now
        if now - mem["surplus_since"] >= cfg.idle_min * 60:
            acts.append(("drain", cand["job"], "surplus %d min: demand %d <= %.2f x %d" % (
                (now - mem["surplus_since"]) // 60, demand, cfg.down, cap_open - pcap(cand))))
    else:
        mem["surplus_since"] = None
    return acts


# -- reading the cluster and the gateway ---------------------------------------------------------------------------
def sh(*cmd, timeout=60):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError("%s: rc=%d %s" % (" ".join(cmd), r.returncode, r.stderr.strip()[:300]))
    return r.stdout


def tparse(s):
    try:
        return time.mktime(time.strptime(s, SLURM_TIME))
    except ValueError:
        return float("inf")   # N/A, Unknown, UNLIMITED


def hostnames(spec):
    return set(sh("scontrol", "show", "hostnames", spec).split()) if spec else set()


def our_jobs():
    out = sh("squeue", "-h", "-u", os.environ.get("USER", ""), "-o", "%i|%j|%T|%P|%V|%e|%C|%m")
    jobs = {}
    for line in out.splitlines():
        f = line.split("|")
        if len(f) == 8:
            jobs[f[0]] = {"job": f[0], "name": f[1], "state": f[2], "parts": set(f[3].split(",")),
                          "submit": tparse(f[4]), "end": tparse(f[5]), "cores": int(f[6])}
    return jobs


def nodes_room(parts, cores, mem_gb, exclude):
    """{partition: a node there has `cores` idle cores and `mem_gb` unallocated now}."""
    member = {}
    for line in sh("sinfo", "-h", "-N", "-o", "%N %P").splitlines():
        n, p = line.split()
        member.setdefault(p.rstrip("*"), set()).add(n)
    room = set()
    for line in sh("scontrol", "show", "node", "-o").splitlines():
        v = dict(kv.split("=", 1) for kv in line.split() if "=" in kv)
        try:
            free = int(v["CPUTot"]) - int(v["CPUAlloc"])
            free_gb = (int(v["RealMemory"]) - int(v.get("AllocMem", 0))) / 1024
        except (KeyError, ValueError):
            continue
        if not BAD_NODE.search(v.get("State", "")) and free >= cores and free_gb >= mem_gb:
            room.add(v["NodeName"])
    return {p: bool((member.get(p, set()) - exclude) & room) for p in parts}


class Scaler:
    def __init__(self, a):
        self.a = a
        self.home = os.environ["SBX_HOME"]
        self.registry = os.environ["SBX_REGISTRY"]
        self.token = open(os.path.expanduser(os.environ["SBX_TOKEN_FILE"])).read().strip()
        self.state_path = os.path.join(os.environ["SBX_LOGS"], "autoscale-state.json")
        self.log_path = os.path.join(os.environ["SBX_LOGS"], "autoscale.jsonl")
        self.mem = {}
        self.last_note = 0
        self.last_summary = None
        try:
            self.state = json.load(open(self.state_path))
        except (OSError, ValueError):
            self.state = {"submitted": {}}

    def log(self, ev, **kv):
        line = json.dumps(dict({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "ev": ev}, **kv))
        print(line, flush=True)
        with open(self.log_path, "a") as f:
            f.write(line + "\n")

    def save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def health(self):
        req = urllib.request.Request(self.a.gateway.rstrip("/") + "/v1/health",
                                     headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def reg_entries(self):
        out = {}
        for fn in os.listdir(self.registry):
            if fn.endswith(".json"):
                try:
                    e = json.load(open(os.path.join(self.registry, fn)))
                    out[str(e["job"])] = e
                except (OSError, ValueError, KeyError):
                    continue
        return out

    def set_drain(self, job, on):
        p = os.path.join(self.registry, "%s.json" % job)
        e = json.load(open(p))
        if on:
            e["drain"] = True
        else:
            e.pop("drain", None)
        tmp = p + ".drain-tmp"
        with open(tmp, "w") as f:
            f.write(json.dumps(e) + "\n")
        os.replace(tmp, p)

    def tick(self):
        a = self.a
        now = time.time()
        h = self.health()
        adm = h.get("admission") or {}
        if not adm:
            raise RuntimeError("the gateway runs without CPU admission (--cores-per-sandbox 0): nothing to scale by")
        jobs = our_jobs()
        reg = self.reg_entries()
        mine = set(reg) | set(self.state["submitted"])
        nodes = h.get("nodes") or {}
        for j, v in list(self.state["submitted"].items()):
            if j in jobs:
                if "j" + j in nodes:
                    v["live"] = True
                continue
            del self.state["submitted"][j]
            if v.get("live"):
                continue
            f = (sh("sacct", "-n", "-X", "-P", "-j", j, "-o", "NodeList,ElapsedRaw").strip().split("|") + ["", ""])[:2]
            node, elapsed = f[0], int(f[1]) if f[1].isdigit() else 0
            ran = node not in ("", "None", "None assigned")   # a job cancelled while queued ran nowhere
            if ran and elapsed < a.failed_start_min * 60:
                self.mem.setdefault("cooldown", {})[v.get("part")] = now + a.cooldown_min * 60
                self.state.setdefault("bad_nodes", {})[node] = now + 86400
                self.log("pilot_failed_start", job=j, node=node, part=v.get("part"),
                         log=os.path.join(os.environ["SBX_LOGS"], "pilot-%s.out" % j))
        self.state["bad_nodes"] = {n: t for n, t in self.state.get("bad_nodes", {}).items() if t > now}
        bad_nodes = set(self.state["bad_nodes"])
        pilots = []
        for j in sorted(mine & set(jobs)):
            q, e = jobs[j], reg.get(j, {})
            n = nodes.get("j" + j)
            slot = e.get("slot", self.state["submitted"].get(j, {}).get("slot"))
            if slot is None:
                m = re.search(r"-(\d+)$", q["name"])
                slot = int(m.group(1)) if m else 10 ** 6
            pilots.append({"job": j, "slot": int(slot), "state": q["state"], "parts": q["parts"],
                           "submit": q["submit"], "end": q["end"], "cores": q["cores"], "live": n is not None,
                           "warming": bool(n and n.get("warming")), "n_cpus": (n or {}).get("n_cpus"),
                           "used": ((n or {}).get("n_sandboxes", 0) + (n or {}).get("starting", 0)
                                    - (n or {}).get("n_stopped", 0)),
                           "drain": bool(e.get("drain")), "gw_drain": bool(n and n.get("drain"))})
        yield_parts = set()
        if a.yield_to:
            rx = re.compile(a.yield_to)
            for q in jobs.values():
                if q["state"] == "PENDING" and rx.search(q["name"]) and q["job"] not in mine:
                    yield_parts |= q["parts"]
        yield_nodes = set()
        for p in sorted(yield_parts):
            yield_nodes |= set(sh("sinfo", "-h", "-p", p, "-N", "-o", "%N").split())
        ec, em = shape(a.shape)
        fits = nodes_room(a.partitions, ec, em, hostnames(os.environ.get("SBX_EXCLUDE", "")) | yield_nodes | bad_nodes)
        acts = decide(now, pilots, adm, a, yield_parts, fits, self.mem)
        summary = {"running": adm["running"], "queued": adm["queued"], "capacity": adm.get("capacity"),
                   "pilots": {p["job"]: "%s%s%s%s used=%s" % (p["state"][0], "/live" if p["live"] else "",
                                                               "/warming" if p["warming"] else "",
                                                               "/drain" if p["drain"] else "", p["used"])
                              for p in pilots},
                   "yield": sorted(yield_parts), "fits": fits}
        if summary != self.last_summary or acts:
            self.log("tick", **summary)
            self.last_summary = summary
        for act in acts:
            self.do(act, mine, yield_nodes | bad_nodes)
        self.save()

    def do(self, act, mine, yield_nodes):
        kind = act[0]
        if kind == "note":
            if time.time() - self.last_note > 300:
                self.log("note", what=act[1])
                self.last_note = time.time()
            return
        if self.a.dry_run:
            self.log("dry_run", action=list(act))
            return
        if kind == "submit":
            _, slot, cores, mem_gb, part, wall = act
            env = dict(os.environ, SBX_EXCLUDE_ADD=",".join(sorted(yield_nodes)))
            r = subprocess.run(["bash", os.path.join(self.home, "slurm", "start_pilots.sh"),
                                "%d:%d:%d:%s:%s" % (slot, cores, mem_gb, part, wall)],
                               capture_output=True, text=True, timeout=120, env=env)
            job = r.stdout.strip().split(";")[0]
            if r.returncode or not job.isdigit():   # e.g. no node there could ever run it: try the next partition
                self.mem.setdefault("cooldown", {})[part] = time.time() + self.a.cooldown_min * 60
                self.log("submit_failed", slot=slot, part=part, rc=r.returncode, err=r.stderr.strip()[-300:])
                return
            self.state["submitted"][job] = {"slot": slot, "at": time.time(), "part": part, "cores": cores}
            self.save()
            self.log("submit", job=job, slot=slot, cores=cores, mem_gb=mem_gb, part=part, time=wall,
                     exclude_add=sorted(yield_nodes))
        elif kind == "cancel":
            _, job, why = act
            if job not in mine:   # never touch a job that is not this pool's
                self.log("refused_cancel", job=job, why=why)
                return
            r = subprocess.run(["bash", os.path.join(self.home, "slurm", "stop_pilots.sh"), job],
                               capture_output=True, text=True, timeout=300)
            self.log("cancel", job=job, why=why, rc=r.returncode, out=(r.stdout + r.stderr).strip()[-300:])
        elif kind in ("drain", "undrain"):
            _, job, why = act
            try:
                self.set_drain(job, kind == "drain")
            except (OSError, ValueError) as e:
                self.log(kind + "_failed", job=job, err=repr(e))
                return
            self.log(kind, job=job, why=why)


def main():
    E = os.environ.get
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--gateway", default=E("SBX_AS_GATEWAY", "http://127.0.0.1:8790"))
    ap.add_argument("--baseline", type=int, default=int(E("SBX_AS_BASELINE", "2")))
    ap.add_argument("--baseline-shape", default=E("SBX_AS_BASELINE_SHAPE", "16:64"))
    ap.add_argument("--baseline-time", default=E("SBX_TIME", "1-00:00:00"))
    ap.add_argument("--shape", default=E("SBX_AS_SHAPE", "32:64"))
    ap.add_argument("--time", default=E("SBX_AS_TIME", "1-00:00:00"))
    ap.add_argument("--partitions", default=E("SBX_AS_PARTITIONS", E("SBX_PARTITION", "")))
    ap.add_argument("--ceiling", type=int, default=int(E("SBX_AS_CEILING", "300")))
    ap.add_argument("--up", type=float, default=float(E("SBX_AS_UP", "0.7")))
    ap.add_argument("--down", type=float, default=float(E("SBX_AS_DOWN", "0.5")))
    ap.add_argument("--idle-min", type=float, default=float(E("SBX_AS_IDLE_MIN", "30")))
    ap.add_argument("--pending-max-min", type=float, default=float(E("SBX_AS_PENDING_MAX_MIN", "5")))
    ap.add_argument("--cooldown-min", type=float, default=float(E("SBX_AS_COOLDOWN_MIN", "10")))
    ap.add_argument("--retire-min", type=float, default=float(E("SBX_AS_RETIRE_MIN", "40")))
    ap.add_argument("--interval", type=float, default=float(E("SBX_AS_INTERVAL", "15")))
    ap.add_argument("--failed-start-min", type=float, default=float(E("SBX_AS_FAILED_START_MIN", "5")))
    ap.add_argument("--yield-to", default=E("SBX_AS_YIELD_TO", ""))
    ap.add_argument("--once", action="store_true", help="one tick, then exit")
    ap.add_argument("--dry-run", action="store_true", help="log the actions instead of taking them")
    a = ap.parse_args()
    a.partitions = [p for p in a.partitions.split(",") if p]
    if not a.partitions:
        raise SystemExit("give --partitions (or SBX_AS_PARTITIONS / SBX_PARTITION)")
    if a.down >= a.up:
        raise SystemExit("--down must be below --up, or a pilot added at --up is drained again")
    s = Scaler(a)
    s.log("start", **{k: v for k, v in vars(a).items() if k not in ("once",)})
    while True:
        try:
            s.tick()
        except Exception as e:  # a failed read (gateway restarting, slurmctld busy): skip this tick, never act on it
            s.log("tick_failed", err=repr(e)[:500])
        if a.once:
            return
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())

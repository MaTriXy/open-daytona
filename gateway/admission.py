"""CPU admission control: the gateway runs at most floor(live cores / cores_per_sandbox) sandboxes and queues the rest.

Why: with too many sandboxes per core, timing-sensitive tests fail and RL rewards drift away from what a hosted
sandbox gives (measured: ~0.19 core per sandbox drifted, ~0.8 core per sandbox matched). Each running sandbox takes
one slot whatever it requested: the measured threshold is per sandbox, and counting keeps the queue strictly FIFO
with no head-of-line blocking by large requests. A sandbox holds its slot from admission until it is deleted or
stopped; starting a stopped sandbox takes a slot again without waiting.

The running count is kept here and corrected from the nodes' health: after a probe round that began after the last
local change, it is set to the nodes' sum of (sandboxes + starting - stopped), which also catches sandboxes the
nodes reaped by idle TTL and nodes that went away.

A queued create is an Entry with a queue id ("q" + hex). The /v1 route blocks on it; the Daytona layers return the
queue id at once and the SDK polls it. A created sandbox carries the queue id in a reserved label, so the id keeps
resolving after a gateway restart. Python 3.9+, standard library only.
"""
import collections, json, threading, time, uuid

QID_LABEL = "open-daytona.qid"
RETRY_PAUSE = 2.0   # after a node refused an admitted create (503: no memory, warming), the queue head waits this long


class Entry:
    def __init__(self, spec, timeout):
        self.qid = "q" + uuid.uuid4().hex[:20]
        self.spec = spec
        self.t_enq = time.time()
        self.deadline = self.t_enq + timeout if timeout and timeout > 0 else None
        self.state = "queued"          # queued -> creating -> done | failed; queued -> expired | cancelled
        self.sandbox = None            # the node's sandbox record once created
        self.error = None              # (http status, message) when failed or expired
        self.cancel = False            # delete asked while creating: delete it once created
        self.t_end = None
        self.ev = threading.Event()

    def wait_secs(self):
        return round((self.t_end or time.time()) - self.t_enq, 3)


class Admission:
    def __init__(self, gw, cores_per_sandbox, default_timeout):
        self.gw = gw
        self.cps = float(cores_per_sandbox or 0)
        self.default_timeout = default_timeout
        self.cond = threading.Condition()
        self.queue = collections.deque()
        self.entries = collections.OrderedDict()   # qid -> Entry
        self.by_rid = {}                            # request_id -> qid
        self.running = 0
        self.changed_at = 0.0
        self.pause_until = 0.0
        self.order = 0                              # admissions so far (tests read FIFO order from the log)
        if self.enabled:
            threading.Thread(target=self._dispatch, daemon=True).start()

    @property
    def enabled(self):
        return self.cps > 0

    # -- capacity -----------------------------------------------------------------
    def cores(self):
        return sum(int(v["health"].get("n_cpus") or 0) for v in self.gw.live().values())

    def capacity(self):
        # the epsilon keeps floor(4 / 0.8) at 5: in binary floating point 4 / 0.8 is 4.999...
        return int(self.cores() / self.cps + 1e-9) if self.enabled else None

    def reconcile(self, used, round_started):
        """Called by the gateway after a full probe round; `used` = the nodes' running sandboxes."""
        with self.cond:
            if round_started > self.changed_at:
                creating = sum(1 for e in self.entries.values() if e.state == "creating")
                self.running = max(used, creating)
            self.cond.notify_all()

    def _changed(self, delta):
        with self.cond:
            self.running = max(0, self.running + delta)
            self.changed_at = time.time()
            self.cond.notify_all()

    def freed(self):
        """A running sandbox was deleted or stopped."""
        self._changed(-1)

    def taken(self):
        """A stopped sandbox was started: it runs again, admitted without waiting."""
        self._changed(+1)

    # -- queue --------------------------------------------------------------------
    def submit(self, spec, timeout=None):
        """Queue a create (idempotent per request_id). -> Entry."""
        rid = spec.get("request_id")
        with self.cond:
            if rid and rid in self.by_rid and self.by_rid[rid] in self.entries:
                e = self.entries[self.by_rid[rid]]
                if e.state not in ("expired", "cancelled", "failed"):
                    return e
            e = Entry(dict(spec), self.default_timeout if timeout is None else timeout)
            e.spec["labels"] = dict(e.spec.get("labels") or {}, **{QID_LABEL: e.qid})
            self.entries[e.qid] = e
            if rid:
                self.by_rid[rid] = e.qid
            while len(self.entries) > 100000:
                old_qid, old = self.entries.popitem(last=False)
                if old.state in ("queued", "creating"):  # never forget a live one
                    self.entries[old_qid] = old
                    break
            self.queue.append(e)
            self.cond.notify_all()
        self.gw.log("queue_add", qid=e.qid, queued=len(self.queue))
        return e

    def get(self, qid):
        with self.cond:
            return self.entries.get(qid)

    def remember(self, qid, sandbox):
        """A sandbox found by its queue-id label (after a gateway restart): record it as done."""
        with self.cond:
            e = self.entries.get(qid)
            if e is None:
                e = Entry({}, 0)
                e.qid, e.state, e.sandbox, e.t_end = qid, "done", sandbox, time.time()
                e.ev.set()
                self.entries[qid] = e
            return e

    def cancel(self, e):
        """Delete of a queued create: out of the queue now; a create already in flight is deleted when it lands."""
        with self.cond:
            if e.state == "queued":
                try:
                    self.queue.remove(e)
                except ValueError:
                    pass
                e.state, e.t_end = "cancelled", time.time()
                e.ev.set()
            elif e.state == "creating":
                e.cancel = True
            self.cond.notify_all()

    def forget(self, e):
        with self.cond:
            self.entries.pop(e.qid, None)

    def stats(self):
        with self.cond:
            oldest = self.queue[0].t_enq if self.queue else None
            return {"cores_per_sandbox": self.cps, "cores": self.cores(), "capacity": self.capacity(),
                    "running": self.running, "queued": len(self.queue),
                    "creating": sum(1 for e in self.entries.values() if e.state == "creating"),
                    "oldest_wait_secs": round(time.time() - oldest, 1) if oldest else 0}

    def _dispatch(self):
        while True:
            with self.cond:
                self.cond.wait(0.5)
                now = time.time()
                for e in [e for e in self.queue if e.deadline and now > e.deadline]:
                    self.queue.remove(e)
                    e.state, e.t_end = "expired", now
                    e.error = (503, "queued %.0f s without a free slot (capacity %s, running %d, queued %d)" % (
                        now - e.t_enq, self.capacity(), self.running, len(self.queue)))
                    e.ev.set()
                    self.gw.log("queue_expired", qid=e.qid, waited=e.wait_secs())
                if now < self.pause_until:
                    continue
                cap = self.capacity()
                while self.queue and self.running < cap:
                    e = self.queue.popleft()
                    e.state = "creating"
                    self.running += 1
                    self.changed_at = now
                    self.order += 1
                    self.gw.log("queue_admit", qid=e.qid, order=self.order, waited=e.wait_secs(),
                                running=self.running, capacity=cap)
                    threading.Thread(target=self._create, args=(e,), daemon=True).start()

    def _create(self, e):
        st, ct, data = self.gw.create(json.dumps(e.spec).encode())
        delete_after = False
        with self.cond:
            if st == 200:
                e.sandbox, e.state, e.t_end = json.loads(data), "done", time.time()
                delete_after = e.cancel
            elif st in (502, 503) and not (e.deadline and time.time() > e.deadline) and not e.cancel:
                # no node took it (all full or warming): back to the head of the queue, slot released
                self.running = max(0, self.running - 1)
                self.changed_at = time.time()
                e.state = "queued"
                self.queue.appendleft(e)
                self.pause_until = time.time() + RETRY_PAUSE
            else:
                self.running = max(0, self.running - 1)
                self.changed_at = time.time()
                try:
                    msg = json.loads(data).get("error") or data.decode("utf-8", "replace")
                except ValueError:
                    msg = data.decode("utf-8", "replace")
                e.state, e.error, e.t_end = ("cancelled" if e.cancel else "failed"), (st, msg[:2000]), time.time()
            if e.state != "queued":
                e.ev.set()
            self.cond.notify_all()
        if delete_after:
            sid = e.sandbox["id"]
            st2, _, _ = self.gw.forward(sid.split("-")[0], "DELETE", "/v1/sandboxes/" + sid, None, 120)
            with self.cond:
                e.state = "cancelled"

"""CPU admission test, against a gateway whose capacity is small (e.g. 3: a 4-core node with --cores-per-sandbox 1.3)
and whose retry grace is short (--queue-retry-grace 6), so the v1 part sees a parked entry dropped within seconds.

usage: python admission_test.py v1                      # stdlib client: FIFO, blocking, queue_timeout_sec, health
       python admission_test.py sdk                     # the installed daytona SDK, 0.x or 2.x: queued -> started,
                                                        # queue/create timeout, delete while queued
env: SBX_URL, SBX_TOKEN_FILE (the gateway, for holding slots and reading health); for sdk mode also DAYTONA_API_URL
     (0.x) or DAYTONA_V2_API_URL (2.x) and DAYTONA_API_KEY.
"""
import asyncio, os, sys, threading, time, uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import ApiError, Client  # noqa: E402

c = Client()
fails = []
IMAGE = "debian:bookworm-slim"


def check(name, ok, detail=""):
    print("%-30s %s %s" % (name, "PASS" if ok else "FAIL", str(detail).replace("\n", "\\n")[:200]), flush=True)
    if not ok:
        fails.append(name)


def adm():
    return c.health()["admission"]


def wait_for(pred, secs=60):
    t = time.time()
    while time.time() - t < secs:
        if pred():
            return True
        time.sleep(0.3)
    return False


def fill(n):
    """Hold n slots with plain sandboxes. -> their ids."""
    return [c.create(image=IMAGE, cpu=1, memory=1, disk_gb=1, labels={"run": "adm-hold"})["id"] for _ in range(n)]


def v1_suite():
    a = adm()
    cap = a["capacity"]
    check("health_reports_capacity", cap is not None and cap >= 1 and a["running"] == 0, a)
    held = fill(cap)
    a = adm()
    check("health_running_at_capacity", a["running"] == cap and a["queued"] == 0, a)

    # 5 more creates, submitted in a known order; each blocks in the queue
    done, order = {}, []
    lock = threading.Lock()

    def one(i, rid):
        try:
            sb = c.call("POST", "/v1/sandboxes", {"image": IMAGE, "cpu": 1, "memory": 1, "disk_gb": 1,
                                                  "request_id": rid, "labels": {"run": "adm-q", "i": str(i)}},
                        timeout=900)
            with lock:
                done[i] = sb
                order.append(i)
        except ApiError as e:
            with lock:
                done[i] = e
    rids = [uuid.uuid4().hex for _ in range(5)]
    threads = []
    for i, rid in enumerate(rids):
        th = threading.Thread(target=one, args=(i, rid), daemon=True)
        th.start()
        threads.append(th)
        time.sleep(0.3)
    # the same request_id again while queued: no second queue entry, same sandbox
    dup = threading.Thread(target=one, args=(99, rids[0]), daemon=True)
    dup.start()
    time.sleep(1.5)
    a = adm()
    check("queued_while_full", a["queued"] == 5 and a["running"] == cap and not done, a)
    check("health_oldest_wait", a["oldest_wait_secs"] > 0, a["oldest_wait_secs"])

    t = time.time()
    try:
        c.call("POST", "/v1/sandboxes", {"image": IMAGE, "cpu": 1, "memory": 1, "disk_gb": 1, "queue_timeout_sec": 3},
               timeout=60)
        check("v1_queue_timeout_503", False)
    except ApiError as e:
        check("v1_queue_timeout_503", e.status == 503 and "queue" in str(e) and 2.5 < time.time() - t < 10,
              "%.1fs %s" % (time.time() - t, str(e)[:120]))

    # free one slot at a time: exactly the oldest waiting create is admitted each time
    to_free = list(held)
    for k in range(5):
        c.delete(to_free.pop(0))
        wait_for(lambda: len([i for i in order if i != 99]) >= k + 1, 120)
        last = [i for i in order if i != 99][-1]
        if isinstance(done[last], dict):
            to_free.append(done[last]["id"])
    for th in threads + [dup]:
        th.join(30)
    check("fifo_order", [i for i in order if i != 99] == [0, 1, 2, 3, 4], order)
    check("idempotent_request_id", 99 in done and isinstance(done[99], dict) and done[99]["id"] == done[0]["id"],
          (done.get(99) or {}).get("id") if isinstance(done.get(99), dict) else done.get(99))
    c.call("DELETE", "/v1/sandboxes?label=run=adm-q")
    c.call("DELETE", "/v1/sandboxes?label=run=adm-hold")
    check("health_drains", wait_for(lambda: adm()["running"] == 0 and adm()["queued"] == 0, 30), adm())
    v1_retry_keeps_place(cap)


def v1_retry_keeps_place(cap):
    """A /v1 create whose queue timeout fires and is retried with the same request_id keeps its place: A (timed out,
    retried) is admitted before B, which queued after A but never timed out. One nobody retries is dropped after the
    grace window."""
    held = fill(cap)
    order, got = [], {}
    lock = threading.Lock()
    body = {"image": IMAGE, "cpu": 1, "memory": 1, "disk_gb": 1, "labels": {"run": "adm-r"}}

    def run_a():
        rid = uuid.uuid4().hex
        try:
            c.call("POST", "/v1/sandboxes", dict(body, request_id=rid, queue_timeout_sec=3), timeout=60)
            got["a_first"] = "created"
        except ApiError as e:
            got["a_first"] = "%s %s" % (e.status, "queue_timeout" in str(e))
        sb = c.call("POST", "/v1/sandboxes", dict(body, request_id=rid, queue_timeout_sec=300), timeout=600)
        with lock:
            order.append("A")
            got["A"] = sb["id"]

    def run_b():
        sb = c.call("POST", "/v1/sandboxes", dict(body, request_id=uuid.uuid4().hex), timeout=600)
        with lock:
            order.append("B")
            got["B"] = sb["id"]
    ta = threading.Thread(target=run_a, daemon=True)
    ta.start()
    time.sleep(0.5)
    tb = threading.Thread(target=run_b, daemon=True)
    tb.start()
    wait_for(lambda: "a_first" in got, 30)
    time.sleep(1.0)
    a = adm()
    check("v1_timeout_then_retry_503", got.get("a_first") == "503 True", got.get("a_first"))
    check("v1_retry_resumed_in_place", a["queued"] == 2 and a["parked"] == 0, a)
    # C times out and is never retried: parked, then dropped after the grace window
    try:
        c.call("POST", "/v1/sandboxes", dict(body, request_id=uuid.uuid4().hex, queue_timeout_sec=2), timeout=60)
    except ApiError:
        pass
    check("v1_unretried_parked", adm()["parked"] == 1, adm())
    check("v1_unretried_dropped_after_grace", wait_for(lambda: adm()["parked"] == 0, 30) and adm()["queued"] == 2,
          adm())
    to_free = list(held)
    c.delete(to_free.pop(0))
    wait_for(lambda: len(order) >= 1, 120)
    c.delete(to_free.pop(0))
    wait_for(lambda: len(order) >= 2, 120)
    check("v1_retried_entry_admitted_first", order == ["A", "B"], order)
    for th in (ta, tb):
        th.join(30)
    c.call("DELETE", "/v1/sandboxes?label=run=adm-r")
    c.call("DELETE", "/v1/sandboxes?label=run=adm-hold")
    check("health_drains_after_retry", wait_for(lambda: adm()["running"] == 0 and adm()["queued"] == 0, 30), adm())


async def sdk_suite():
    import importlib.metadata
    ver = importlib.metadata.version("daytona")
    print("daytona SDK %s" % ver, flush=True)
    tag = uuid.uuid4().hex[:8]
    labels = {"suite": "adm", "tag": tag}
    cap = adm()["capacity"]
    held = fill(cap)
    if ver.startswith("0."):
        from daytona import AsyncDaytona, CreateSandboxFromImageParams, DaytonaConfig, Image, ListSandboxesQuery
        from daytona.common.errors import DaytonaError
        d = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"], api_url=os.environ["DAYTONA_API_URL"]))

        async def states():
            return [s.state.value async for s in d.list(ListSandboxesQuery(labels=labels))]
        task = asyncio.ensure_future(d.create(CreateSandboxFromImageParams(image=Image.base(IMAGE), labels=labels),
                                              timeout=300))
        await asyncio.sleep(3)
        st = await states()
        check("v0_queued_shows_creating", st == ["creating"] and not task.done(), st)
        c.delete(held.pop(0))
        sb = await task
        check("v0_admitted_started", sb.state.value == "started" and sb.id.startswith("q"), "%s %s" % (sb.id, sb.state))
        r = await sb.process.exec("echo ok", timeout=30)
        check("v0_queued_sandbox_works", r.result.strip() == "ok", repr(r.result))
        # pool full again (sb took the freed slot): a create with a 3 s queue timeout is destroyed
        t = time.time()
        try:
            await d.create(CreateSandboxFromImageParams(image=Image.base(IMAGE), labels=labels, queue_timeout=3),
                           timeout=60)
            check("v0_queue_timeout", False)
        except DaytonaError as e:
            check("v0_queue_timeout", time.time() - t < 30, "%.1fs %s: %s" % (time.time() - t, type(e).__name__,
                                                                               str(e)[:120]))
        # Harbor's cleanup: a create that times out client-side is found by its labels and deleted while queued
        lab2 = dict(labels, part="orphan")
        try:
            await d.create(CreateSandboxFromImageParams(image=Image.base(IMAGE), labels=lab2), timeout=4)
            check("v0_client_timeout", False)
        except DaytonaError:
            pass
        found = [s async for s in d.list(ListSandboxesQuery(labels=lab2))]
        q0 = adm()["queued"]
        for s in found:
            await s.delete()
        check("v0_delete_while_queued", len(found) == 1 and adm()["queued"] == q0 - 1,
              "found=%d queued %d -> %d" % (len(found), q0, adm()["queued"]))
        await sb.delete()
        await d.close()
    else:
        from daytona import AsyncDaytona, DaytonaConfig, DaytonaNotFoundError
        root = AsyncDaytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"]))
        d = root.v2
        sb = await d.create(IMAGE, labels=labels, wait_seconds=0)
        check("v2_create_returns_queued", sb.state == "queued" and sb.id.startswith("q"), "%s %s" % (sb.id, sb.state))
        c.delete(held.pop(0))
        await sb.wait(until="started", timeout=120)
        check("v2_admitted_started", sb.state == "started", sb.state)
        r = await sb.exec("echo ok", execution_timeout=30)
        check("v2_queued_sandbox_works", r.stdout.strip() == "ok", repr(r.stdout))
        t = time.time()
        sb2 = await d.create(IMAGE, labels=labels, create_timeout_seconds=3, wait_seconds=20)
        check("v2_create_timeout", sb2.state == "destroyed" and time.time() - t < 25,
              "%.1fs state=%s error=%s" % (time.time() - t, sb2.state, sb2.error))
        sb3 = await d.create(IMAGE, labels=labels, wait_seconds=0)
        q0 = adm()["queued"]
        await sb3.delete()
        try:
            await d.get(sb3.id)
            gone = False
        except DaytonaNotFoundError:
            gone = True
        check("v2_delete_while_queued", sb3.state in ("queued", "destroyed") and gone and adm()["queued"] == q0 - 1,
              "queued %d -> %d" % (q0, adm()["queued"]))
        await sb.delete()
        await root.close()
    c.call("DELETE", "/v1/sandboxes?label=run=adm-hold")
    check("health_drains", wait_for(lambda: adm()["running"] == 0 and adm()["queued"] == 0, 30), adm())


if __name__ == "__main__":
    if sys.argv[1:] == ["v1"]:
        v1_suite()
    else:
        asyncio.run(sdk_suite())
    print("FAILED: %s" % ", ".join(fails) if fails else "ALL PASSED")
    sys.exit(1 if fails else 0)

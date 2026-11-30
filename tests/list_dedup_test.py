"""The Daytona layers' sandbox lists name each sandbox once while its create is still "creating" in admission but
already exists on its node (the window between the node's answer and the gateway reading it). Listed twice, a
trial user in a burst was refused as over the per-user cap. No gateway or node needed: a stub stands in for both.

usage: python3 tests/list_dedup_test.py
"""
import json, os, sys, threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gateway"))
import admission, daytona_compat as dc, daytona_v2 as d2  # noqa: E402


class StubGW:
    def __init__(self):
        self.adm = admission.Admission.__new__(admission.Admission)
        self.adm.cps, self.adm.cond, self.adm.entries = 0.8, threading.Condition(), {}
        self.nodes_out = []

    def fanout(self, method, path):
        return self.nodes_out, None


gw = StubGW()
done = admission.Entry({"labels": {"t": "1"}}, 300)
done.state = "creating"                       # the node has it; the gateway has not read the answer yet
waiting = admission.Entry({"labels": {"t": "1"}}, 300)   # still queued: not on any node
gw.adm.entries = {done.qid: done, waiting.qid: waiting}
gw.nodes_out = [{"sandboxes": [{"id": "j1-abc", "labels": {"t": "1", dc.QID_LABEL: done.qid}, "created": 0,
                                "last_active": 0}]}]
fails = []
for name, fn in (("0.x", lambda: dc._list(gw, {"labels": json.dumps({"t": "1"})}, "http://x")),
                 ("2.x", lambda: d2._search(gw, {"labels": json.dumps({"t": "1"})}, "http://x", False))):
    body = json.loads(fn()[2])
    ids = [i["id"] for i in body["items"]]
    ok = sorted(ids) == sorted([done.qid, waiting.qid])
    print("%-4s list names each create once: %s %s" % (name, "PASS" if ok else "FAIL", "" if ok else ids))
    if not ok:
        fails.append(name)
print("list_dedup_test: %s" % ("passed" if not fails else "FAILED"))
sys.exit(1 if fails else 0)

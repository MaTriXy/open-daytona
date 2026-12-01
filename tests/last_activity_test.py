"""The 0.x layer answers `sandbox.refresh_activity()` (POST /api/sandbox/<id>/last-activity), which Harbor's Daytona
environment calls every minute to keep a sandbox past its auto-stop interval: 201 with no body, as Daytona does, after
a lookup on the sandbox's node (the lookup is what resets sbxd's idle timer). An unknown sandbox gives 404. No gateway
or node needed: a stub stands in for both.

usage: python3 tests/last_activity_test.py
"""
import json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gateway"))
import daytona_compat as dc  # noqa: E402


class StubGW:
    def __init__(self, known):
        self.known, self.calls = known, []

    def forward(self, node, method, path, data, timeout, ctype):
        self.calls.append((method, path))
        sid = path.split("/")[3]
        if sid not in self.known:
            return 404, "application/json", b'{"error": "not found"}'
        return 200, "application/json", json.dumps({"id": sid, "labels": {}, "created": 0, "last_active": 0}).encode()


fails = []


def check(name, ok, detail=""):
    print("%-28s %s %s" % (name, "PASS" if ok else "FAIL", detail), flush=True)
    if not ok:
        fails.append(name)


gw = StubGW({"j1-abc"})
st, ct, body, _ = dc.main_api(gw, "POST", ["sandbox", "j1-abc", "last-activity"], {}, b"", "http://gw/toolbox")
check("refresh_answers_201", st == 201 and body == b"", "status=%s body=%r" % (st, body))
check("refresh_touches_node", ("GET", "/v1/sandboxes/j1-abc") in gw.calls, gw.calls)
try:
    st, _, body, _ = dc.main_api(gw, "POST", ["sandbox", "j9-gone", "last-activity"], {}, b"", "http://gw/toolbox")
except dc.CompatError as e:
    st = e.status  # the gateway turns it into the HTTP status
check("refresh_unknown_404", st == 404, "status=%s" % st)
print("%d checks, %d failed" % (3, len(fails)))
sys.exit(1 if fails else 0)

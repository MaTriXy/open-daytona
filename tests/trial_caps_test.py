"""The trial front's sandbox count for its caps (trial.count_sandboxes): a create the pool already lists (queued or
made) while its request is still in flight here counts once. Counting list entries plus in-flight creates refused
a user's second and third concurrent creates as over the per-user cap of 3. No pool needed.

usage: python3 tests/trial_caps_test.py
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gateway"))
from trial import CREATE, OWNER, count_sandboxes  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print("%-62s %s %s" % (name, "PASS" if ok else "FAIL", "" if ok else "got %s, want %s" % (got, want)))
    if not ok:
        fails.append(name)


def sb(owner, token=None, sid=None):
    labels = {OWNER: str(owner)}
    if token:
        labels[CREATE] = token
    return {"id": sid or "q" + (token or "x"), "labels": labels}


check("one listed, none in flight", count_sandboxes([sb(1, "a")], {}, 1), (1, 1))
check("listed and still in flight (queued, answer not back): once",
      count_sandboxes([sb(1, "a")], {1: {"a"}}, 1), (1, 1))
check("user 1: 1 made + 2 in flight, one already listed: 3, not 4",
      count_sandboxes([sb(1, "a"), sb(1, "b")], {1: {"b", "c"}}, 1), (3, 3))
check("another user's creates count in the total only",
      count_sandboxes([sb(1, "a"), sb(2, "x")], {2: {"y"}}, 1), (1, 3))
check("a sandbox without a token (made before tokens) counts by id",
      count_sandboxes([sb(1, sid="j1-old"), sb(1, "a")], {}, 1), (2, 2))
print("trial_caps_test: %s" % ("passed" if not fails else "FAILED"))
sys.exit(1 if fails else 0)

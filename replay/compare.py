"""Compare replay runs (replay.py output dirs) of one trace set, e.g. the same traces on two backends.

usage: python3 compare.py <run dir> [<run dir> ...] [--names a,b] [--diff N]
Prints, per run: episodes and errors by stage, create time and exec round-trip percentiles, peak live sandboxes,
exec fidelity against the recordings (exit code mismatches, exact and >=0.95-similar normalized output; split by
whether the trace was recorded on the same backend, when --names gives the backend names used as trace origins), and
grade agreement with the recording. With two runs: per-episode grade agreement between them, and with --diff N the
first N disagreeing episodes with the first command whose exit code or normalized output differs.
"""
import argparse
import difflib
import json
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracefmt as tr  # noqa: E402


def load(d):
    out = {}
    with open(os.path.join(d, "results.jsonl")) as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                out[r["idx"]] = r
    return out


def q(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None


def peak_overlap(iv):
    ev = sorted([(a, 1) for a, b in iv] + [(b, -1) for a, b in iv])
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


def summary(name, R):
    rs = list(R.values())
    ok = [r for r in rs if "error" not in r]
    create = [r["create_secs"] for r in rs if "create_secs" in r]
    rt = [x for r in rs for x in r.get("exec_rt", [])]
    errs = Counter("%s/%s" % (r.get("error_stage"), r["error"].split(":")[0]) for r in rs if "error" in r)
    live = peak_overlap([(r["t_ready"], r["t_end"]) for r in rs if "t_ready" in r])
    print("== %s: %d episodes, %d without error" % (name, len(rs), len(ok)))
    print("  create s: p50 %s p90 %s max %s" % (q(create, .5), q(create, .9), max(create) if create else None))
    print("  exec round trip s (%d execs): p50 %s p90 %s p99 %s" % (len(rt), q(rt, .5), q(rt, .9), q(rt, .99)))
    print("  errors:", dict(errs) or "none", "| live sandboxes peak", live)
    fid = defaultdict(Counter)
    agree = defaultdict(Counter)
    for r in ok:
        groups = ["all", "same-origin" if r.get("origin") == name else "cross-origin"]
        for g in groups:
            for c in r.get("cmp", []):
                fid[g]["n"] += 1
                fid[g]["rc_bad"] += c["rc"] != c["rc_rec"]
                fid[g]["exact"] += c["exact"]
                fid[g]["close"] += c["ratio"] >= 0.95
            if r.get("grade_rc") is not None and r.get("rec_grade_rc") is not None:
                agree[g]["agree" if (r["grade_rc"] == 0) == (r["rec_grade_rc"] == 0) else "differ"] += 1
    for g, f in sorted(fid.items()):
        n = max(1, f["n"])
        print("  fidelity %s: %d execs, rc mismatched %.2f%%, output exact %.1f%%, >=0.95 similar %.1f%%"
              % (g, f["n"], 100 * f["rc_bad"] / n, 100 * f["exact"] / n, 100 * f["close"] / n))
    for g, c in sorted(agree.items()):
        n = sum(c.values())
        print("  grade vs recorded %s: %d graded, agree %.1f%%" % (g, n, 100 * c["agree"] / max(1, n)))


def first_divergence(a, b):
    for i, (x, y) in enumerate(zip(a.get("cmp", []), b.get("cmp", []))):
        nx, ny = tr.norm(x.get("output", "")), tr.norm(y.get("output", ""))
        if x["rc"] != y["rc"] or nx != ny:
            diff = list(difflib.unified_diff(nx.splitlines(), ny.splitlines(), lineterm="", n=0))[2:14]
            return {"exec": i, "kind": x["kind"], "rc": [x["rc"], y["rc"]], "diff": diff}
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--names", default="", help="comma-separated run names (the backend names traces use as origin)")
    ap.add_argument("--diff", type=int, default=0)
    a = ap.parse_args()
    names = a.names.split(",") if a.names else [os.path.basename(os.path.normpath(d)) for d in a.runs]
    runs = [load(d) for d in a.runs]
    for n, R in zip(names, runs):
        summary(n, R)
    if len(runs) != 2:
        return
    A, B = runs
    both = [k for k in A if k in B and A[k].get("grade_rc") is not None and B[k].get("grade_rc") is not None]
    c = Counter(((A[k]["grade_rc"] == 0), (B[k]["grade_rc"] == 0)) for k in both)
    print("== %s vs %s: %d graded on both, same %d, %s pass/%s fail %d, %s fail/%s pass %d" % (
        names[0], names[1], len(both), c[(True, True)] + c[(False, False)], names[0], names[1], c[(True, False)],
        names[0], names[1], c[(False, True)]))
    shown = 0
    for k in sorted(both):
        if shown >= a.diff:
            break
        if (A[k]["grade_rc"] == 0) != (B[k]["grade_rc"] == 0):
            shown += 1
            print("  idx %d %s: grade rc %s / %s; first divergence %s" % (
                k, A[k].get("task"), A[k]["grade_rc"], B[k]["grade_rc"], json.dumps(first_divergence(A[k], B[k]))))


if __name__ == "__main__":
    main()

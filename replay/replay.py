"""Replay recorded episodes (tracefmt.py format) against a sandbox backend, with no model: the same commands, at the same
moments, at the same concurrency, so two backends can be compared on identical work.

Per trace: create a sandbox from the header's spec, then issue every recorded call at its recorded time after the
sandbox is ready (a call never starts before the previous one returned), run the header's grade command, and compare
each exec's exit code and normalized output with the recording.

usage: python3 replay.py <trace dir or manifest.txt> <out dir> [--concurrency N] [--backend module:Factory]
                         [--no-timing] [--label run=name] [--limit N]
  backend: a factory taking (spec: dict, labels=dict) and returning an async context manager whose value has
           `async exec(cmd, *, user, env, timeout) -> (rc, output)` and `async write_file(path, data, *, user)`.
           Default rl_adapter:PoolSandbox (examples/rl_adapter.py, this pool through SBX_URL).
Writes <out dir>/results.jsonl, one line per episode, appended as each ends; episodes already there are skipped, so an
interrupted replay resumes.
"""
import argparse
import asyncio
import base64
import difflib
import glob
import importlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "examples")]
import tracefmt as tr  # noqa: E402


def traces(src):
    if os.path.isdir(src):
        return sorted(glob.glob(os.path.join(src, "**", "*.jsonl"), recursive=True))
    with open(src) as f:
        return [line.strip() for line in f if line.strip() and not line.startswith("#")]


async def episode(idx, path, factory, labels, timing):
    header, events = tr.load(path)
    out = {"idx": idx, "path": path, "task": header.get("task"), "origin": header.get("origin"),
           "rec_grade_rc": header.get("grade_rc"), "n_events": len(events)}
    t0 = time.monotonic()
    out["t_start"] = time.time()
    stage = "create"
    try:
        async with factory(header["sandbox"], labels=dict(labels, replay=str(idx))) as sb:
            out["create_secs"] = round(time.monotonic() - t0, 3)
            out["t_ready"] = time.time()
            ready = time.monotonic()
            stage = "replay"
            exec_rt, cmp = [], []
            for e in events:
                if timing:
                    await asyncio.sleep(max(0.0, e["t"] - (time.monotonic() - ready)))
                if e["op"] == "write":
                    await sb.write_file(e["path"], base64.b64decode(e["content_b64"]), user=e.get("user", "root"))
                    continue
                t = time.monotonic()
                rc, got = await sb.exec(e["cmd"], user=e.get("user", "root"), env=e.get("env"),
                                        timeout=int(e.get("timeout") or 120))
                exec_rt.append(round(time.monotonic() - t, 3))
                want, gotn = tr.norm(e.get("output", "")), tr.norm(got)
                cmp.append({"kind": tr.kind(e["cmd"]), "rc_rec": e.get("rc"), "rc": rc, "exact": want == gotn,
                            "ratio": 1.0 if want == gotn else round(
                                difflib.SequenceMatcher(None, want, gotn, autojunk=False).ratio(), 4),
                            "output": got[-4000:]})
            out["exec_rt"], out["cmp"] = exec_rt, cmp
            g = header.get("grade")
            if g:
                stage = "grade"
                rc, gout = await sb.exec(g["cmd"], user=g.get("user", "root"), timeout=int(g.get("timeout") or 600))
                out["grade_rc"], out["grade_tail"] = rc, gout[-2000:]
    except BaseException as e:  # noqa: BLE001 -- every episode ends in a line
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:500])
        out["error_stage"] = stage
        if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            raise
    out["secs"] = round(time.monotonic() - t0, 2)
    out["t_end"] = time.time()
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--concurrency", type=int, default=0, help="episodes in flight at once (0: all of them)")
    ap.add_argument("--backend", default="rl_adapter:PoolSandbox")
    ap.add_argument("--no-timing", action="store_true", help="issue calls back to back instead of at recorded times")
    ap.add_argument("--label", action="append", default=[], help="k=v label on every sandbox")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    mod, _, name = a.backend.partition(":")
    factory = getattr(importlib.import_module(mod), name)
    labels = dict(kv.split("=", 1) for kv in a.label) or {"run": "replay"}
    paths = traces(a.src)[:a.limit or None]
    os.makedirs(a.out, exist_ok=True)
    res = os.path.join(a.out, "results.jsonl")
    done = set()
    if os.path.exists(res):
        with open(res) as f:
            done = {json.loads(line)["idx"] for line in f if line.strip()}
    sem = asyncio.Semaphore(a.concurrency or max(1, len(paths)))
    lock = asyncio.Lock()

    async def one(i, p):
        async with sem:
            r = await episode(i, p, factory, labels, not a.no_timing)
        async with lock:
            with open(res, "a") as f:
                f.write(json.dumps(r) + "\n")
        print("episode %d %s create=%s secs=%s %s" % (i, r.get("task"), r.get("create_secs"), r["secs"],
                                                      r.get("error", "")[:100]), flush=True)

    await asyncio.gather(*(one(i, p) for i, p in enumerate(paths) if i not in done))


if __name__ == "__main__":
    asyncio.run(main())

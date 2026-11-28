"""Record what an agent rollout does to its sandbox, in the trace format of tracefmt.py, so the same work can be replayed
later against another backend (replay.py) without a model.

Wrap the harness's sandbox object; it must offer `async exec(cmd, *, user, env, timeout) -> (rc, output)` and
`async write_file(path, content, *, user)` (examples/rl_adapter.py has this shape). Everything else is passed through.

    rec = RecordingSandbox(sandbox, "traces/ep-0001.jsonl", task="fix-the-bug", origin="open-daytona",
                           sandbox_spec={"image": "python:3.12-slim", "cpu": 2, "memory": 4, "disk_gb": 10},
                           grade={"cmd": "cd /app && pytest -q", "timeout": 600})
    ... run the agent against rec instead of sandbox ...
    await rec.close(grade_rc=0)     # writes the header (with the grade result, if you have it)

The header is written at close(), so a trace file exists only for an episode that ended.
"""
import base64
import json
import os
import time


class RecordingSandbox:
    def __init__(self, inner, path, *, task, origin, sandbox_spec, grade=None, **extra):
        self.inner, self.path = inner, path
        self.header = dict(extra, task=task, origin=origin, sandbox=sandbox_spec)
        if grade:
            self.header["grade"] = grade
        self.events = []
        self.t0 = time.monotonic()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def exec(self, cmd, *, user="root", env=None, timeout=120, **kw):
        t = time.monotonic()
        rc, out = await self.inner.exec(cmd, user=user, env=env, timeout=timeout, **kw)
        self.events.append({"t": round(t - self.t0, 3), "op": "exec", "cmd": cmd, "user": user, "env": env,
                            "timeout": timeout, "rc": rc, "output": out, "secs": round(time.monotonic() - t, 3)})
        return rc, out

    async def write_file(self, path, content, *, user="root", **kw):
        t = time.monotonic()
        await self.inner.write_file(path, content, user=user, **kw)
        data = content.encode() if isinstance(content, str) else bytes(content)
        self.events.append({"t": round(t - self.t0, 3), "op": "write", "path": path, "user": user,
                            "content_b64": base64.b64encode(data).decode()})

    async def close(self, grade_rc=None):
        if grade_rc is not None:
            self.header["grade_rc"] = grade_rc
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            f.write(json.dumps(self.header) + "\n")
            for e in self.events:
                f.write(json.dumps(e) + "\n")
        os.replace(tmp, self.path)

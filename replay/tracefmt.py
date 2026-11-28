"""Trace format shared by record.py, replay.py and compare.py.

A trace is one episode as a JSONL file:
  line 1, the header:
    {"task": str, "origin": str (backend it was recorded on),
     "sandbox": {"image" | "dockerfile" (+ "build_context"), "cpu", "memory", "disk_gb", "network_block_all", ...},
     "grade": {"cmd": str, "user": "root", "timeout": 600}   optional: run on the end state, rc 0 = pass
     "grade_rc": int                                          optional: the recorded grade result
     ...anything else (kept, ignored)}
  then one line per sandbox call, in order, with t = seconds since the sandbox became ready:
    {"t": 3.2, "op": "exec", "cmd": str, "user": str, "env": {..} | null, "timeout": int,
     "rc": int, "output": str, "secs": float}
    {"t": 4.0, "op": "write", "path": str, "user": str, "content_b64": str}

norm() is what may differ between two runs of the same commands without the environment differing.
"""
import json
import re

HOST = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PROMPT_HOST = re.compile(r"(\w+)@[\w.-]+:")
LS_DATE = re.compile(r"\b[A-Z][a-z]{2} +\d{1,2} +(\d{2}:\d{2}|\d{4})\b")


def norm(text):
    """Hostnames (a UUID per sandbox), shell-prompt hosts and file dates in ls output normalized away."""
    text = HOST.sub("<host>", text or "")
    text = PROMPT_HOST.sub(r"\1@<host>:", text)
    text = LS_DATE.sub("<date>", text)
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def kind(cmd):
    """A coarse command kind (first word), for aligning exit codes when two runs issue different numbers of commands."""
    return (cmd.split() or [""])[0][:32]


def load(path):
    with open(path) as f:
        lines = [json.loads(line) for line in f if line.strip()]
    return lines[0], lines[1:]

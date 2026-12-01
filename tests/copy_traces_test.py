"""slurm/copy_traces.sh on a fake job directory: the pack lands in the destination, and a final pack is named
job-<job>-final-*.tar.gz with job-<job>.final beside it naming that file; when the destination cannot be written, the
pack goes to SBX_TRACE_FALLBACK (marker included) and the destination's error is printed; with no fallback set, nothing
is packed and the script exits 1. Needs GNU tar (Linux); no Slurm, sandbox or node.

usage: python3 tests/copy_traces_test.py          Exit 0 only if every check passes.
"""
import os, subprocess, sys, tarfile, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
W = tempfile.mkdtemp(prefix="copy-traces-test-")
SCRATCH = os.path.join(W, "scratch")
JOB = "4242"
for rel, text in (("job-%s/samples.jsonl" % JOB, "{}\n"), ("job-%s/daemon.port" % JOB, "41000\n"),
                  ("job-%s/sbx/j1-abc/meta.json" % JOB, "{}\n"), ("images/k1/meta.json", "{}\n")):
    os.makedirs(os.path.dirname(os.path.join(SCRATCH, rel)), exist_ok=True)
    open(os.path.join(SCRATCH, rel), "w").write(text)
fails = []


def check(name, ok, detail=""):
    print("%-52s %s %s" % (name, "PASS" if ok else "FAIL", detail))
    if not ok:
        fails.append(name)


def run(dest, fallback, final=""):
    env = dict(os.environ, SBX_CONFIG=os.path.join(W, "none.env"), SBX_SCRATCH=SCRATCH, SBX_TRACE_DIR=dest,
               SBX_TRACE_FALLBACK=fallback)
    args = ["bash", os.path.join(ROOT, "slurm", "copy_traces.sh"), JOB] + (["", final] if final else [])
    return subprocess.run(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)


def packs(d):
    return sorted(f for f in os.listdir(d) if f.endswith(".tar.gz")) if os.path.isdir(d) else []


good = os.path.join(W, "traces")
r = run(good, "")
check("periodic pack lands in the destination", r.returncode == 0 and len(packs(good)) == 1, r.stdout.strip())
names = tarfile.open(os.path.join(good, packs(good)[0])).getnames() if packs(good) else []
check("pack holds the job's files and image metas",
      {"job-%s/samples.jsonl" % JOB, "job-%s/sbx/j1-abc/meta.json" % JOB, "images/k1/meta.json"} <= set(names),
      str(names))

r = run(good, "", final="final")
fin = [f for f in packs(good) if "-final-" in f]
marker = os.path.join(good, "job-%s.final" % JOB)
check("final pack named -final- with its marker", r.returncode == 0 and len(fin) == 1 and os.path.exists(marker)
      and open(marker).read().strip() == fin[0], r.stdout.strip())

blocked = os.path.join(W, "blocked")
open(blocked, "w").write("a file, so the destination directory cannot be made\n")
dest = os.path.join(blocked, "traces")
fb = os.path.join(W, "fallback")
r = run(dest, fb, final="final")
check("unwritable destination: final pack in the fallback", r.returncode == 0 and len(packs(fb)) == 1
      and os.path.exists(os.path.join(fb, "job-%s.final" % JOB)) and "fallback: %s failed" % dest in r.stdout,
      r.stdout.strip())

r = run(dest, "")
check("unwritable destination, no fallback: exit 1, nothing packed",
      r.returncode == 1 and "nothing packed" in r.stdout and dest in r.stdout, r.stdout.strip())

print("copy_traces: %s" % ("passed" if not fails else "FAILED %s" % fails))
sys.exit(1 if fails else 0)

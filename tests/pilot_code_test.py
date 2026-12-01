"""The pilot's pinned code copy holds every module the daemon starts: each sbxd/<name>.py that sbxd.py names must be in
what slurm/pilot.sh and slurm/reload_daemon.sh copy (cp or install) to the job's code directory (a missing egressproxy.py once left
every egress-mode sandbox of a pilot without network). No Slurm needed.

usage: python3 tests/pilot_code_test.py
"""
import glob, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = open(os.path.join(ROOT, "sbxd", "sbxd.py")).read()
needed = {n for n in re.findall(r'"(\w+\.py)"', src) if os.path.exists(os.path.join(ROOT, "sbxd", n))} | {"sbxd.py"}
fails = []
for script in ("slurm/pilot.sh", "slurm/reload_daemon.sh"):
    copied = set()
    for line in open(os.path.join(ROOT, script)):
        if not re.match(r"\s*(cp|install)\s", line):
            continue
        for tok in line.split("#")[0].split():
            tok = tok.strip('"')
            m = re.search(r"sbxd/(\S+)$", tok.replace('"', ""))
            if m:
                copied |= {os.path.basename(p) for p in glob.glob(os.path.join(ROOT, "sbxd", m.group(1)))}
    missing = sorted(needed - copied)
    print("%-24s %s %s" % (script, "PASS" if not missing else "FAIL", "copies %s" % sorted(copied) if not missing
                           else "does not copy %s" % missing))
    if missing:
        fails.append(script)
print("pilot_code: %s" % ("passed" if not fails else "FAILED"))
sys.exit(1 if fails else 0)

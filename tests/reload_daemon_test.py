"""slurm/reload_daemon.sh against a fake pilot, no Slurm: `srun` is a stand-in that runs the command here.
  - read-only source files (a pin) and read-only files in the job's code directory: the reload still replaces the
    code, leaves every file writable, drops a module the new code no longer has, and stops the daemon;
  - a source it cannot read: it exits non-zero before touching anything, and the daemon keeps running.

usage: python3 tests/reload_daemon_test.py          Exit 0 only if every check passes.
"""
import os, shutil, stat, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
fails = []


def check(name, ok, detail=""):
    print("%-40s %s %s" % (name, "PASS" if ok else "FAIL", str(detail)[:300]), flush=True)
    if not ok:
        fails.append(name)


def setup(w):
    home, scratch, binp = os.path.join(w, "home"), os.path.join(w, "scratch"), os.path.join(w, "bin")
    for d in (home + "/sbxd", home + "/logs", scratch + "/job-7/code", binp):
        os.makedirs(d)
    shutil.copytree(os.path.join(ROOT, "slurm"), home + "/slurm")
    for name, body in (("sbxd.py", "new sbxd\n"), ("memenforce.py", "new memenforce\n")):
        with open(os.path.join(home, "sbxd", name), "w") as f:
            f.write(body)
        os.chmod(os.path.join(home, "sbxd", name), 0o400)  # a read-only pin
    for name in ("sbxd.py", "memenforce.py", "gpu.py"):  # the job's old copy, read-only, with a module since dropped
        with open(os.path.join(scratch, "job-7/code", name), "w") as f:
            f.write("old\n")
        os.chmod(os.path.join(scratch, "job-7/code", name), 0o400)
    with open(os.path.join(binp, "srun"), "w") as f:  # srun --jobid=J --overlap -n1 bash -c ... -> bash -c ...
        f.write('#!/bin/bash\nwhile [ "$1" != bash ]; do shift; done\nexec "$@"\n')
    os.chmod(os.path.join(binp, "srun"), 0o755)
    # a stand-in daemon whose command line names the job's code/sbxd.py
    daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", scratch + "/job-7/code/sbxd.py"])
    env = dict(os.environ, PATH=binp + ":" + os.environ["PATH"], SBX_HOME=home, SBX_SCRATCH=scratch,
               SBX_CONFIG="/dev/null")
    return home, scratch, env, daemon


def run(home, env):
    return subprocess.run(["bash", os.path.join(home, "slurm", "reload_daemon.sh"), "7"], env=env,
                          capture_output=True, text=True, timeout=60)


w = tempfile.mkdtemp(prefix="reload-test-")
home, scratch, env, daemon = setup(w)
time.sleep(0.3)
r = run(home, env)
code = os.path.join(scratch, "job-7/code")
names = sorted(os.listdir(code))
check("reload_rc0", r.returncode == 0, (r.returncode, r.stdout + r.stderr))
check("code_replaced", names == ["memenforce.py", "sbxd.py"]
      and open(os.path.join(code, "sbxd.py")).read() == "new sbxd\n", names)
check("files_writable", all(os.stat(os.path.join(code, n)).st_mode & stat.S_IWUSR for n in names),
      [oct(os.stat(os.path.join(code, n)).st_mode) for n in names])
check("no_leftover_dirs", sorted(d for d in os.listdir(os.path.join(scratch, "job-7")) if d != "code") == [],
      os.listdir(os.path.join(scratch, "job-7")))
check("daemon_stopped", daemon.wait(timeout=10) is not None and "stopping sbxd pid(s): %d" % daemon.pid in r.stdout,
      r.stdout)
r2 = run(home, env)  # again, now onto the files the first reload wrote
check("second_reload_rc0", r2.returncode == 0, r2.stdout + r2.stderr)
shutil.rmtree(w, ignore_errors=True)

# a source it cannot read: nothing changes, the daemon keeps running
w = tempfile.mkdtemp(prefix="reload-test-")
home, scratch, env, daemon = setup(w)
os.chmod(os.path.join(home, "sbxd", "memenforce.py"), 0o000)
time.sleep(0.3)
can_read = os.access(os.path.join(home, "sbxd", "memenforce.py"), os.R_OK)  # root reads it anyway
r = run(home, env)
code = os.path.join(scratch, "job-7/code")
if can_read:
    print("unreadable-source checks skipped: running as root")
else:
    check("unreadable_source_fails", r.returncode != 0 and "nothing changed" in r.stderr, (r.returncode, r.stderr))
    check("unreadable_source_code_kept", sorted(os.listdir(code)) == ["gpu.py", "memenforce.py", "sbxd.py"]
          and open(os.path.join(code, "sbxd.py")).read() == "old\n", sorted(os.listdir(code)))
    check("unreadable_source_no_leftover", sorted(os.listdir(os.path.join(scratch, "job-7"))) == ["code"],
          os.listdir(os.path.join(scratch, "job-7")))
    check("unreadable_source_daemon_running", daemon.poll() is None)
daemon.kill()
daemon.wait()
for root, dirs, files in os.walk(w):
    for n in dirs + files:
        os.chmod(os.path.join(root, n), 0o700)
shutil.rmtree(w, ignore_errors=True)
print("reload_daemon_test: %s" % ("FAILED: " + ", ".join(fails) if fails else "passed"))
sys.exit(1 if fails else 0)

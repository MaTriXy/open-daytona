"""C-c behind an unread terminal line (patches/devpts-isig-pending-line.patch, gvisor/gvisor#18062): in a sandbox, a
shell runs `sleep 30` on a pseudo-terminal; a complete line is typed ahead (it sits unread), then C-c. Linux and the
patched runsc raise SIGINT and the sleep ends at once; upstream runsc raises nothing and it runs on. Passes when the
foreground process is killed by SIGINT within 5 s.

Needs a running daemon or gateway: SBX_URL (default http://127.0.0.1:8790) and SBX_TOKEN or SBX_TOKEN_FILE, as
client/sbxclient.py reads them; IMAGE (default python:3.12-slim) is any image with python3.
usage: python3 tests/ctrl_c_test.py          Exit 0 only if the check passes.
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import Client  # noqa: E402

PROBE = r'''
import os, pty, signal, time
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/sh", ["sh", "-c", "exec sleep 30"])
time.sleep(1)
os.write(fd, b"typed ahead\n")
time.sleep(0.3)
os.write(fd, b"\x03")
t = time.time()
while time.time() - t < 5:
    done, st = os.waitpid(pid, os.WNOHANG)
    if done:
        print("ended %.2f s signal %s" % (time.time() - t, os.WTERMSIG(st) if os.WIFSIGNALED(st) else None))
        break
    time.sleep(0.05)
else:
    os.kill(pid, signal.SIGKILL)
    print("still running after 5 s")
'''

c = Client()
sb = c.create(image=os.environ.get("IMAGE", "python:3.12-slim"), cpu=1, memory=1, disk_gb=1, labels={"run": "ctrl-c"})
try:
    rc, out = c.exec(sb["id"], "python3 - <<'EOF'\n%sEOF" % PROBE, timeout=60)
finally:
    c.delete(sb["id"])
ok = rc == 0 and out.strip().startswith("ended") and out.strip().endswith("signal 2")
print("ctrl_c_behind_unread_line %s %s" % ("PASS" if ok else "FAIL", out.strip()))
sys.exit(0 if ok else 1)

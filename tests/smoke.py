"""Smoke test through the HTTP API (a daemon or a gateway): create from a Dockerfile with RUN steps, exec as root and
as a non-root user, timeout, exit code and merged stderr, file write/read, memory limit (largest process killed with
rc 137, the sandbox survives), disk limit (ENOSPC), stop and start keeping files and ending processes, outbound network (skipped with --no-net), delete.
The cgroup CPU files (cpu.max for `cpu`, read-only) and the starting directory (WORKDIR, else the user's home) too.
usage: python3 smoke.py [--url URL] [--no-net]      (token: SBX_TOKEN / SBX_TOKEN_FILE)
Exit 0 only if every check passes.
"""
import argparse, base64, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import ApiError, Client  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--url", default=None)
ap.add_argument("--no-net", action="store_true")
a = ap.parse_args()
c = Client(url=a.url)
fails = []


def check(name, ok, detail=""):
    print("%-22s %s %s" % (name, "PASS" if ok else "FAIL", str(detail)[:300]), flush=True)
    if not ok:
        fails.append(name)


DOCKERFILE = "FROM debian:bookworm-slim\nRUN useradd -m agent && echo built > /etc/smoke-built\nWORKDIR /app\n"
t = time.time()
sb = c.create(dockerfile=DOCKERFILE, cpu=1, memory=1, disk_gb=1, labels={"run": "smoke"})
sid = sb["id"]
check("create", sid, "%.1fs build=%ss start=%ss" % (time.time() - t, sb.get("build_secs"), sb.get("start_secs")))
try:
    rc, out = c.exec(sid, "id -u; pwd; cat /etc/smoke-built; nproc", timeout=30)
    check("exec_root", rc == 0 and out.split()[:3] == ["0", "/app", "built"], out)
    rc, out = c.exec(sid, "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.weight; echo 1 > /sys/fs/cgroup/cpu.max "
                          "2>/dev/null && echo writable", timeout=30)
    check("cgroup_cpu_max", rc != 0 and out.split("\n")[:2] == ["100000 100000", "100"] and "writable" not in out,
          out.strip())
    rc, out = c.exec(sid, 'id -un; echo "FOO=$FOO"', user="agent", env={"FOO": "a b"}, timeout=30)
    check("exec_nonroot_env", rc == 0 and out.startswith("agent") and "FOO=a b" in out, out)
    t = time.time()
    rc, out = c.exec(sid, "sleep 30; echo never", timeout=2)
    check("timeout_124", rc == 124 and "never" not in out and time.time() - t < 20, "rc=%s" % rc)
    rc, out = c.exec(sid, "echo out; echo err >&2; exit 7", timeout=30)
    check("rc_and_stderr", rc == 7 and "out" in out and "err" in out, "rc=%s %r" % (rc, out))
    data = os.urandom(1 << 16)
    c.put(sid, "/tmp/sub/blob.bin", data, user="agent")
    back = c.get(sid, "/tmp/sub/blob.bin")
    rc, out = c.exec(sid, "stat -c %U /tmp/sub/blob.bin", timeout=30)
    check("file_roundtrip", back == data and out.strip() == "agent", out)
    try:
        c.get(sid, "/no/such/file")
        check("missing_file_404", False)
    except ApiError as e:
        check("missing_file_404", e.status == 404, e.status)
    # dd touches its whole 1.5 GiB block buffer: past memory=1 GiB the largest process is killed, the sandbox lives on
    rc, out = c.exec(sid, "dd if=/dev/zero of=/dev/null bs=1500M count=1; echo dd_rc=$?", timeout=60)
    rc2, out2 = c.exec(sid, "echo alive", timeout=30)
    check("memory_limit_137", "dd_rc=137" in out and rc2 == 0 and "alive" in out2, out.strip()[-200:])
    # disk_gb free at start, as on a hosted sandbox; past it ENOSPC; a full disk still takes a file write (the reserve)
    rc, out = c.exec(sid, "df -B1 --output=avail / | tail -1", timeout=30)
    check("disk_avail_disk_gb", rc == 0 and int(out.split()[-1]) >= (1 << 30) - (8 << 20), out.strip())
    rc, out = c.exec(sid, "dd if=/dev/zero of=/app/fill bs=1M count=2048 2>&1", timeout=120)
    check("disk_limit_enospc", "No space left" in out, out.strip()[-200:])
    c.put(sid, "/tests/test.sh", b"echo graded\n" * 200)
    rc, out = c.exec(sid, "wc -l < /tests/test.sh; rm -f /app/fill /tests/test.sh", timeout=30)
    check("disk_full_put_file", rc == 0 and out.strip() == "200", out.strip())
    rc, _ = c.exec(sid, "echo kept > /root/keep.txt; sleep 300 >/dev/null 2>&1 &", timeout=30)
    c.stop(sid)
    try:
        c.exec(sid, "true", timeout=10, slow_grace=0)
        stopped_refuses = False
    except ApiError as e:
        stopped_refuses = e.status == 409
    c.start(sid)
    rc, out = c.exec(sid, "cat /root/keep.txt; for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline; echo; done "
                          "| grep -c '^sleep 300' || true", timeout=30)
    # files are kept; processes commands started are not (as a hosted sandbox's stop ends them)
    check("stop_start_keeps_files", stopped_refuses and rc == 0 and out.split() == ["kept", "0"], "rc=%s %r" % (rc, out))
    if not a.no_net:
        rc, out = c.exec(sid, "timeout 15 bash -c 'exec 3<>/dev/tcp/deb.debian.org/80 && printf \"HEAD / HTTP/1.0\\r\\n"
                              "Host: deb.debian.org\\r\\n\\r\\n\" >&3 && head -1 <&3'", timeout=60)
        check("outbound_net", rc == 0 and "HTTP/" in out, out.strip()[:200])
finally:
    c.delete(sid)

# COPY from a build context: files 0664 and directories 0775, as hosted sandbox images hold them
ctx = {"conf/app.conf": base64.b64encode(b"x\n").decode(), "conf/sub/inner.txt": base64.b64encode(b"y\n").decode()}
sb2 = c.create(dockerfile="FROM debian:bookworm-slim\nCOPY conf/ /etc/ctxtest/\n", build_context=ctx, cpu=2, memory=1,
               disk_gb=1, labels={"run": "smoke"})
try:
    # no WORKDIR in the image: commands start in the user's home (/root), and cpu.max follows cpu
    rc, out = c.exec(sb2["id"], "pwd; cat /sys/fs/cgroup/cpu.max", timeout=30)
    check("home_start_cpu2", rc == 0 and out.split("\n")[:2] == ["/root", "200000 100000"], out.strip())
    rc, out = c.exec(sb2["id"], "stat -c '%a %n' /etc/ctxtest/app.conf /etc/ctxtest/sub /etc/ctxtest/sub/inner.txt",
                     timeout=30)
    modes = [ln.split()[0] for ln in out.split("\n") if ln.strip()]
    check("context_modes_664_775", rc == 0 and modes == ["664", "775", "664"], out.strip())
    # built on the cached debian image (the first sandbox's base): its files are copies, each with one link, as in
    # Docker; hard links into the cache showed 2, and verifiers that refuse hard-linked files rejected such images
    rc, out = c.exec(sb2["id"], "stat -c %h /etc/debian_version /bin/dash", timeout=30)
    check("base_files_one_link", rc == 0 and out.split() == ["1", "1"], out.strip())
finally:
    c.delete(sb2["id"])
try:
    c.exec(sid, "true", timeout=10, slow_grace=0)
    check("delete", False)
except ApiError as e:
    check("delete", e.status in (404, 410), e.status)
print("FAILED: %s" % ", ".join(fails) if fails else "ALL PASSED")
sys.exit(1 if fails else 0)

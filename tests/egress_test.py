"""Egress mode (sbxd --net-mode egress): a sandbox, and a Dockerfile's RUN steps, reach the allowlisted hosts through
the egress proxy and nothing else. Run against a daemon (or a gateway in front of one) started with --net-mode egress,
the default allowlist, --clean-rootfs, --build-timeout 60 and --build-mem-gb 1; tests/egress_local.sh does that on one
Linux box. What a sandbox shows of its host is checked too: its resolv.conf names no host nameserver or search domain,
its /etc/hosts none of the host's names, and its root no /.singularity.d (with the image's ENV still applied).

usage: SBX_URL=http://127.0.0.1:18791 SBX_TOKEN_FILE=... python3 egress_test.py
"""
import os, socket, sys, time, uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
from sbxclient import ApiError, Client  # noqa: E402

c = Client()
fails = []
IMAGE = os.environ.get("EGRESS_TEST_IMAGE", "python:3.12-slim")
# what the sandbox must not show when the test runs on the daemon's box: the host's search domains and nameservers
HOST_RESOLV = []
try:
    HOST_RESOLV = [w for ln in open("/etc/resolv.conf") if ln.split()[:1] in (["search"], ["domain"], ["nameserver"])
                   for w in ln.split()[1:] if w != "127.0.0.1" and len(w) > 2]
except OSError:
    pass


def check(name, ok, detail=""):
    print("%-34s %s %s" % (name, "PASS" if ok else "FAIL", str(detail).replace("\n", "\\n")[-300:]), flush=True)
    if not ok:
        fails.append(name)


def py(sid, code, timeout=60):
    return c.exec(sid, "python3 - <<'EOF'\n%s\nEOF" % code, timeout=timeout)


FETCH = """
import sys, urllib.request
try:
    r = urllib.request.urlopen(%r, timeout=15)
    print("STATUS", r.status)
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:200])
"""
DIRECT = """
import socket
try:
    s = socket.create_connection((%r, %d), timeout=10)
    print("CONNECTED")
except Exception as e:
    print("ERR", type(e).__name__, e)
"""

sb = c.create(image=IMAGE, cpu=1, memory=2, disk_gb=4, labels={"t": "egress"})
sid = sb["id"]
try:
    rc, out = c.exec(sid, "env | grep -i _proxy | sort", timeout=30)
    check("proxy_env_set", "https_proxy=http://10.89.0.1:3128" in out, out)
    rc, out = c.exec(sid, "cat /etc/resolv.conf", timeout=30)
    ns = [ln.split()[1] for ln in out.splitlines() if ln.startswith("nameserver")]
    check("resolv_conf_synthetic", rc == 0 and ns == ["127.0.0.1"] and "search" not in out and "domain" not in out
          and not any(w in out for w in HOST_RESOLV), out)
    t0 = time.time()
    rc, out = py(sid, "import socket\ntry:\n    print(socket.getaddrinfo('pypi.org', 443))\nexcept Exception as e:\n"
                      "    print('ERR', e)")
    check("dns_lookup_fails_fast", out.startswith("ERR") and time.time() - t0 < 10, "%.1fs %s" % (time.time() - t0, out))
    rc, out = c.exec(sid, "ls -a /; echo PYTHON_VERSION=$PYTHON_VERSION", timeout=30)
    check("no_singularity_dir", rc == 0 and ".singularity.d" not in out, out.replace("\n", " ")[-200:])
    check("image_env_kept", "PYTHON_VERSION=3." in out, out.splitlines()[-1:])
    rc, out = c.exec(sid, "pip install --no-cache-dir --disable-pip-version-check -q six==1.16.0 && "
                          "python3 -c 'import six; print(six.__version__)'", timeout=300)
    check("pip_install_allowed_host", rc == 0 and "1.16.0" in out, "rc=%s %s" % (rc, out))
    rc, out = py(sid, FETCH % "https://pypi.org/simple/six/")
    check("https_allowed_host", "STATUS 200" in out, out)
    rc, out = py(sid, FETCH % "https://example.com/")
    check("https_other_host_refused", "STATUS" not in out and "403" in out, out)
    rc, out = py(sid, FETCH % "http://example.com/")
    check("http_other_host_refused", "STATUS" not in out and "403" in out, out)
    rc, out = py(sid, """
import urllib.request
for host in ("deb.debian.org", "www.python.org"):
    try:
        r = urllib.request.urlopen(urllib.request.Request("http://deb.debian.org/debian/", headers={"Host": host}),
                                   timeout=15)
        print(host, "STATUS", r.status)
    except Exception as e:
        print(host, "ERR", str(e)[:80])
""")
    check("http_same_host_ok_other_host_header_refused",
          "deb.debian.org STATUS 200" in out and "www.python.org ERR HTTP Error 403" in out, out)
    rc, out = c.exec(sid, "apt-get update -o Acquire::Retries=0 2>&1 | tail -3", timeout=300)
    check("apt_get_update_via_proxy", "Reading package lists" in out and "Err" not in out, out)
    rc, out = py(sid, FETCH % "https://1.1.1.1/")
    check("raw_ip_via_proxy_refused", "STATUS" not in out, out)
    rc, out = py(sid, DIRECT % ("1.1.1.1", 443))
    check("raw_ip_direct_refused", "CONNECTED" not in out, out)
    rc, out = py(sid, DIRECT % ("151.101.0.223", 443))  # a pypi.org (Fastly) address, without the proxy
    check("allowed_host_ip_direct_refused", "CONNECTED" not in out, out)
    rc, out = py(sid, "import socket\ntry:\n    print(socket.gethostbyname('example.com'))\nexcept Exception as e:\n"
                      "    print('ERR', e)")
    check("dns_direct_fails", out.startswith("ERR"), out)
    rc, out = c.exec(sid, "unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY; "
                          "python3 -c \"import urllib.request; urllib.request.urlopen('https://pypi.org', timeout=10)\"",
                     timeout=60)
    check("unset_proxy_no_direct_path", rc != 0, "rc=%s %s" % (rc, out[-200:]))
    # SNI must match the allowlist too: CONNECT to an allowed name, then a TLS hello for another name
    rc, out = py(sid, """
import socket, ssl
s = socket.create_connection(("10.89.0.1", 3128), timeout=10)
s.sendall(b"CONNECT pypi.org:443 HTTP/1.1\\r\\nHost: pypi.org:443\\r\\n\\r\\n")
print(s.recv(200).split(b"\\r\\n")[0])
ctx = ssl.create_default_context()
try:
    t = ctx.wrap_socket(s, server_hostname="example.com")
    print("TLS-OK", t.version())
except Exception as e:
    print("ERR", type(e).__name__, e)
""")
    check("sni_mismatch_refused", "TLS-OK" not in out and "ERR" in out, out)
    rc, out = py(sid, """
import socket
s = socket.create_connection(("10.89.0.1", 3128), timeout=10)
s.sendall(b"CONNECT pypi.org:22 HTTP/1.1\\r\\n\\r\\n")
print(s.recv(300).split(b"\\r\\n")[0])
""")
    check("other_port_refused", "403" in out, out)
finally:
    c.delete(sid)

# network_block_all still gives no network at all
sb = c.create(image=IMAGE, cpu=1, memory=1, disk_gb=2, network_block_all=True)
try:
    rc, out = py(sb["id"], FETCH % "https://pypi.org/simple/six/")
    check("block_all_no_egress", "STATUS" not in out, out)
    rc, out = c.exec(sb["id"], "cat /etc/hosts /etc/resolv.conf", timeout=30)
    names = [ln.split()[1] for ln in out.splitlines() if ln.strip() and not ln.startswith(("#", "nameserver", "options"))]
    check("block_all_hosts_synthetic", names[:2] == ["localhost", "localhost"] and len(names) == 3 and
          socket.gethostname().split(".")[0] not in out and "search" not in out, out)
finally:
    c.delete(sb["id"])

# a Dockerfile whose RUN installs from PyPI builds through the same proxy
tag = uuid.uuid4().hex[:8]
t = time.time()
try:
    sb = c.create(dockerfile="FROM %s\nENV EGRESS_T=%s\nRUN echo %s && pip install --no-cache-dir -q six==1.16.0\n"
                  % (IMAGE, tag, tag), cpu=1, memory=1, disk_gb=4)
    rc, out = c.exec(sb["id"], "python3 -c 'import six; print(six.__version__)'", timeout=30)
    check("dockerfile_run_pip_install", rc == 0 and "1.16.0" in out, "%.0fs %s" % (time.time() - t, out))
    rc, out = c.exec(sb["id"], "echo $EGRESS_T $PYTHON_VERSION; ls -a /", timeout=30)
    check("built_image_env_kept_no_singularity_dir", out.startswith(tag + " 3.") and ".singularity.d" not in out,
          out.replace("\n", " ")[:200])
    c.delete(sb["id"])
except ApiError as e:
    check("dockerfile_run_pip_install", False, e)
try:
    c.create(dockerfile="FROM %s\nRUN echo %s && curl -sS https://example.com || python3 -c \"import urllib.request;"
             "urllib.request.urlopen('https://example.com')\"\n" % (IMAGE, tag), cpu=1, memory=1, disk_gb=4, retries=1)
    check("dockerfile_run_other_host_fails", False, "built")
except ApiError as e:
    # the client keeps only the first 500 bytes of the error; the proxy's log has the refusal itself
    check("dockerfile_run_other_host_fails", e.status == 422 and "RUN failed" in str(e), str(e)[:160])
# what a build step sees of the host: the failed build's message carries the RUN output's tail
try:
    c.create(dockerfile="FROM %s\nRUN echo %s; grep -c -E '^(search|domain)' /etc/resolv.conf; "
             "grep nameserver /etc/resolv.conf; ls -a / | grep -c singularity; exit 3\n" % (IMAGE, tag),
             cpu=1, memory=1, disk_gb=4, retries=1)
    check("build_sandbox_resolv_conf_synthetic", False, "built")
except ApiError as e:
    msg = str(e).replace("\\n", "\n")  # the error body is JSON: its newlines arrive escaped
    check("build_sandbox_resolv_conf_synthetic", e.status == 422 and "rc=3" in msg and
          "0\nnameserver 127.0.0.1\n0" in msg and not any(w in msg for w in HOST_RESOLV), msg[-200:])
# build caps: --build-timeout 60 and --build-mem-gb 1 on the daemon under test
try:
    c.create(dockerfile="FROM %s\nRUN echo %s && sleep 600\n" % (IMAGE, tag), cpu=1, memory=1, disk_gb=4, retries=1)
    check("build_timeout_cap", False, "built")
except ApiError as e:
    check("build_timeout_cap", e.status == 422 and "timed out" in str(e), e)
try:
    c.create(dockerfile="FROM %s\nRUN echo %s && python3 -c \"x = b'z' * (3 * 2 ** 30); print('allocated')\"\n" % (IMAGE, tag), cpu=1, memory=1, disk_gb=4, retries=1)
    check("build_memory_cap", False, "built")
except ApiError as e:
    check("build_memory_cap", e.status == 422 and "rc=137" in str(e), e)

print("egress: %s" % ("passed" if not fails else "FAILED: " + ", ".join(fails)))
sys.exit(1 if fails else 0)

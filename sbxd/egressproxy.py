"""Egress proxy of one node for --net-mode egress: the only destination a sandbox's network can reach.

In egress mode each sandbox's netgofer (netproxy.py) runs in a network namespace of its own that has no route
anywhere: its one reachable address is 10.89.0.1:3128, a relay that hands each connection to this proxy's Unix socket.
So whatever a sandbox does (a raw IP, its own DNS, a proxy variable unset), a connection either goes through this proxy
or fails. This process runs in the node's network namespace and decides:
  CONNECT host:443       host must match the allowlist (exact name, or "*.suffix" for its subdomains; an IP literal
                         never matches); then the TLS ClientHello's SNI must match the allowlist too
  GET http://host/...    plain HTTP (apt) to an allowlisted host on port 80; the request goes on as sent
and every address the name resolves to must be a public one (no loopback, private, link-local or cluster addresses),
so an allowlisted name pointed at an internal address reaches nothing. Anything else: 403 with the reason.
One JSON line per connection in --log: host, port, decision, bytes each way, seconds.

usage: python3 -I egressproxy.py --socket PATH --allow 'pypi.org,*.pythonhosted.org,...' [--ports 80,443] [--log F]
Python 3.9+, standard library only.
"""
import argparse, ipaddress, json, os, socket, socketserver, struct, sys, threading, time

IDLE_SEC = 300          # a connection with no traffic either way for this long is closed
HEAD_MAX = 64 << 10     # longest request head accepted


def host_allowed(host, allow):
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False  # an IP literal is never allowlisted
    except ValueError:
        pass
    for pat in allow:
        if pat.startswith("*."):
            if host.endswith(pat[1:]):
                return True
        elif host == pat:
            return True
    return False


def public_addrs(host, port):
    """Every address `host` resolves to, if all are public; else raise."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addrs = []
    for fam, _, _, _, sa in infos:
        ip = ipaddress.ip_address(sa[0])
        if not ip.is_global:
            raise OSError("%s resolves to a non-public address %s" % (host, ip))
        addrs.append((fam, sa))
    if not addrs:
        raise OSError("%s does not resolve" % host)
    return addrs


def sni_of(hello):
    """The server name in a TLS ClientHello record, or None (not TLS, no SNI, truncated)."""
    try:
        if hello[0] != 0x16:
            return None
        n = struct.unpack(">H", hello[3:5])[0]
        h = hello[5:5 + n]
        if h[0] != 0x01:
            return None
        p = 4 + 2 + 32
        p += 1 + h[p]                                   # session id
        p += 2 + struct.unpack(">H", h[p:p + 2])[0]     # cipher suites
        p += 1 + h[p]                                   # compression methods
        end = p + 2 + struct.unpack(">H", h[p:p + 2])[0]
        p += 2
        while p + 4 <= end:
            typ, ln = struct.unpack(">HH", h[p:p + 4])
            p += 4
            if typ == 0:  # server_name: list length, type 0, name length, name
                return h[p + 5:p + 5 + struct.unpack(">H", h[p + 3:p + 5])[0]].decode("ascii", "replace").lower()
            p += ln
    except (IndexError, struct.error):
        return None
    return None


def read_record(sock):
    """One whole TLS record (the ClientHello), up to 16 KiB."""
    buf = b""
    while len(buf) < 5:
        b = sock.recv(5 - len(buf))
        if not b:
            return buf
        buf += b
    need = 5 + struct.unpack(">H", buf[3:5])[0]
    while len(buf) < min(need, 5 + 16384):
        b = sock.recv(need - len(buf))
        if not b:
            break
        buf += b
    return buf


def splice(a, b):
    """Copy both ways until either side closes or IDLE_SEC passes with no traffic. -> (bytes a->b, bytes b->a)."""
    counts = [0, 0]
    last = [time.time()]

    def pump(src, dst, i):
        try:
            while True:
                d = src.recv(65536)
                if not d:
                    break
                dst.sendall(d)
                counts[i] += len(d)
                last[0] = time.time()
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
    for s in (a, b):
        s.settimeout(IDLE_SEC)
    t = threading.Thread(target=pump, args=(b, a, 1), daemon=True)
    t.start()
    pump(a, b, 0)
    t.join()
    return counts


class Proxy(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow, ports, log = (), (80, 443), None


class Handler(socketserver.BaseRequestHandler):
    def deny(self, rec, msg):
        rec.update(decision="deny", reason=msg)
        body = ("open-daytona: egress refused: %s. This sandbox can reach only these hosts: %s\n"
                % (msg, ", ".join(self.server.allow))).encode()
        try:
            self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                                 b"Content-Length: %d\r\n\r\n" % len(body) + body)
        except OSError:
            pass

    def handle(self):
        c = self.request
        c.settimeout(30)
        t0 = time.time()
        rec = {"t": round(t0, 3)}
        up = None
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                d = c.recv(65536)
                if not d:
                    return
                head += d
                if len(head) > HEAD_MAX:
                    return self.deny(rec, "request head too large")
            line = head.split(b"\r\n", 1)[0].decode("latin-1")
            parts = line.split()
            if len(parts) != 3:
                return self.deny(rec, "not an HTTP proxy request")
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                host = host.strip("[]")
                port = int(port) if port.isdigit() else 0
            elif target.lower().startswith("http://"):
                hostport = target[7:].split("/", 1)[0].split("@")[-1]
                host, _, port = hostport.partition(":")
                port = int(port) if port.isdigit() else (80 if not port else 0)
            else:
                return self.deny(rec, "only CONNECT and plain http:// requests are proxied")
            rec.update(method=method, host=host, port=port)
            if port not in self.server.ports:
                return self.deny(rec, "port %d is not allowed" % port)
            if not host_allowed(host, self.server.allow):
                return self.deny(rec, "host %s is not on the allowlist" % host)
            try:
                addrs = public_addrs(host, port)
            except OSError as e:
                return self.deny(rec, str(e))
            up = None
            for fam, sa in addrs:
                try:
                    up = socket.create_connection(sa[:2], timeout=15)
                    rec["addr"] = sa[0]
                    break
                except OSError as e:
                    rec["connect_error"] = repr(e)
            if up is None:
                rec["decision"] = "unreachable"
                c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            if method == "CONNECT":
                rest = head.split(b"\r\n\r\n", 1)[1]
                c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                hello = rest if rest else read_record(c)
                if len(hello) < 5 or hello[0] != 0x16:
                    return self.deny(rec, "CONNECT is for TLS only")
                if len(hello) < 5 + struct.unpack(">H", hello[3:5])[0]:
                    hello += read_record_rest(c, hello)
                sni = sni_of(hello)
                rec["sni"] = sni
                if not sni or not host_allowed(sni, self.server.allow):
                    rec.update(decision="deny", reason="TLS server name %r is not on the allowlist" % sni)
                    return
                up.sendall(hello)
            else:
                req = plain_request(head, method, target, host, port)
                if isinstance(req, str):
                    return self.deny(rec, req)
                up.sendall(req)
                rec["decision"] = "allow"
                rec["bytes_out"], rec["bytes_in"] = len(req), relay_back(up, c)
                return
            rec["decision"] = "allow"
            rec["bytes_out"], rec["bytes_in"] = splice(c, up)
        except Exception as e:
            rec.setdefault("decision", "error")
            rec["error"] = repr(e)[:200]
        finally:
            if up is not None:
                up.close()
            rec["secs"] = round(time.time() - t0, 3)
            if self.server.log:
                try:  # a full log filesystem (ENOSPC) loses the line, not the proxy
                    self.server.log.write(json.dumps(rec) + "\n")
                except (OSError, ValueError):
                    pass


def plain_request(head, method, target, host, port):
    """One plain-HTTP request rebuilt for the origin: GET or HEAD only, a Host header (if sent) naming the same host as
    the URL (a different one would be served by whatever site the CDN behind an allowlisted name maps it to), and
    Connection: close, so a pipelined second request cannot name another host. -> bytes, or the refusal reason."""
    if method not in ("GET", "HEAD"):
        return "plain HTTP allows GET and HEAD only"
    lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
    path = "/" + target[7:].split("/", 1)[1] if "/" in target[7:] else "/"
    out = ["%s %s HTTP/1.1" % (method, path), "Host: %s" % (host if port == 80 else "%s:%d" % (host, port))]
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "host":
            h = v.lower().rstrip(".")
            if h not in (host.lower(), "%s:%d" % (host.lower(), port)):
                return "Host header %s does not match the requested host %s" % (v, host)
            continue
        if k in ("connection", "keep-alive", "proxy-connection", "proxy-authorization", "te", "upgrade",
                 "transfer-encoding", "content-length"):
            continue
        out.append(ln)
    out.append("Connection: close")
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")


def relay_back(up, c):
    """The origin's answer to the client, until the origin closes. -> bytes relayed."""
    n = 0
    up.settimeout(IDLE_SEC)
    try:
        while True:
            d = up.recv(65536)
            if not d:
                break
            c.sendall(d)
            n += len(d)
    except OSError:
        pass
    return n


def read_record_rest(sock, have):
    need = 5 + struct.unpack(">H", have[3:5])[0] - len(have)
    buf = b""
    while len(buf) < need and len(have) + len(buf) < 5 + 16384:
        b = sock.recv(need - len(buf))
        if not b:
            break
        buf += b
    return buf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--allow", required=True, help="comma-separated host names; *.suffix allows its subdomains")
    ap.add_argument("--ports", default="80,443")
    ap.add_argument("--log", default=None)
    a = ap.parse_args()
    if os.path.exists(a.socket):
        os.unlink(a.socket)
    srv = Proxy(a.socket, Handler)
    os.chmod(a.socket, 0o600)
    srv.allow = tuple(h.strip().lower() for h in a.allow.split(",") if h.strip())
    srv.ports = tuple(int(p) for p in a.ports.split(",") if p.strip())
    srv.log = open(a.log, "a", buffering=1) if a.log else None
    print("READY", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())

"""Accept one runsc network-proxy connection on a SOCK_SEQPACKET socket and serve it with runsc-netgofer, run from
here: this process stays in the node's network namespace, so the netgofer's host sockets reach the network, while
the sandbox it serves has its own netns and gVisor netstack (private loopback and ports).
usage: python3 netproxy.py <socket path> <runsc-netgofer path> <sandbox id> [--allow-loopback]   (prints READY)

Egress mode (--egress-relay SOCK ADDR:PORT): sbxd starts this process instead in a network namespace of its own
(`unshare -n`, inside the daemon's user namespace), and the netgofer exec'd from it inherits that namespace. Here it
forks a relay child into one more namespace, joined to this one by a veth pair: this side 10.89.0.2 with a single
route, to ADDR (10.89.0.1) on the relay's side. The relay listens on ADDR:PORT and hands each connection to the egress
proxy's Unix socket SOCK (egressproxy.py, in the node's namespace). So the netgofer reaches ADDR:PORT and nothing else:
no other route exists. (ADDR is not local to the netgofer's namespace on purpose: netgofer refuses every address that
was local there when it started.)"""
import ctypes, os, signal, socket, subprocess, sys, threading, time

args = sys.argv[1:]
relay = None
if "--egress-relay" in args:
    i = args.index("--egress-relay")
    relay = (args[i + 1], args[i + 2])
    del args[i:i + 3]
path, binary, sid = args[:3]
extra = args[3:]
PEER = "10.89.0.2"   # this (the netgofer's) end of the veth pair
CLONE_NEWNET = 0x40000000


def pump(src, dst):
    try:
        while True:
            d = src.recv(65536)
            if not d:
                break
            dst.sendall(d)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def ip(*a):
    subprocess.run(["ip"] + list(a), check=True, stdout=subprocess.DEVNULL)


def egress_relay(sock_path, listen):
    """Fork the relay into its own namespace, wire the veth pair, and return once it listens."""
    host, _, port = listen.rpartition(":")
    up_r, up_w = os.pipe()      # child -> parent: 1 = namespace made, 2 = listening
    go_r, go_w = os.pipe()      # parent -> child: the veth end has been moved in
    pid = os.fork()
    if pid == 0:
        try:
            os.close(up_r)
            os.close(go_w)
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG: dies with the netgofer
            if libc.unshare(CLONE_NEWNET) != 0:
                os._exit(2)
            os.write(up_w, b"1")
            os.read(go_r, 1)
            ip("link", "set", "lo", "up")
            ip("addr", "add", host + "/32", "dev", "vB")
            ip("link", "set", "vB", "up")
            ip("route", "add", PEER + "/32", "dev", "vB")
            ls = socket.socket()
            ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            ls.bind((host, int(port)))
            ls.listen(256)
            os.write(up_w, b"2")
            os.close(up_w)
            while True:  # lives as long as the sandbox: one failed connection (EMFILE, no thread) must not end it
                try:
                    c, _ = ls.accept()
                except OSError:
                    time.sleep(0.1)
                    continue
                try:
                    u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    u.connect(sock_path)
                except OSError:
                    c.close()
                    continue
                try:
                    threading.Thread(target=pump, args=(c, u), daemon=True).start()
                    threading.Thread(target=pump, args=(u, c), daemon=True).start()
                except RuntimeError:
                    for x in (c, u):
                        x.close()
        finally:
            os._exit(1)
    os.close(up_w)
    os.close(go_r)
    if os.read(up_r, 1) != b"1":
        sys.exit("egress relay: no network namespace")
    ip("link", "set", "lo", "up")
    ip("link", "add", "vA", "type", "veth", "peer", "name", "vB", "netns", str(pid))
    ip("addr", "add", PEER + "/32", "dev", "vA")
    ip("link", "set", "vA", "up")
    ip("route", "add", host + "/32", "dev", "vA")
    os.write(go_w, b"1")
    os.close(go_w)
    if os.read(up_r, 1) != b"2":
        sys.exit("egress relay failed to start")
    os.close(up_r)


if relay:
    egress_relay(*relay)
if os.path.exists(path):
    os.unlink(path)
s = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
s.bind(path)
s.listen(1)
print("READY", flush=True)
c, _ = s.accept()
s.close()
os.unlink(path)
fd = c.detach()
os.set_inheritable(fd, True)
os.dup2(fd, 3) if fd != 3 else None
os.execv(binary, ["runsc-netgofer", "netgofer", "--uds-fd=3", "--mtu=1500", "--apply-caps=false"] + extra + [sid])

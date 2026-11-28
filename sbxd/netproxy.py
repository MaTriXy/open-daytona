"""Accept one runsc network-proxy connection on a SOCK_SEQPACKET socket and serve it with runsc-netgofer, run from
here: this process stays in the node's network namespace, so the netgofer's host sockets reach the network, while
the sandbox it serves has its own netns and gVisor netstack (private loopback and ports).
usage: python3 netproxy.py <socket path> <runsc-netgofer path> <sandbox id> [--allow-loopback]   (prints READY)"""
import os, socket, sys
path, binary, sid = sys.argv[1:4]
extra = sys.argv[4:]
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

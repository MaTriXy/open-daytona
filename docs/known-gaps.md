# Known gaps

## No inbound ports

No inbound ports: nothing outside a sandbox can connect to a service inside it, so there are no preview links.

## No Docker-in-Docker

No Docker-in-Docker, so no docker compose tasks.

## No GPU sandboxes

No GPU sandboxes; a create asking for a GPU fails.

## CPU is limited by core pinning

CPU is limited by core pinning, not a quota: a `cpu=1` sandbox runs on 4 cores it shares with other sandboxes, so
it gets up to 4 cores when they are idle. Admission keeps the pool at no fewer than `--cores-per-sandbox` cores
(0.8) per running sandbox when it is full; no single sandbox is guaranteed that share.

## Memory limit is polled

The polling memory limit can overshoot by about 8% before the kill lands. Fork-heavy work also takes more memory
under gVisor than under Linux, so such a task can be killed here while it fits elsewhere.

## Dockerfile coverage

Dockerfile coverage: one FROM stage; no `ADD <url>`, archive auto-extraction, zstd layers or `COPY --chmod`.

## Cold builds

Cold builds take tens of seconds to minutes per image; the shared cache and prebuild pay that once per pool.

## C-c behind an unread terminal line

C-c behind an unread terminal line: upstream gVisor raises no SIGINT for C-c once a line typed with Enter sits
unread on a tty (keys sent to a tmux pane while a command runs). The fix is proposed as
[gvisor/gvisor#18062](https://github.com/gvisor/gvisor/pull/18062). Until gVisor merges it, `install_runsc.sh`
installs a runsc built with it on x86_64
([release](https://github.com/andylizf/open-daytona/releases/tag/runsc-20261116.0-devpts-isig1); rebuild with
`scripts/build_runsc_patched.sh`). With `--upstream`, and always on aarch64, the gap remains; from an exec,
`tcflush(fd, TCIFLUSH)` on the pane's tty and then `kill -INT` its foreground process group works around it.

## One gateway over plain HTTP

One gateway, over plain HTTP: keep it, and the nodes' daemon ports, on a network you trust.

## Daytona SDK

Daytona SDK: the autostop, TTL and lifecycle-policy setters are accepted but not applied; behind a proxy or
tunnel the gateway needs `--public-url` for the SDK's toolbox URLs; calls not listed in
[daytona-compat.md](daytona-compat.md) are unsupported. Images with local files are refused through the SDK, and
streamed logs arrive when the command ends.

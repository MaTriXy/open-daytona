# Known gaps

## No inbound ports

No inbound ports: nothing outside a sandbox can connect to a service inside it, so there are no preview links.

## No Docker-in-Docker

No Docker-in-Docker, so no docker compose tasks.

## GPU sandboxes: NVIDIA, one node, no stop

GPU sandboxes ([design.md](design.md#gpus)) use NVIDIA GPUs through gVisor's nvproxy: no other vendor, a host driver
that the installed runsc's nvproxy supports, and all of a sandbox's GPUs on one node. A GPU sandbox cannot be stopped
and started. Outside a Slurm job that constrains devices, the daemon's default `--gpus auto` hands out every GPU its
user can open; name them with `--gpus`.

## CPU is limited by core pinning

CPU is limited by core pinning, not a quota: a `cpu=1` sandbox runs on 4 cores it shares with other sandboxes, so
it gets up to 4 cores when they are idle. Admission keeps the pool at no fewer than `--cores-per-sandbox` cores
(0.8) per running sandbox when it is full; no single sandbox is guaranteed that share.

## Memory limit is polled

The polling memory limit can overshoot by about 8% before the kill lands. Fork-heavy work held several times its
Linux memory under upstream gVisor, which copies 2 MiB on every copy-on-write break; the default x86_64 runsc copies
only the written pages, as Linux does, and holds forked workers to about their Linux memory, at the cost of more page
faults when children write most of what they inherited ([design](design.md#memory)). With `--upstream`, and always on
aarch64, the gap remains.

## Dockerfile coverage

Dockerfile coverage: one FROM stage; no `ADD <url>`, archive auto-extraction, zstd layers or `COPY --chmod`.

## Cold builds

Cold builds take tens of seconds to minutes per image; the shared cache and prebuild pay that once per pool.

## C-c behind an unread terminal line

C-c behind an unread terminal line: upstream gVisor raises no SIGINT for C-c once a line typed with Enter sits
unread on a tty (keys sent to a tmux pane while a command runs). The fix is proposed as
[gvisor/gvisor#18062](https://github.com/gvisor/gvisor/pull/18062). Until gVisor merges it, `install_runsc.sh`
installs a runsc built with it on x86_64
([release](https://github.com/andylizf/open-daytona/releases/tag/runsc-20261116.0-devpts-isig1-cow1); rebuild with
`scripts/build_runsc_patched.sh`). With `--upstream`, and always on aarch64, the gap remains; from an exec,
`tcflush(fd, TCIFLUSH)` on the pane's tty and then `kill -INT` its foreground process group works around it.

## One gateway over plain HTTP

One gateway, over plain HTTP: keep it, and the nodes' daemon ports, on a network you trust.

## Daytona SDK

Daytona SDK: the autostop, TTL and lifecycle-policy setters are accepted but not applied; behind a proxy or
tunnel the gateway needs `--public-url` for the SDK's toolbox URLs and its S3 endpoint; calls not listed in
[daytona-compat.md](daytona-compat.md) are unsupported. An Image with local files needs, over plain http,
`client/daytona_s3_http.py` imported in the client (the SDK's uploader refuses http otherwise), and streamed logs arrive
when the command ends. Through the 2.x protocol, images with local files are still refused.

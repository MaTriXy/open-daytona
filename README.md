# open-daytona

An open, self-hosted sandbox pool for agent RL, in the spirit of Daytona, that runs on Slurm clusters with no root
and no Docker. The one requirement on the nodes is that unprivileged user namespaces are enabled.

Not affiliated with or endorsed by Daytona Platforms, Inc. Daytona is a trademark of its owner.

Agent RL needs hundreds to thousands of isolated Linux containers at once, each built from a task's Dockerfile, each
running an agent's shell commands for minutes. On a shared HPC cluster you usually cannot run Docker, have no root,
no subuid range and no cgroup delegated to you. open-daytona runs every sandbox under
[gVisor](https://gvisor.dev) as an unprivileged user inside ordinary Slurm jobs, builds images from Dockerfiles
itself, and puts one HTTP gateway in front of the whole pool:

- gVisor without root: `runsc` (gVisor's runtime) runs as root of a user namespace the daemon creates for itself, with no setuid
  helper, no subuid range and no cgroup delegation.
- A private network per sandbox: each sandbox has its own gVisor network stack, with its own loopback and port space,
  and its outbound TCP and UDP go through the node. Services on the same port in different sandboxes never collide.
- Per-sandbox limits: past its memory limit a sandbox's largest process is killed with exit code 137 and the sandbox
  survives; CPU is a floor of pinned cores; disk is capped per sandbox, with ENOSPC inside it.
- An image builder for registry images and Dockerfiles (RUN, COPY, ADD, ENV, WORKDIR, USER) with a shared image cache,
  so each image is built once per pool.
- A gateway that places sandboxes on the least-loaded node, preferring one that already has the image, and keeps routing to a node that stops answering for a
  grace period, so a briefly overloaded node keeps its sandboxes.
- CPU admission: the gateway runs at most floor(live cores / `--cores-per-sandbox`) sandboxes, 0.8 core each by
  default, and queues further creates in FIFO order.
- Slurm pilot scripts that turn ordinary jobs into sandbox capacity.
- Daytona-SDK compatibility layers for both protocols of the official `daytona` Python SDK, tested unmodified
  through the async client at versions 0.234.0 and 2.3.0: create from an image or a Dockerfile without local files, exec, sessions that keep
  their working directory, exported variables and functions (not aliases, shell options or background jobs), log streaming delivered when a command ends, file upload and
  download (0.x `upload_file`/`download_file`, 2.x `write_bytes`/`read_bytes`), get and list by labels, stop and start, and delete ([docs/daytona-compat.md](docs/daytona-compat.md)). Other SDK versions were not tested. Harbor's Daytona environment uses only tested 0.x calls; Harbor itself was
  not run against it.
- Record and replay tools that replay recorded agent episodes against two sandbox backends and compare what the
  environment returned.

## Architecture

```
RL rollout workers (sbxclient.py, examples/rl_adapter.py, or the daytona SDK)
   |  HTTP + bearer token:  /v1/... (own API)   /api/... and /api/v2/... (Daytona SDK 0.x and 2.x)
   v
gateway.py: placement by load and cached images, slow-node grace
   |  HTTP, one connection pool per node     (optional: reverse SSH tunnels, docs/relay.md)
   v
sbxd.py on each node (one per Slurm pilot job, under unshare -Ur)
   |-- builder.py      registry pulls, Dockerfile builds in a gVisor build sandbox, shared image cache
   |-- memenforce.py   per-sandbox memory limit
   |-- netproxy.py     per-sandbox netstack -> runsc-netgofer -> node network
   v
runsc (gVisor) sandboxes: overlay rootfs capped at disk_gb, pinned cores, own netstack
```

The daemon and the gateway speak the same API ([docs/api.md](docs/api.md)), so a client can use one node directly or
the whole pool through the gateway. How each piece works and why: [docs/design.md](docs/design.md).

## Requirements

- Linux on x86_64 or aarch64, with unprivileged user namespaces enabled (`unshare -Ur true` must work; on Ubuntu
  23.10 and later an administrator has to set `kernel.apparmor_restrict_unprivileged_userns=0`).
- Python 3.9 or newer, standard library only (3.11 or newer recommended for the daemon at hundreds of sandboxes per
  node); `curl`, `bzip2`, `tar`; `lz4` for the shared image cache.
- Tens of GB of node-local disk for images and sandbox layers.
- For the pool: Slurm, and a filesystem shared by the login node and the compute nodes.

## Quickstart: one node

```bash
git clone https://github.com/andylizf/open-daytona.git && cd open-daytona
bash sbxd/install_runsc.sh          # gVisor runsc (patched on x86_64, see Known gaps) + a static busybox, into ./bin
mkdir -p ~/.config/open-daytona
(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > ~/.config/open-daytona/token)

# --mem-gb: the memory this node may give to sandboxes
python3 -I sbxd/sbxd.py --bind 127.0.0.1 --port 8791 --job-dir ./tmp/job --images-dir ./tmp/images \
    --runsc ./bin/runsc --token-file ~/.config/open-daytona/token --mem-gb 16 --log ./tmp/sbxd.log &
python3 -I gateway/gateway.py --port 8790 --backends 127.0.0.1:8791 &
```

The gateway, the daemon and the client all read the token from `~/.config/open-daytona/token` unless told otherwise
(`--token-file`, or `SBX_TOKEN` / `SBX_TOKEN_FILE` for the client).

On aarch64, `install_runsc.sh` needs a static busybox from you (`BUSYBOX_PATH=/bin/busybox` with Debian or Ubuntu's
`busybox-static` package); see the script's header.

Then, from Python:

```python
import sys; sys.path.insert(0, "client")
from sbxclient import Client

c = Client("http://127.0.0.1:8790")   # token from ~/.config/open-daytona/token
sb = c.create(image="python:3.12-slim", cpu=2, memory=4, disk_gb=10)   # memory and disk in GiB
print(c.exec(sb["id"], "python -c 'print(6*7)'", timeout=30))   # (0, '42\n')
c.put(sb["id"], "/app/f.txt", b"hello"); print(c.get(sb["id"], "/app/f.txt"))
c.delete(sb["id"])
```

`tests/smoke_local.sh` does all of the above and checks create, exec as root and as another user, timeouts, exit
codes, files, the memory limit, the disk limit, outbound network and delete, against the daemon and through the
gateway.

For an asyncio RL harness, `examples/rl_adapter.py` wraps the client as an async sandbox object (`exec`,
`write_file`, `read_file`, idempotent retries, heartbeat, and a delete that runs on exit, cancellation included).

## Running a pool on Slurm

1. Clone the repository on the shared filesystem (this path is `SBX_HOME`), run `sbxd/install_runsc.sh` there, and
   create the token as above.
2. Copy `slurm/open-daytona.env.example` to `$SBX_HOME/open-daytona.env` and set what differs on your cluster:
   node-local scratch, partition and walltime, which node address to listen on, the port range, and optionally a
   shared image cache directory.
3. Submit pilots. Each argument is `slot:cores:mem_gb`: a slot number that names the job (`open-daytona-<slot>`) and,
   with the relay of step 4, picks its tunnel port; then the job's cores and memory. `plan_pilots.sh` suggests shapes from what
   the partition has free:

   ```bash
   slurm/plan_pilots.sh <partition> 256          # 256 = target total cores; prints e.g. "0:64:128 1:64:128 2:64:128 3:64:128"
   slurm/start_pilots.sh 0:64:128 1:64:128 2:64:128 3:64:128
   ```

   Each pilot starts one daemon on its node and registers it in `$SBX_HOME/registry/`.
4. Start the gateway where your training jobs can reach it and where it can read the registry:

   ```bash
   python3 -I gateway/gateway.py --bind <address> --port 8790 --registry-dir $SBX_HOME/registry
   ```

   If the gateway cannot connect to the compute nodes (the training runs on another cluster), use the reverse-tunnel
   relay in [docs/relay.md](docs/relay.md).
5. Point clients at it: `SBX_URL=http://<address>:8790`; for Daytona SDK 0.x `DAYTONA_API_URL=http://<address>:8790/api`,
   for 2.x `DAYTONA_V2_API_URL=http://<address>:8790/api/v2`, and `DAYTONA_API_KEY=<token>` for either.

Operations: `slurm/reload_daemon.sh <job>` loads new daemon code into a running pilot without losing its sandboxes;
`slurm/stop_pilots.sh <job>...` packs each pilot's node-local logs and records and cancels it; `slurm/set_mem_limit.sh` changes the memory
limit on running pilots; `POST /v1/prebuild` builds a task list's images on every node ahead of time.

## Semantics compared with a hosted sandbox

The middle column describes a typical cgroup-based hosted sandbox service.

| | hosted sandbox | open-daytona |
|---|---|---|
| Memory | `memory.max` with no swap; the kernel OOM killer kills the largest process (exit code 137) and the sandbox lives on | the same outcome, enforced by polling every 50 ms because there is no cgroup; page cache is not counted |
| CPU | `nproc` shows the host's CPUs; a `cpu.max` quota holds the sandbox to `cpu` cores | `nproc` shows 48 CPUs by default; the sandbox runs on `max(cpu, 4)` pinned cores shared with other sandboxes, with no quota within them |
| Network | own network namespace; inbound access through preview URLs or published ports | own gVisor network stack; outbound TCP and UDP through the node; no inbound connections; `network_block_all` for none |
| Disk | per-sandbox quota | per-sandbox overlay capped at `disk_gb`; past it, ENOSPC inside that sandbox only |

Commands return stdout and stderr merged, with output over 8 MiB cut to its head and tail, and exit code 124 on
timeout. A sandbox nobody has called for `idle_ttl_sec` (default 900 s) is deleted, which reaps the sandboxes of
crashed rollout workers. Stopping a sandbox checkpoints it to the node's disk and ends the processes its commands
started; starting it restores it with its files. The checkpoint takes node disk about the size of the sandbox's memory, and
a sandbox left stopped is deleted after `--stopped-ttl` (one day by default).

The gateway admits at most floor(live cores / `--cores-per-sandbox`) running sandboxes; the default of 0.8 core per
sandbox is where timing-sensitive tests and RL rewards matched Daytona, and 0 turns admission off. Each running
sandbox takes one slot whatever its `cpu`, from create until it is deleted or stopped. Starting a stopped sandbox
takes a slot again without waiting, so starts can briefly push the running count past capacity. Creates beyond capacity wait in one FIFO queue and are admitted in order
as slots free:

- `/v1` creates block while queued and return 503 with `queue_timeout: true` after the request's `queue_timeout_sec`,
  or after the gateway's `--queue-timeout` (3000 s) when the request does not set one. The create keeps its place in
  the queue for `--queue-retry-grace` (120 s): a retry with the same `request_id` in that window resumes at that
  place, and one nobody retries is dropped. `sbxclient` and the RL adapter retry with the same `request_id`.
- Daytona SDK 2.x gets the create back at once in state `queued` and waits for `started`. A create still queued after
  its `create_timeout_seconds` ends `destroyed`, which is what the SDK documents for that budget.
- Daytona SDK 0.x sees `creating` until the sandbox starts. `CreateSandboxFromImageParams(queue_timeout=N)` bounds the
  wait in seconds, and when it runs out the SDK raises `DaytonaQueueTimeoutError`. Raise `create`'s `timeout` above
  its 60 s default when the pool may queue.
- `GET /v1/health` reports, under `admission`, the capacity, `running` (which includes creates being made), `queued`
  and the oldest wait; free slots are capacity minus running.

## Known gaps

- No inbound ports: nothing outside a sandbox can connect to a service inside it, so there are no preview links.
- No Docker-in-Docker, so no docker compose tasks.
- No GPU sandboxes; a create asking for a GPU fails.
- CPU is limited by core pinning, not a quota: a `cpu=1` sandbox runs on 4 cores it shares with other sandboxes, so
  it gets up to 4 cores when they are idle. Admission keeps the pool at no fewer than `--cores-per-sandbox` cores
  (0.8) per running sandbox when it is full; no single sandbox is guaranteed that share.
- The polling memory limit can overshoot by about 8% before the kill lands. Fork-heavy work also takes more memory
  under gVisor than under Linux, so such a task can be killed here while it fits elsewhere.
- Dockerfile coverage: one FROM stage; no `ADD <url>`, archive auto-extraction, zstd layers or `COPY --chmod`.
- Cold builds take tens of seconds to minutes per image; the shared cache and prebuild pay that once per pool.
- C-c behind an unread terminal line: upstream gVisor raises no SIGINT for C-c once a line typed with Enter sits
  unread on a tty (keys sent to a tmux pane while a command runs). The fix is proposed as
  [gvisor/gvisor#18062](https://github.com/gvisor/gvisor/pull/18062). Until gVisor merges it, `install_runsc.sh`
  installs a runsc built with it on x86_64
  ([release](https://github.com/andylizf/open-daytona/releases/tag/runsc-20261116.0-devpts-isig1); rebuild with
  `scripts/build_runsc_patched.sh`). With `--upstream`, and always on aarch64, the gap remains; from an exec,
  `tcflush(fd, TCIFLUSH)` on the pane's tty and then `kill -INT` its foreground process group works around it.
- One gateway, over plain HTTP: keep it, and the nodes' daemon ports, on a network you trust.
- Daytona SDK: the autostop, TTL and lifecycle-policy setters are accepted but not applied; behind a proxy or
  tunnel the gateway needs `--public-url` for the SDK's toolbox URLs; calls not listed in [docs/daytona-compat.md](docs/daytona-compat.md) are unsupported. Images with local files are
  refused through the SDK, and streamed logs arrive when the command ends.

## Results

One replay of 1,536 recorded terminal-agent RL episodes, each replayed at its recorded times and all running
concurrently through the gateway on CPU nodes with 294 cores in total:

| | |
|---|---|
| concurrent sandboxes | 1,536 |
| errors | 0 |
| create time, p50 | 4.0 s |
| exec round trip, p50 | 0.14 s |

That run, before admission control, gave each sandbox about 0.19 core: timing-sensitive tests failed and RL rewards
drifted from Daytona at that density, and matched Daytona at about 0.8 core per sandbox, the admission default.

## Record and replay

`replay/` compares environment fidelity across sandbox backends without a model. `record.py` wraps a harness's
sandbox and writes each episode's commands, outputs, exit codes and timing to a JSONL trace; `replay.py` replays
traces against a backend at the recorded times and concurrency; `compare.py` reports create and exec latency, exit
code and output agreement with the recording, and per-episode grade agreement between two runs. Any backend with an
async `exec` and `write_file` plugs in through `--backend module:Factory`.

## Repository layout

| path | contents |
|---|---|
| `sbxd/` | node daemon, memory enforcer, image builder, network proxy, `install_runsc.sh` |
| `gateway/` | gateway and the Daytona-SDK layer, systemd unit example |
| `client/` | standard-library Python client |
| `slurm/` | pilot job, submit/stop/reload scripts, site config example, optional relay |
| `replay/` | record–replay parity tools |
| `examples/` | asyncio RL harness adapter |
| `patches/`, `scripts/` | the gVisor patch the default runsc carries, and the script that builds that runsc |
| `tests/` | single-node smoke test, Daytona SDK test |
| `docs/` | API, design, relay, Daytona compatibility |

## License

Apache-2.0 ([LICENSE](LICENSE)). gVisor, also Apache-2.0, is not in the source tree. `sbxd/install_runsc.sh` fetches
`runsc` from this repository's release, built from gVisor's source plus `patches/devpts-isig-pending-line.patch`, and
checks it against a SHA-256 pinned in the script. With `--upstream` it fetches gVisor's own release and checks its
published SHA-512.

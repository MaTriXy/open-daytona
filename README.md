<p align="center">
  <img src="docs/assets/logo.svg" width="112" alt="open-daytona logo">
</p>

<h1 align="center">open-daytona: Agent Sandboxes on the Slurm Cluster You Already Have</h1>

<p align="center">
  <a href="https://github.com/andylizf">Zhifei Li</a> · Princeton University
</p>

<p align="center">
| <a href="docs/design.md"><b>Design</b></a> | <a href="docs/api.md"><b>HTTP API</b></a> | <a href="docs/daytona-compat.md"><b>Daytona SDK</b></a> | <a href="skills/README.md"><b>Agent skills</b></a> |
<!-- Website link: | <a href="https://zhifei.li/open-daytona/"><b>Website</b></a> | goes here once GitHub Pages serves site/. -->
</p>

<p align="center">
  <a href="AGENTS.md"><img src="https://img.shields.io/badge/Agent--native-AGENTS.md-0F766E.svg" alt="Agent-native repository"></a>
  <a href="docs/daytona-compat.md"><img src="https://img.shields.io/badge/Daytona_SDK-0.234.0_%C2%B7_2.3.0_tested-2A78D6.svg" alt="Daytona SDK 0.234.0 and 2.3.0 tested"></a>
  <a href="https://gvisor.dev"><img src="https://img.shields.io/badge/runtime-gVisor-4285F4.svg" alt="Runtime: gVisor"></a>
  <img src="https://img.shields.io/badge/Python-3.9%2B_%C2%B7_stdlib_only-3776AB.svg?logo=python&logoColor=white" alt="Python 3.9+, standard library only">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-green.svg" alt="License: Apache 2.0"></a>
</p>

<p align="center">
  <b>Not affiliated with or endorsed by Daytona Platforms, Inc. Daytona is a trademark of its owner.</b>
</p>

> [!TIP]
> **This is an agent-native repository.** Your coding agent (Claude Code, Codex, ...) can deploy a pool on your
> cluster and connect your harness to it: it reads [`AGENTS.md`](AGENTS.md) for the rules and the map of the code,
> and follows a [skill](skills/README.md) for each task.

---

<p align="center">
  <img src="docs/assets/demo.svg" width="100%" alt="Terminal recording: with DAYTONA_V2_API_URL pointing at an open-daytona gateway, the unmodified daytona 2.3.0 SDK creates a python:3.12-slim sandbox, runs uname and a Python one-liner in it (gVisor kernel, prints 42) and deletes it">
  <br><sub>The unmodified <code>daytona</code> 2.3.0 SDK against a gateway and one node in a Linux VM. Real recording, played back at its recorded speed.</sub>
</p>

open-daytona runs isolated Linux sandboxes for agent RL inside **ordinary Slurm jobs, with no root and no Docker**,
and serves them through the API that the official `daytona` Python SDK speaks. The same 1,536 recorded terminal-agent
RL episodes were replayed on open-daytona and on Daytona's hosted service. With CPU admission on, the default, a
command round trip took **0.070 s** at the median against **0.156 s** on Daytona, timed from the same client machine, and **no episode ended on an
infrastructure error**. In a run that started all 1,536 sandboxes at once, a sandbox was ready **4.0 s** after its
create against **32.1 s** on Daytona. The unmodified SDK passes the repository's SDK test, **21 of 21** checks at
version 0.234.0 and **20 of 20** at 2.3.0.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.svg">
    <img src="docs/assets/results-light.svg" width="90%" alt="Bar charts. Median command round trip: open-daytona 0.070 s, Daytona 0.156 s. Median time from create to a ready sandbox: open-daytona 4.0 s, Daytona 32.1 s.">
  </picture>
  <br><sub>open-daytona's median command round trip is under half of Daytona's, and its median time to a ready sandbox under an eighth. Command times come from the run with CPU admission (at most one running sandbox per 0.8 core, the rest queued), create times from the run that started all 1,536 sandboxes at once; <a href="#results">Results</a> gives each run's setup.</sub>
</p>

## About

open-daytona turns a cluster's CPU nodes into a sandbox service through three designs:

1. **gVisor with no privileges.** [gVisor](https://gvisor.dev) is a kernel written in Go that runs in user space and
   serves each sandbox's system calls. The node daemon re-executes itself under `unshare -Ur`, so gVisor's runtime,
   `runsc`, runs as root of a user namespace of its own. It needs no setuid helper, and neither of the two things
   rootless Docker and Podman rely on an administrator for: a subuid range and a delegated cgroup. The nodes need only
   unprivileged user namespaces enabled. Each sandbox gets its own network stack, a disk cap with ENOSPC inside it,
   and a memory limit that kills its largest process with exit code 137 while the sandbox lives on.
2. **A pool made of Slurm jobs.** Pilot jobs turn ordinary allocations into capacity. Dockerfiles are built once per
   pool into a shared image cache, and one gateway places each create on the least-loaded node, preferring one that
   has the image. The gateway runs sandboxes at 0.8 core each and queues further creates in FIFO order, the
   density at which timing-sensitive tests and RL rewards matched Daytona.
3. **The Daytona SDK as the client.** Both protocols of the official `daytona` Python SDK, 0.x (the line Harbor pins;
   Harbor itself was not run against open-daytona) and 2.x (what a plain `pip install daytona` gives), work unmodified, alongside the pool's own `/v1` API, a
   standard-library client and an asyncio adapter for RL harnesses.

### Overview

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <img src="docs/assets/architecture-light.svg" width="100%" alt="Architecture: RL rollout workers (daytona SDK, sbxclient.py, rl_adapter.py) send HTTP requests to gateway.py, which serves the pool's own API and both Daytona protocols, admits sandboxes at 0.8 core each in FIFO order and places them by load and cached image. The gateway forwards to pilot jobs on a Slurm cluster, each running sbxd.py under unshare -Ur with several gVisor sandboxes, and the pilots share one image cache.">
  </picture>
</p>

Rollout workers call one gateway over HTTP with a bearer token. The gateway forwards each call to the node daemon
(`sbxd.py`) that holds the sandbox; each daemon runs inside one Slurm pilot job and starts gVisor sandboxes there,
with `builder.py` pulling and building images, `memenforce.py` holding each sandbox to its memory limit and
`netproxy.py` connecting each sandbox's network stack to the node's network. The
daemon and the gateway speak the same API ([docs/api.md](docs/api.md)), so a client can use one node directly or the
whole pool through the gateway. When the gateway cannot reach the compute nodes, reverse SSH tunnels carry the traffic
([docs/relay.md](docs/relay.md)). How each piece works and why: [docs/design.md](docs/design.md).

## Getting started

> [!TIP]
> To set up a pool with a coding agent, ask it: "Deploy an open-daytona pool on our Slurm cluster, following
> `skills/deploy-pool/SKILL.md`." Then: "Point our harness at the pool, following `skills/connect-sdk/SKILL.md`."
> Each skill checks every step and reports what it ran.

### Requirements

- Linux on x86_64 or aarch64, with unprivileged user namespaces enabled (`unshare -Ur true` must work; on Ubuntu
  23.10 and later an administrator has to set `kernel.apparmor_restrict_unprivileged_userns=0`).
- Python 3.9 or newer, standard library only (3.11 or newer recommended for the daemon at hundreds of sandboxes per
  node); `curl`, `bzip2`, `tar`; `lz4` for the shared image cache.
- Tens of GB of node-local disk for images and sandbox layers.
- For the pool: Slurm, and a filesystem shared by the login node and the compute nodes.

### Quickstart: one node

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

Or with the unmodified Daytona SDK, as in the recording above:

```bash
pip install daytona                  # 2.x; for the 0.x line use DAYTONA_API_URL=http://127.0.0.1:8790/api instead
export DAYTONA_V2_API_URL=http://127.0.0.1:8790/api/v2 DAYTONA_API_KEY=$(cat ~/.config/open-daytona/token)
```

```python
from daytona import Daytona

sandbox = Daytona().v2.create("python:3.12-slim")
print(sandbox.exec('python -c "print(6*7)"').stdout)
sandbox.delete()
```

`tests/smoke_local.sh` does all of the above and checks create, exec as root and as another user, timeouts, exit
codes, files, the memory limit, the disk limit, outbound network and delete, against the daemon and through the
gateway.

For an asyncio RL harness, `examples/rl_adapter.py` wraps the client as an async sandbox object (`exec`,
`write_file`, `read_file`, idempotent retries, heartbeat, and a delete that runs on exit, cancellation included).

### Running a pool on Slurm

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

## Results

Each run replayed the same 1,536 recorded terminal-agent RL episodes (64 tasks, 24 episodes each): no model and no
GPU, each episode creating a sandbox, running its recorded commands at their recorded times, grading the end state
and deleting the sandbox. Create time is measured at the client, from the create request to a sandbox ready for
commands. The
admission run and the Daytona run were driven from the same client machine, so Daytona's times include the network
path from that machine to its hosted service.

| | open-daytona, all at once | open-daytona, with CPU admission | Daytona (hosted) |
|---|---|---|---|
| admission | none: all 1,536 at once | at most 323 running, the rest queued in FIFO order | none |
| CPU | 294 cores in all, about 0.19 core per sandbox | 259 sandbox cores, 0.8 core per sandbox | as each task requests (1 core for most, 4 for 96 of 1,536) |
| sandbox ready after create, median | 4.0 s | (time in the queue dominates) | 32.1 s |
| command round trip, median | 0.14 s | 0.070 s (172,533 commands) | 0.156 s (171,731 commands) |

The first run, before admission control, gave each sandbox about 0.19 core: timing-sensitive tests failed and RL
rewards drifted from Daytona at that density, and matched Daytona at about 0.8 core per sandbox, now the admission
default. In both open-daytona runs no episode ended on an infrastructure error, that is, a failure outside the agent's own
actions, such as a create, command or file upload that did not complete.

Three more checks cover fidelity:

- `tests/daytona_sdk_test.py` drives the unmodified SDK through every call
  [docs/daytona-compat.md](docs/daytona-compat.md) lists as tested: 21 of 21 checks pass with `daytona` 0.234.0 and
  20 of 20 with 2.3.0.
- On 104 terminal-agent tasks (Terminal-Bench 2.1's 89 and 15 RL training tasks), 99
  reference solutions passed in the pool's acceptance run, and the 5 that failed (build-cython-ext,
  mcmc-sampling-stan, protein-assembly, qemu-alpine-ssh, qemu-startup) also fail on Daytona. With the per-sandbox
  memory limit on, as it is by default, 97 passed; fork-heavy tasks take more memory under gVisor (Known gaps).
- Upstream gVisor raises no SIGINT for C-c once a typed line sits unread on a terminal,
  which strands an agent that types ahead and then interrupts a hung program. The fix is proposed upstream as
  [gvisor/gvisor#18062](https://github.com/gvisor/gvisor/pull/18062), and the runsc that `install_runsc.sh` installs
  on x86_64 carries it.

## Semantics compared with a hosted sandbox

The middle column describes a typical cgroup-based hosted sandbox service.

| | hosted sandbox | open-daytona |
|---|---|---|
| Memory | `memory.max` with no swap; the kernel OOM killer kills the largest process (exit code 137) and the sandbox lives on | the same outcome, enforced by polling every 50 ms because there is no cgroup; page cache is not counted |
| CPU | `nproc` shows the host's CPUs; a `cpu.max` quota holds the sandbox to `cpu` cores | `nproc` shows 48 CPUs by default; `/sys/fs/cgroup/cpu.max` shows the `cpu` quota (read-only, so thread pools such as joblib's size from it); the sandbox runs on `max(cpu, 4)` pinned cores shared with other sandboxes, with no quota within them |
| Working directory | the image's WORKDIR, else the user's home | the same |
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

## Features in detail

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
| `tests/` | single-node smoke test, Daytona SDK test, admission test |
| `docs/` | API, design, relay, Daytona compatibility; `docs/assets/` holds the README's figures and the script that draws them |
| [`AGENTS.md`](AGENTS.md), [`skills/`](skills/README.md) | instructions and skills for coding agents |
| `site/` | the project page, deployed by `.github/workflows/pages.yml` |

## Contributing

Contributions are welcome, and a coding agent is a good way to make one:

- Point the agent at [`AGENTS.md`](AGENTS.md): the rules, the repository map and the commands to test a change.
- A pull request states what it changes and the command and result that show it works, at the level it was checked
  (one node, a pool, an SDK version).
- For a larger change, open an issue first.

<!-- Community links (Discord, Slack, Discussions) go here once a channel exists. -->
Questions and bug reports go to [GitHub issues](https://github.com/andylizf/open-daytona/issues).

## Citation

If you use open-daytona in your research, please cite it ([CITATION.cff](CITATION.cff)):

```bibtex
@software{li2026opendaytona,
  author = {Li, Zhifei},
  title  = {open-daytona: Agent Sandboxes on the Slurm Cluster You Already Have},
  year   = {2026},
  url    = {https://github.com/andylizf/open-daytona}
}
```

## License

Apache-2.0 ([LICENSE](LICENSE)). gVisor, also Apache-2.0, is not in the source tree. `sbxd/install_runsc.sh` fetches
`runsc` from this repository's release, built from gVisor's source plus `patches/devpts-isig-pending-line.patch`, and
checks it against a SHA-256 pinned in the script. With `--upstream` it fetches gVisor's own release and checks its
published SHA-512.

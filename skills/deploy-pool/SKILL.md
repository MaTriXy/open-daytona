---
name: deploy-pool
description: Install open-daytona on a Slurm cluster, start pilot jobs and a gateway, and confirm a sandbox runs through the gateway. Use when asked to deploy, set up, start, grow or shrink an open-daytona sandbox pool, or to try open-daytona on one Linux machine first. Not for connecting a harness or SDK to a running pool; use `connect-sdk`.
---

# Deploy an open-daytona pool

Turn ordinary Slurm jobs into a sandbox pool and put one gateway in front of it. Needs no root, no Docker and no
admin action beyond unprivileged user namespaces being enabled on the compute nodes.

## Scope

- **Reads**: `slurm/`, `sbxd/install_runsc.sh`, `slurm/open-daytona.env.example`, [`docs/relay.md`](../../docs/relay.md).
- **Writes**: `$SBX_HOME/open-daytona.env`, `$SBX_HOME/bin/` (runsc), `~/.config/open-daytona/token`; the pilots write
  `$SBX_HOME/registry/` and `$SBX_HOME/logs/`.
- **Never changes**: the code under `sbxd/`, `gateway/`, `slurm/`. A cluster that seems to need a code change is
  reported with the evidence, not patched in place.
- **Outside the repository**: submits Slurm jobs that hold CPU nodes until their walltime, and starts a gateway
  process. Confirm the partition, the total cores and the walltime with the person before submitting.

## Inputs

- Where to check the repository out: a directory the login node and the compute nodes both see (`SBX_HOME`).
- The partition, the total cores wanted, and the walltime.
- Where the gateway runs, and whether the training jobs can reach it. Ask; do not guess host names.
- Never ask for the token in the conversation; it is generated on the cluster and stays in its file.

## Steps

### 1. Check the nodes

On a compute node (through `srun -p <partition> -c 2 --pty bash` or `srun ... bash -c '...'`):

```bash
unshare -Ur true && echo userns-ok
uname -m; python3 -V; for c in curl bzip2 tar lz4; do command -v $c || echo "missing $c"; done
df -h /tmp                                             # node-local scratch, tens of GB free
```

**Check**: `userns-ok` prints, Python is 3.9 or newer, the architecture is x86_64 or aarch64. If `unshare -Ur`
fails, stop: the cluster's administrator has to enable unprivileged user namespaces (on Ubuntu 23.10 and later,
`kernel.apparmor_restrict_unprivileged_userns=0`). Say so and quote the error.

### 2. Install

On the login node, in `SBX_HOME`:

```bash
git clone https://github.com/andylizf/open-daytona.git "$SBX_HOME" && cd "$SBX_HOME"
bash sbxd/install_runsc.sh
mkdir -p ~/.config/open-daytona
[ -f ~/.config/open-daytona/token ] || (umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > ~/.config/open-daytona/token)
cp slurm/open-daytona.env.example open-daytona.env
```

On aarch64, `install_runsc.sh` needs `BUSYBOX_PATH` (see its header).

**Check**: `bin/runsc --version` prints a version.

### 3. Configure

Edit `open-daytona.env` and set only what differs from the defaults in `slurm/common.sh`: `SBX_SCRATCH` (node-local
disk), `SBX_PARTITION`, `SBX_TIME`, `SBX_NODE_NET` (a regex for the node address the gateway can reach),
`SBX_PORT_RANGE`, and `SBX_SHARED_CACHE` (a shared directory, so each image is built once per pool).

**Check**: `bash -c '. slurm/common.sh; env | grep ^SBX_'` shows the values you meant.

### 4. Start pilots

```bash
slurm/plan_pilots.sh <partition> <total cores>         # prints words like 0:64:128 1:64:128
slurm/start_pilots.sh <the words it printed>
```

Each pilot starts one daemon on its node and writes `$SBX_HOME/registry/<job>.json`.

**Check**: `squeue -u $USER -n open-daytona-0` shows the job running, its registry file exists, and
`$SBX_HOME/logs/pilot-<job>.out` has no error. A pilot that exits at once logs why (for example too little free
scratch).

### 5. Start the gateway

Where the training jobs can reach it and where it can read the registry:

```bash
python3 -I gateway/gateway.py --bind <address> --port 8790 --registry-dir "$SBX_HOME/registry" --log "$SBX_HOME/logs/gateway.log" &
```

If the gateway's host cannot connect to the compute nodes (training on another cluster), set up the relay in
[`docs/relay.md`](../../docs/relay.md) instead of `--registry-dir`, and pass `--public-url` when clients reach the
gateway under another address. Keep the gateway on a network you trust: the token travels in plain HTTP.

**Check**:

```bash
curl -s -H "Authorization: Bearer $(cat ~/.config/open-daytona/token)" http://<address>:8790/v1/health
```

lists every pilot as a live node, and `admission.capacity` is about the pilots' cores divided by 0.8. With
`--platform auto` in `SBX_DAEMON_ARGS`, each node's `platform_resolved` says whether its CPU sandboxes got kvm or fell back
to systrap, and `platform_fallback` says why.

### 6. Run one sandbox through it

```bash
SBX_URL=http://<address>:8790 python3 tests/smoke.py
```

**Check**: it exits 0. This creates real sandboxes, checks limits and outbound network, and deletes them.

## Stopping and changing a pool

- Stop pilots: `slurm/stop_pilots.sh <job>...` (packs each pilot's logs and records, then cancels it).
- Load new daemon code without losing sandboxes: `slurm/reload_daemon.sh <job>`.
- Prebuild a task list's images on every node: `POST /v1/prebuild` (docs/api.md).

## Returns

The gateway URL, the pilot job ids with their nodes and cores, the admission capacity from `/v1/health`, the smoke
test's result, and the commands that were run. Never the token.

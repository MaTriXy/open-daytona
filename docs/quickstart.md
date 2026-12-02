# Quickstart: one node

## Requirements

- Linux on x86_64 or aarch64, with unprivileged user namespaces enabled (`unshare -Ur true` must work; on Ubuntu
  23.10 and later an administrator has to set `kernel.apparmor_restrict_unprivileged_userns=0`).
- Python 3.9 or newer, standard library only (3.11 or newer recommended for the daemon at hundreds of sandboxes per
  node); `curl`, `bzip2`, `tar`; `lz4` for the shared image cache.
- Tens of GB of node-local disk for images and sandbox layers.
- For the pool: Slurm, and a filesystem shared by the login node and the compute nodes.

## One node

With pip (Linux x86_64):

```bash
pip install open-daytona
open-daytona up        # prints export DAYTONA_API_URL=... and DAYTONA_API_KEY=...
eval "$(open-daytona env)"
open-daytona status
open-daytona down
```

What `open-daytona up` does, in order:

1. If a pool from the same state directory runs, prints its export lines and stops there.
2. Checks for Linux x86_64 and `unshare`, and that `unshare -Ur true` works.
3. Works out the memory and the GPUs. `--mem-gb auto` (the default) is the smallest of the process's cgroup limit,
   `SLURM_MEM_PER_NODE` and the machine's RAM, less 10% (at least 2 GB); the daemon holds back 5% of that (1 to 8 GB)
   for itself. `--gpus auto` takes the `/dev/nvidia<N>` it can open, narrowed to those `CUDA_VISIBLE_DEVICES` (else
   `SLURM_STEP_GPUS` or `SLURM_JOB_GPUS`) names, mapped through nvidia-smi's index and UUID; `--gpus N` takes the
   first N of those, `--gpus none` none.
4. Uses the runsc (the pinned patched release, with its `gvisor-bin/` helpers) and the static busybox bundled in the
   package, under `open_daytona/_bin/`: on Linux x86_64 pip installs the wheel that carries them
   (`py3-none-manylinux2014_x86_64`), so `up` downloads nothing and starts on a node without internet once the package is installed
   (images then come from `--shared-cache`). Without them (the `py3-none-any` wheel or the sdist), it installs runsc and busybox into `<state>/bin`
   on the first run with `sbxd/install_runsc.sh` (checked by sha256; needs `curl`, `sha256sum` and `tar`).
   `scripts/build_wheels.sh` builds both wheels; `NOTICE` lists the bundled programs, their licenses and where
   busybox's source is (in the wheel, `_bin/source/`).
5. With GPUs, checks that the host driver is one `runsc nvproxy list-supported-drivers` lists.
6. Creates the token, `<state>/token` (mode 600), unless it exists.
7. Starts sbxd on 127.0.0.1:`port+1` and the gateway on 127.0.0.1:`port` (default 8790), in the background, with
   `python -I` from the package's copy of `sbxd/` and `gateway/`; logs in `<state>/logs/`, ports and pids in
   `<state>/pool.json`.
8. Waits until the gateway's `/v1/health` lists the daemon (`--wait`, default 120 s; on a timeout it stops both and
   names the logs), then prints the two export lines.

The state directory is `~/.local/share/open-daytona` unless `--state-dir` or `OPEN_DAYTONA_STATE` says otherwise; it
also holds the images (`images/`) and sandboxes (`job/`), so put it on node-local disk. `--shared-cache <dir>` passes
a shared image cache to the daemon (nodes without internet take their base images from it). `down` sends the gateway
and the daemon SIGTERM (the daemon gives running commands up to 120 s), then kills what is left of the pool's
sandboxes. `tests/cli_e2e.sh` checks all of this on a Linux machine.

From a checkout, by hand:

```bash
git clone https://github.com/andylizf/open-daytona.git && cd open-daytona
bash sbxd/install_runsc.sh          # gVisor runsc (patched on x86_64, see docs/known-gaps.md) + a static busybox, into ./bin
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

Or with the unmodified Daytona SDK, as in the recording in the [README](../README.md):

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

---
name: connect-sdk
description: Point code that uses the official daytona Python SDK, Harbor's Daytona environment, or an asyncio RL harness at a running open-daytona pool, and confirm it with the SDK test. Use when asked to connect, switch or migrate a harness, eval or training job from Daytona to open-daytona, or to check whether a Daytona call works here. Not for starting a pool; use `deploy-pool`.
---

# Connect a harness to an open-daytona pool

Make existing sandbox code run against the pool, changing configuration rather than code where the SDK allows it.

## Scope

- **Reads**: [`docs/daytona-compat.md`](../../docs/daytona-compat.md) (every supported call, by SDK version),
  [`docs/api.md`](../../docs/api.md), `examples/rl_adapter.py`, and the harness's own sandbox code.
- **Writes**: nothing in this repository. In the harness: environment variables, and code only where a call it makes
  is unsupported here.
- **Outside the repository**: creates and deletes sandboxes on the pool.

## Inputs

- The gateway URL (from `deploy-pool`, or ask), and the path of the pool's token file.
- The harness: its repository, and which SDK version it installs (`pip show daytona`).

## Steps

### 1. Find which protocol the harness speaks

`pip show daytona` in the harness's environment: 0.x (Harbor pins `daytona>=0.210,<1`) or 2.x (a plain
`pip install daytona`). Search its code for the Daytona calls it makes (`AsyncDaytona`, `Daytona(`, `.process.`,
`.fs.`, `create_session`, `v2.`).

**Check**: every call found is listed in `docs/daytona-compat.md`. List the ones that are not, with file and line:
they answer HTTP 501 here (snapshots, volumes, preview links, PTY sessions, ...). Stop and report them if the
harness cannot run without them. Images with local files (a Dockerfile with COPY sources) and GPUs work with SDK 0.x;
over plain http the client must import `client/daytona_s3_http.py` first (step 2).

**Harbor**: use `client/harbor_env.py` in place of `-e daytona` (`docs/daytona-compat.md`, "Harbor"). It imports that
module and also runs a task whose `docker-compose.yaml` only sizes `/dev/shm` and reserves NVIDIA GPUs as a direct
sandbox. Harbor 0.25.0 installs the newest `daytona` (2.x), which Harbor's Daytona environment cannot import: pin
`daytona<1`.

### 2. Point it at the gateway

```bash
export DAYTONA_API_KEY=$(cat <token file>)
export DAYTONA_API_URL=http://<gateway>:8790/api           # SDK 0.x
export DAYTONA_V2_API_URL=http://<gateway>:8790/api/v2     # SDK 2.x
```

If the harness builds a `DaytonaConfig` itself, pass the same URL and key there. When clients reach the gateway
through a proxy or tunnel, the gateway needs `--public-url` set to the address they use.

### 3. Run the SDK test with the harness's SDK version

In the harness's environment, from this repository:

```bash
python tests/daytona_sdk_test.py
```

**Check**: every line says PASS and it exits 0 (22 checks for 0.x, 20 for 2.x at the tested versions 0.234.0 and
2.3.0). Another SDK version may differ; report its exact version and any FAIL line in full.

### 4. Run the harness on a few tasks

Run 2–3 tasks end to end and compare their grades with the same tasks on the harness's previous backend, if the
person has those results.

- Creates can wait in the gateway's admission queue when the pool is full. Raise the SDK's create `timeout` (0.x
  defaults to 60 s); 2.x shows the sandbox as `queued` until it starts.
- `cpu` is a floor of pinned cores, not a quota, and the memory limit is polled
  ([docs/semantics.md](../../docs/semantics.md)): a timing-sensitive grade that differs is reported, not tuned away.

### Without the Daytona SDK

An asyncio harness can use `examples/rl_adapter.py` (`PoolSandbox`: `exec`, `write_file`, `read_file`, retries,
heartbeat, delete on exit) with `SBX_URL=http://<gateway>:8790` and `SBX_TOKEN_FILE=<token file>`; other code can use
`client/sbxclient.py` or the HTTP API directly.

## Returns

The SDK version and protocol, the environment variables set, the SDK test's PASS/FAIL count, the unsupported calls
found (file and line), and the task grades compared, if any.

#!/bin/bash
# Pilot job: one sbxd daemon on this node, listening on the node's address (token required), registered in
# $SBX_HOME/registry/<job>.json, where the gateway (--registry-dir) or the optional relay (relay/relayd.py) finds it.
# Submitted by start_pilots.sh as `sbatch ... pilot.sh <slot>`; the slot matters only for the relay (its port offset).
#   node-local state: $SBX_SCRATCH/{images/,job-<jobid>/}   logs: $SBX_HOME/logs/{pilot,sbxd}-<jobid>.*
# The daemon is restarted if it dies (it re-adopts the sandboxes still running).
# A test pilot outside the pool: SBX_NOREGISTER=1 keeps it out of the registry (the gateway never sees it);
# SBX_DAEMON_ARGS adds sbxd flags.
# On exit (scancel, walltime; a node failure aside) every sandbox of this job is killed, its node-local traces are
# packed to SBX_TRACE_DIR (copy_traces.sh), and its job dir removed.
set -u
: "${SBX_HOME:?SBX_HOME must be exported by start_pilots.sh}"
. "$SBX_HOME/slurm/common.sh"
SLOT=${1:-0}
JOB=${SLURM_JOB_ID:?}
BASE=$SBX_SCRATCH
JOBD=$BASE/job-$JOB
CODE=$JOBD/code
RUNSC=$JOBD/runsc
MEM_GB=$(( ${SLURM_MEM_PER_NODE:?submit with --mem} / 1024 ))
ts() { date -u +%FT%TZ; }
log() { echo "[$(ts)] $*"; }

mkdir -p "$JOBD" "$BASE/images" "$SBX_LOGS"
chmod 700 "$BASE" 2>/dev/null
log "pilot start job=$JOB slot=$SLOT node=$(hostname -s) cpus=$(nproc) mem_gb=$MEM_GB"
# a node whose scratch cannot hold the images and sandbox layers takes no work (one such node once failed every image
# import and build and refused hundreds of creates)
free_gb=$(df -P -BG "$BASE" | awk 'NR==2 {gsub("G","",$4); print $4}')
if [ "${free_gb:-0}" -lt "$SBX_MIN_SCRATCH_GB" ]; then
  log "only ${free_gb}G free on $BASE (< ${SBX_MIN_SCRATCH_GB}G): not starting"
  rm -rf "$JOBD"; exit 0
fi

# job dirs left by our pilots that are no longer running on this node (killed hard): remove them
running=$(squeue -h -u "$USER" -o %i 2>/dev/null | tr '\n' ' ')
if [ -n "$running" ]; then
  for d in "$BASE"/job-*; do
    [ -d "$d" ] || continue
    j=${d##*/job-}
    case " $running " in *" $j "*) ;; *) log "removing stale $d"; chmod -R u+rwX "$d" 2>/dev/null; rm -rf "$d";; esac
  done
fi

# pinned copy of the code and runsc for this job: edits on the shared filesystem never reach a running pilot
mkdir -p "$CODE"
cp "$SBX_HOME"/sbxd/*.py "$CODE"/   # every module: sbxd.py starts egressproxy.py, netproxy.py and memenforce.py from here
RUNSC_DIR=${SBX_RUNSC_DIR:-$SBX_HOME/bin}    # GPU pilots: a runsc whose nvproxy supports the node's driver
cp "$RUNSC_DIR"/runsc "$RUNSC"
cp -r "$RUNSC_DIR"/gvisor-bin "$JOBD"/      # runsc execs its sentry and netgofer from gvisor-bin/ beside it
cp -r "$SBX_HOME"/bin/tools "$JOBD"/        # static busybox for the image builder (copy, tar inside the build sandbox)
log "code sha256: $(cat "$CODE"/*.py | sha256sum | cut -c1-16) runsc $(sha256sum "$RUNSC" | cut -c1-16)"

NODE_IP=$(ip -4 -o addr show | awk -v NET="$SBX_NODE_NET" '$2!="lo" {split($4,a,"/"); if (a[1] ~ NET) {print a[1]; exit}}')
[ -n "$NODE_IP" ] || { log "no IPv4 address matches SBX_NODE_NET=$SBX_NODE_NET"; rm -rf "$JOBD"; exit 1; }
# a free port in SBX_PORT_RANGE (keep it inside what the gateway or relay host may reach through the firewall)
DPORT=$(python3 -I -c '
import random, socket, sys
lo, hi = map(int, sys.argv[2].split("-"))
for _ in range(200):
    p = random.randint(lo, hi); s = socket.socket()
    try:
        s.bind((sys.argv[1], p)); print(p); break
    except OSError:
        pass
    finally:
        s.close()' "$NODE_IP" "$SBX_PORT_RANGE")
echo "$DPORT" > "$JOBD/daemon.port"
PY=${SBX_PYTHON:-python3}

cleanup() {
  log "pilot exit: stopping the daemon, removing sandboxes and the registry entry"
  rm -f "$REG"
  kill "$TRACE_LOOP" 2>/dev/null
  kill "$DAEMON_LOOP" 2>/dev/null; pkill -P "$DAEMON_LOOP" 2>/dev/null
  # every runsc process of this job carries --root=$JOBD/...; they are this job's, kill them by that match
  for pid in $(pgrep -u "$(id -u)" -f -- "--root=$JOBD/" 2>/dev/null); do kill -9 "$pid" 2>/dev/null; done
  sleep 1
  # the traces first (bounded: Slurm kills the job ~30 s after TERM); a planned stop has already run copy_traces.sh
  timeout 20 bash "$SBX_HOME"/slurm/copy_traces.sh "$JOB" "" final 2>&1 | while read -r l; do log "$l"; done
  chmod -R u+rwX "$JOBD" 2>/dev/null; rm -rf "$JOBD"
  log "pilot exit done"
  exit 0
}
trap cleanup TERM INT
# traces never wait for the stop: packed every SBX_TRACE_EVERY s (default 600) and when Slurm warns of the walltime
# (start_pilots.sh submits with --signal=B:USR1@300)
trap 'log "walltime warning: packing traces"; timeout 120 bash "$SBX_HOME"/slurm/copy_traces.sh "$JOB" 2>&1 | while read -r l; do log "$l"; done' USR1
(
  while sleep "${SBX_TRACE_EVERY:-600}"; do
    timeout 300 bash "$SBX_HOME"/slurm/copy_traces.sh "$JOB" 2>&1 | while read -r l; do log "$l"; done
  done
) &
TRACE_LOOP=$!

(
  while :; do
    log "daemon start port=$DPORT"
    # shellcheck disable=SC2086
    SBX_PYTHON=$SBX_PYTHON "$PY" -I "$CODE/sbxd.py" --bind "$NODE_IP" --port "$DPORT" --job-dir "$JOBD" \
      --images-dir "$BASE/images" --runsc "$RUNSC" --tools-dir "$JOBD/tools" --token-file "$SBX_TOKEN_FILE" \
      --mem-gb "$MEM_GB" --shared-cache "$SBX_SHARED_CACHE" --shared-cache-cap-gb "$SBX_SHARED_CAP_GB" \
      --prebuild "${SBX_PREBUILD:-}" --log "$SBX_LOGS/sbxd-$JOB.log" $SBX_DAEMON_ARGS >> "$SBX_LOGS/sbxd-$JOB.stderr" 2>&1
    log "daemon exited rc=$?; restarting in 5 s"
    sleep 5
  done
) &
DAEMON_LOOP=$!

REG=$SBX_REGISTRY/$JOB.json
mkdir -p "$SBX_REGISTRY"
if [ -n "${SBX_NOREGISTER:-}" ]; then
  log "not registered (SBX_NOREGISTER): daemon at $NODE_IP:$DPORT"
  while kill -0 "$DAEMON_LOOP" 2>/dev/null; do sleep 60 & wait $!; done
  exit 0
fi
register() {
  printf '{"job": "%s", "node": "%s", "ip": "%s", "port": %s, "slot": %s, "started": "%s"}\n' \
    "$JOB" "$(hostname -s)" "$NODE_IP" "$DPORT" "$SLOT" "$(ts)" > "$REG.tmp" && mv "$REG.tmp" "$REG"
  log "registered $REG ip=$NODE_IP port=$DPORT"
}
register
# re-register every minute if the entry went missing; `sleep & wait` keeps the TERM trap immediate
while kill -0 "$DAEMON_LOOP" 2>/dev/null; do
  sleep 60 & wait $!
  [ -f "$REG" ] || register
done

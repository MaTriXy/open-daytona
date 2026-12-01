#!/bin/bash
# Submit sandbox pool pilot jobs (run on a login node). Each argument is slot:cores:mem_gb[:partition[:time]], e.g.
#   start_pilots.sh 0:64:256 1:64:256
# plan_pilots.sh prints such words from what a partition has free now. The slot is the pilot's relay port offset
# (relay/relayd.py); without the relay it only names the job ($SBX_JOB_NAME-<slot>). Do not reuse the slot of a running
# pilot. partition and time, when given, replace SBX_PARTITION and SBX_TIME for that pilot; SBX_EXCLUDE_ADD (a node list,
# not read from the config) is excluded on top of SBX_EXCLUDE (slurm/autoscale.py uses both).
# Config: open-daytona.env (SBX_PARTITION, SBX_TIME, SBX_EXCLUDE, ...). SBX_PREBUILD=<jsonl of task rows, or a directory
# of specs, readable on the nodes> makes each pilot prebuild those images before it takes creates.
# GPU pilots: SBX_GRES=gpu:2 (or gpu:<type>:2) asks each pilot for GPUs, which its daemon hands to GPU sandboxes; with
# SBX_RUNSC_DIR=<dir holding runsc and gvisor-bin> when the default runsc's nvproxy lacks the nodes' driver (docs/slurm.md).
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
[ $# -gt 0 ] || { sed -n '2,8p' "$0" >&2; exit 2; }
[ -x "$SBX_HOME/bin/runsc" ] || { echo "no $SBX_HOME/bin/runsc: run sbxd/install_runsc.sh first" >&2; exit 2; }
[ -r "$SBX_TOKEN_FILE" ] || { echo "no token at $SBX_TOKEN_FILE (see open-daytona.env.example)" >&2; exit 2; }
mkdir -p "$SBX_LOGS"
for s in "$@"; do
  IFS=: read -r slot cores mem part time <<< "$s"
  [ "$slot" -ge 0 ] && [ "$slot" -lt "$SBX_MAX_SLOTS" ] || { echo "slot $slot outside 0-$((SBX_MAX_SLOTS - 1))" >&2; exit 2; }
  part=${part:-$SBX_PARTITION} time=${time:-$SBX_TIME}
  excl=$SBX_EXCLUDE${SBX_EXCLUDE_ADD:+${SBX_EXCLUDE:+,}$SBX_EXCLUDE_ADD}
  sbatch --parsable --export=ALL,SBX_HOME="$SBX_HOME",SBX_PREBUILD="${SBX_PREBUILD:-}" -J "$SBX_JOB_NAME-$slot" \
    -c "$cores" --mem="${mem}G" -t "$time" ${part:+-p "$part"} ${SBX_GRES:+--gres="$SBX_GRES"} \
    ${excl:+--exclude="$excl"} -N 1 --signal=B:USR1@300 \
    -o "$SBX_LOGS/pilot-%j.out" "$SBX_HOME/slurm/pilot.sh" "$slot"
done

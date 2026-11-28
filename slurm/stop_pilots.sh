#!/bin/bash
# Planned stop of pilots (run on a login node): for each running job, first pack its node-local traces
# (copy_traces.sh, inside the job with srun --overlap), then scancel it. The pilot's exit trap packs again as a backstop.
# usage: stop_pilots.sh <job>...
set -u
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
for J in "$@"; do
  st=$(squeue -h -j "$J" -o %T 2>/dev/null)
  if [ "$st" = RUNNING ]; then
    timeout 120 srun --jobid="$J" --overlap -n1 bash "$SBX_HOME/slurm/copy_traces.sh" "$J" || echo "job $J: trace copy failed" >&2
  fi
  scancel "$J" && echo "job $J ($st): cancelled"
done

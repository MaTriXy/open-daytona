#!/bin/bash
# Set the per-sandbox memory limit of running pilots without restarting them (run on a login node): writes
# <job dir>/mem_limit, which memenforce.py reads every 5 s. "off" disables the limit (memory is still measured); a
# number scales each sandbox's declared memory. usage: set_mem_limit.sh <off|factor> <job id>...
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
V=$1; shift
for J in "$@"; do
  srun --jobid="$J" --overlap -n1 bash -c 'echo "$1" > "$2/job-$3/mem_limit" && echo "job $3 mem_limit=$(cat "$2/job-$3/mem_limit")"' \
    _ "$V" "$SBX_SCRATCH" "$J"
done

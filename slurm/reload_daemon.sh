#!/bin/bash
# Load the current $SBX_HOME/sbxd/*.py into a running pilot without ending it (run on a login node): replaces the
# job's pinned code copy, then stops its sbxd; the pilot's loop restarts sbxd in 5 s and the new daemon re-adopts
# every sandbox still running. The old daemon drains first (--drain-secs, default 120 s): new creates and commands get
# a retryable 503, running commands get time to finish; a command still running at the deadline is lost.
# Prefer this to restarting pilots: a cancelled pilot gives up its node, and the replacement may wait in the queue.
# usage: reload_daemon.sh <pilot job id>
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
JOB=$1
srun --jobid="$JOB" --overlap -n1 bash -c '
  set -eu; J=$1/job-$2; H=$3
  cp "$H"/sbxd/sbxd.py "$H"/sbxd/builder.py "$H"/sbxd/netproxy.py "$H"/sbxd/memenforce.py "$J/code/"
  echo "code sha256: $(cat "$J"/code/*.py | sha256sum | cut -c1-16)"
  pids=$(pgrep -u "$(id -u)" -f -- "$J/code/sbxd.py" || true)
  echo "stopping sbxd pid(s): $pids"; [ -n "$pids" ] && kill $pids
  echo "[$(date -u +%FT%TZ)] reload_daemon.sh: code replaced, sbxd stopped for restart" >> "$4/pilot-$2.out"' \
  _ "$SBX_SCRATCH" "$JOB" "$SBX_HOME" "$SBX_LOGS"

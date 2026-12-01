#!/bin/bash
# Load the current $SBX_HOME/sbxd/*.py into a running pilot without ending it (run on a login node): replaces the
# job's pinned code copy, then stops its sbxd; the pilot's loop restarts sbxd in 5 s and the new daemon re-adopts
# every sandbox still running. The old daemon drains first (--drain-secs, default 120 s): new creates and commands get
# a retryable 503, running commands get time to finish; a command still running at the deadline is lost.
# Prefer this to restarting pilots: a cancelled pilot gives up its node, and the replacement may wait in the queue.
# The new code goes into a new directory (each file mode 600, whatever its source's mode: a read-only pin used to make
# the job's files read-only and the next reload's copy fail), which then replaces the job's code directory whole, so
# a module the new code no longer has does not stay behind. Anything failing before that swap changes nothing, leaves
# sbxd running and exits non-zero.
# usage: reload_daemon.sh <pilot job id>
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
JOB=$1
srun --jobid="$JOB" --overlap -n1 bash -c '
  set -eu; J=$1/job-$2; H=$3
  fail() { echo "reload_daemon.sh: $* (nothing changed, sbxd left running)" >&2; exit 1; }
  [ -d "$J/code" ] || fail "no $J/code on $(hostname -s)"
  [ -r "$H/sbxd/sbxd.py" ] || fail "cannot read $H/sbxd/sbxd.py"
  N=$J/code.new.$$
  rm -rf "$N"; mkdir "$N" || fail "cannot create $N"
  install -m 600 "$H"/sbxd/*.py "$N/" || { rm -rf "$N"; fail "cannot copy $H/sbxd/*.py"; }
  sum=$(cat "$N"/*.py | sha256sum | cut -c1-16)
  O=$J/code.old.$$
  mv "$J/code" "$O" || { rm -rf "$N"; fail "cannot move $J/code aside"; }
  mv "$N" "$J/code" || { mv "$O" "$J/code"; rm -rf "$N"; fail "cannot move $N into place"; }
  chmod -R u+w "$O" 2>/dev/null; rm -rf "$O"
  echo "code sha256: $sum"
  pids=$(pgrep -u "$(id -u)" -f -- "$J/code/sbxd.py" || true)
  echo "stopping sbxd pid(s): $pids"; [ -n "$pids" ] && kill $pids
  echo "[$(date -u +%FT%TZ)] reload_daemon.sh: code replaced, sbxd stopped for restart" >> "$4/pilot-$2.out"' \
  _ "$SBX_SCRATCH" "$JOB" "$SBX_HOME" "$SBX_LOGS"

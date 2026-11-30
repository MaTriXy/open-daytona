#!/bin/bash
# Pack a pilot job's node-local traces into one tarball on shared storage, before the job dir (and, on some
# partitions, the node's scratch) goes away. Run on the pilot's node: from pilot.sh's exit trap, or as
# `srun --jobid=<job> --overlap -n1 bash copy_traces.sh <job>` before a planned stop (stop_pilots.sh does this).
#   kept: samples.jsonl (memory and CPU per sandbox every 30 s), sandbox-stats.jsonl (each sandbox at deletion),
#   memenforce.jsonl (memory-limit kills), the mem_limit/runsc_debug control files, daemon.port, every sandbox dir's
#   small files (meta.json, runsc-run.out, netproxy.err, hosts, runsc-panic.log, runsc-*.log debug logs), ended/<id>/
#   (the panic log and run output of each sandbox that died or panicked, kept past its deletion), and each cached
#   image's meta.json, owners.json and build logs. Not kept: sandbox filesystems (upper/, bundle/), runsc state
#   sockets, code and binaries. The daemon's own log is already on shared storage: $SBX_HOME/logs/sbxd-<job>.log.
# The exit trap's pack (third argument `final`) is named job-<job>-final-<host>-<ts>.tar.gz, and only after that tarball
# is complete is job-<job>.final written beside it, holding its file name, so a scheduler collecting traces can tell the
# final pack from a periodic one that landed late.
# usage: copy_traces.sh <job> [dest dir, default $SBX_TRACE_DIR] [final]
set -u
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
JOB=$1; DEST=${2:-$SBX_TRACE_DIR}; FINAL=${3:-}
[ -n "$DEST" ] || DEST=$SBX_TRACE_DIR
BASE=$SBX_SCRATCH; JOBD=$BASE/job-$JOB
[ -d "$JOBD" ] || { echo "traces: no $JOBD on $(hostname -s)" >&2; exit 1; }
mkdir -p "$DEST" || exit 1
out=$DEST/job-$JOB-${FINAL:+final-}$(hostname -s)-$(date -u +%Y%m%dT%H%M%SZ).tar.gz
list=$(mktemp)
( cd "$BASE" && {
    find "job-$JOB" -maxdepth 1 -type f ! -name runsc
    find "job-$JOB/sbx" -mindepth 2 -maxdepth 2 -type f -size -64M 2>/dev/null
    find "job-$JOB/ended" -mindepth 2 -maxdepth 2 -type f -size -64M 2>/dev/null
    find images -mindepth 2 -maxdepth 2 -type f \( -name meta.json -o -name owners.json -o -name 'build.log' \) 2>/dev/null
    find images -maxdepth 1 -type f -name '*.log' 2>/dev/null
  } ) > "$list"
tar -C "$BASE" -czf "$out.tmp" -T "$list" 2>/dev/null; rc=$?
rm -f "$list"
if [ -s "$out.tmp" ]; then
  mv "$out.tmp" "$out"
  [ -z "$FINAL" ] || { basename "$out" > "$DEST/job-$JOB.final.tmp" && mv "$DEST/job-$JOB.final.tmp" "$DEST/job-$JOB.final"; }
  echo "traces: $out ($(tar -tzf "$out" | wc -l) files, $(du -h "$out" | cut -f1)) tar_rc=$rc"
else
  rm -f "$out.tmp"; echo "traces: nothing packed (tar_rc=$rc)" >&2; exit 1
fi

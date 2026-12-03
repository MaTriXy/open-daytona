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
# If the tarball cannot be written to the destination (a full shared scratch makes tar fail and leaves an empty or
# partial archive), it goes to SBX_TRACE_FALLBACK instead when that is set (a directory on another filesystem, such as
# the home); tar's own message is printed either way. A file listed but deleted before tar reads it (a sandbox removed
# meanwhile) is skipped, not fatal.
# The exit trap's pack (third argument `final`) is named job-<job>-final-<host>-<ts>.tar.gz, and only after that tarball
# is complete is job-<job>.final written beside it, holding its file name, so a scheduler collecting traces can tell the
# final pack from a periodic one that landed late.
# usage: copy_traces.sh <job> [dest dir, default $SBX_TRACE_DIR] [final]
set -u
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
JOB=$1; DEST=${2:-$SBX_TRACE_DIR}; FINAL=${3:-}
[ -n "$DEST" ] || DEST=$SBX_TRACE_DIR
FALLBACK=$SBX_TRACE_FALLBACK
BASE=$SBX_SCRATCH; JOBD=$BASE/job-$JOB
[ -d "$JOBD" ] || { echo "traces: no $JOBD on $(hostname -s)" >&2; exit 1; }
stamp=${FINAL:+final-}$(hostname -s)-$(date -u +%Y%m%dT%H%M%SZ)
list=$(mktemp)
( cd "$BASE" && {
    find "job-$JOB" -maxdepth 1 -type f ! -name runsc
    find "job-$JOB/sbx" -mindepth 2 -maxdepth 2 -type f -size -64M 2>/dev/null
    find "job-$JOB/ended" -mindepth 2 -maxdepth 2 -type f -size -64M 2>/dev/null
    find images -mindepth 2 -maxdepth 2 -type f \( -name meta.json -o -name owners.json -o -name 'build.log' \) 2>/dev/null
    find images -maxdepth 1 -type f -name '*.log' 2>/dev/null
  } ) > "$list"
pack() {  # pack <dest dir>: 0 with the tarball in $out, or 1 with the reason in $err
  mkdir -p "$1" 2>/dev/null || { err="cannot create $1"; return 1; }
  out=$1/job-$JOB-$stamp.tar.gz
  err=$(tar -C "$BASE" --ignore-failed-read --warning=no-file-removed -czf "$out.tmp" -T "$list" 2>&1); rc=$?
  if [ $rc -le 1 ] && [ -s "$out.tmp" ] && mv "$out.tmp" "$out" 2>/dev/null; then
    [ -z "$FINAL" ] || { basename "$out" > "$1/job-$JOB.final.tmp" && mv "$1/job-$JOB.final.tmp" "$1/job-$JOB.final"; }
    # Each tarball holds every trace file the job has kept so far, so it supersedes this job's earlier periodic ones
    # here; drop them, or a long-lived pilot packing every 10 min fills a small home quota (~1 GB/day per pilot).
    # final- tarballs are kept.
    find "$1" -maxdepth 1 -type f -name "job-$JOB-*.tar.gz" ! -name "job-$JOB-final-*" ! -name "$(basename "$out")" -delete 2>/dev/null
    return 0
  fi
  rm -f "$out.tmp"; err="tar_rc=$rc ${err//$'\n'/ | }"; return 1
}
if pack "$DEST"; then
  echo "traces: $out ($(tar -tzf "$out" | wc -l) files, $(du -h "$out" | cut -f1)) tar_rc=$rc"
elif e1=$err && [ -n "$FALLBACK" ] && pack "$FALLBACK"; then
  echo "traces: $out ($(tar -tzf "$out" | wc -l) files, $(du -h "$out" | cut -f1)) tar_rc=$rc (fallback: $DEST failed: ${e1:0:300})"
else
  echo "traces: nothing packed ($DEST: ${e1:0:300}${FALLBACK:+; $FALLBACK: ${err:0:300}})" >&2; rm -f "$list"; exit 1
fi
rm -f "$list"

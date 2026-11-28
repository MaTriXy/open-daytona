#!/bin/bash
# Pilot shapes for start_pilots.sh from what a partition has free now (run on a login node): nodes with at least
# MIN_CORES idle cores and GB_PER_CORE allocatable memory per idle core, pilots of min(idle, MAX_PER_PILOT) cores at
# GB_PER_CORE GB per core, until the cores reach the target, then SPARE more (a pilot whose node lacks free scratch exits
# on its own: pilot.sh). Bounded by MAX_CORES and MAX_MEM_GB. Prints "slot:cores:mem_gb" words.
# usage: plan_pilots.sh [partition=default] [target cores=256] [spare=1] [max cores=512] [max mem GB=1024]
#   env: MIN_CORES (32), MAX_PER_PILOT (64), GB_PER_CORE (2)
P=${1:-} TARGET=${2:-256} SPARE=${3:-1} MAXC=${4:-512} MAXM=${5:-1024}
MINC=${MIN_CORES:-32} PER=${MAX_PER_PILOT:-64} GPC=${GB_PER_CORE:-2}
for n in $(sinfo -h ${P:+-p "$P"} -N -o "%N" | sort -u); do
  scontrol show node "$n" -o 2>/dev/null
done | awk -v MINC="$MINC" -v PER="$PER" -v GPC="$GPC" '
  { for (i = 1; i <= NF; i++) { split($i, a, "="); v[a[1]] = a[2] }
    st = v["State"]; if (st ~ /DOWN|DRAIN|RESERVED|MAINT/) next
    free = v["CPUTot"] - v["CPUAlloc"]; mem = int((v["RealMemory"] - v["AllocMem"]) / 1024)
    c = free > PER ? PER : free; if (c < MINC) next
    if (mem < GPC * c) c = int(mem / GPC); if (c < MINC) next
    print c }' | sort -rn | awk -v T="$TARGET" -v S="$SPARE" -v MC="$MAXC" -v MM="$MAXM" -v GPC="$GPC" '
  { if (tot >= T) { if (sp >= S) exit; sp++ }
    if (tot + $1 > MC || mem + GPC * $1 > MM) exit
    printf "%d:%d:%d ", slot++, $1, GPC * $1; tot += $1; mem += GPC * $1 }
  END { printf "\n"; printf "# %d pilots, %d cores, %d GB\n", slot, tot, mem > "/dev/stderr" }'

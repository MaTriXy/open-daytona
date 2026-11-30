#!/bin/bash
# Egress-mode test on one Linux box (no root, no Docker): starts one sbxd with --net-mode egress (default allowlist),
# --clean-rootfs, --build-timeout 60, --build-mem-gb 1 and a 0.2 GB image cache, and runs egress_test.py against it, then checks that
# the image cache evicted least recently used images past its cap. Needs what smoke_local.sh needs plus
# `ip` (iproute2) and outbound HTTPS from the box to PyPI.
# usage: tests/egress_local.sh       state and logs go to ./tmp/egress-<pid>/ (removed on success)
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
W=$ROOT/tmp/egress-$$
mkdir -p "$W"
unshare -Ur true || { echo "unprivileged user namespaces are disabled here" >&2; exit 1; }
[ -x "$ROOT/bin/runsc" ] || bash "$ROOT/sbxd/install_runsc.sh"
(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$W/token")
export SBX_TOKEN_FILE=$W/token
DPORT=${SBX_SMOKE_PORT:-18795}
python3 -I "$ROOT/sbxd/sbxd.py" --bind 127.0.0.1 --port "$DPORT" --job-dir "$W/job" --images-dir "$W/images" \
  --runsc "$ROOT/bin/runsc" --token-file "$W/token" --mem-gb 4 --reserve-gb 0.5 --min-free-gb 5 \
  --net-mode egress --clean-rootfs --build-timeout 60 --build-mem-gb 1 --build-cpu 2 --images-cap-gb 0.2 --registry-mirror-first \
  --log "$W/sbxd.log" 2> "$W/sbxd.stderr" &
D=$!
cleanup() { set +e; kill "$D" 2>/dev/null; wait "$D" 2>/dev/null; return 0; }
trap cleanup EXIT
for _ in $(seq 60); do
  curl -sf -H "Authorization: Bearer $(cat "$W/token")" "http://127.0.0.1:$DPORT/v1/health" >/dev/null && break; sleep 1
done
rc=0
SBX_URL=http://127.0.0.1:$DPORT python3 "$ROOT/tests/egress_test.py" || rc=1
echo "== image cache evictions (--images-cap-gb 0.2)"; grep image_gc "$W/sbxd.log" | cut -c1-160
grep -q image_gc "$W/sbxd.log" || { echo "image_cache_cap FAIL: no eviction"; rc=1; }
echo "== egress proxy decisions"; cut -c1-220 "$W/job/egress.jsonl" 2>/dev/null | tail -20
if [ $rc -eq 0 ]; then
  cleanup; chmod -R u+rwX "$W"; rm -rf "$W"; echo "egress_local: passed"
else
  echo "egress_local: FAILED; logs in $W" >&2
fi
exit $rc

#!/bin/bash
# Single-node smoke test on a Linux x86_64 box (no root, no Docker): installs runsc if missing, starts one sbxd on
# 127.0.0.1, then a gateway in front of it, and runs smoke.py against both. Needs: python3 (3.9+), curl, lz4 (only
# for a shared cache), unprivileged user namespaces (`unshare -Ur true` must work).
# usage: tests/smoke_local.sh [--no-net]       state and logs go to ./tmp/smoke-<pid>/ (removed on success)
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
W=$ROOT/tmp/smoke-$$
mkdir -p "$W"
unshare -Ur true || { echo "unprivileged user namespaces are disabled here" >&2; exit 1; }
[ -x "$ROOT/bin/runsc" ] || bash "$ROOT/sbxd/install_runsc.sh"
(umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$W/token")
export SBX_TOKEN_FILE=$W/token
DPORT=${SBX_SMOKE_PORT:-18791}; GPORT=$((DPORT + 1))
python3 -I "$ROOT/sbxd/sbxd.py" --bind 127.0.0.1 --port "$DPORT" --job-dir "$W/job" --images-dir "$W/images" \
  --runsc "$ROOT/bin/runsc" --token-file "$W/token" --mem-gb 8 --reserve-gb 1 --min-free-gb 5 \
  --log "$W/sbxd.log" 2> "$W/sbxd.stderr" &
D=$!
python3 -I "$ROOT/gateway/gateway.py" --bind 127.0.0.1 --port "$GPORT" --token-file "$W/token" \
  --backends "127.0.0.1:$DPORT" --log "$W/gateway.log" 2> "$W/gateway.stderr" &
G=$!
cleanup() { set +e; kill "$G" "$D" 2>/dev/null; wait "$D" 2>/dev/null; return 0; }
trap cleanup EXIT
for _ in $(seq 60); do
  curl -sf -H "Authorization: Bearer $(cat "$W/token")" "http://127.0.0.1:$DPORT/v1/health" >/dev/null && break; sleep 1
done
rc=0
echo "== direct to sbxd"; python3 "$ROOT/tests/smoke.py" --url "http://127.0.0.1:$DPORT" "$@" || rc=1
for _ in $(seq 20); do
  curl -sf -H "Authorization: Bearer $(cat "$W/token")" "http://127.0.0.1:$GPORT/v1/health" | grep -q '"key"' && break; sleep 1
done
echo "== through the gateway"; python3 "$ROOT/tests/smoke.py" --url "http://127.0.0.1:$GPORT" "$@" || rc=1
if [ $rc -eq 0 ]; then
  cleanup; chmod -R u+rwX "$W"; rm -rf "$W"; echo "smoke: passed"
else
  echo "smoke: FAILED; logs in $W" >&2
fi
exit $rc

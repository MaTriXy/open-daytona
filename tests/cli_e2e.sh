#!/bin/bash
# The `open-daytona` command end to end on a Linux x86_64 machine: installs a built wheel into a fresh venv, runs
# `open-daytona up`, checks that `eval "$(open-daytona env)"` and `open-daytona status` work, runs smoke.py through
# the gateway and the Daytona SDK test (sdk 0.x, from the harbor extra) against it, a second `up` (already running),
# then `open-daytona down` and checks that nothing of the pool is left running. With the Linux x86_64 wheel (or a
# PyPI install that picks it), `up` must use the runsc bundled in the package and download nothing.
# usage: tests/cli_e2e.sh <wheel or "open-daytona[harbor]==X"> [--no-net]
#   env: E2E_DIR (venv and state, default ./tmp/cli-e2e-<pid>), E2E_PYTHON (3.10+, default python3), E2E_PORT (8790)
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PKG=$1; shift
W=${E2E_DIR:-$ROOT/tmp/cli-e2e-$$}
PORT=${E2E_PORT:-8790}
mkdir -p "$W"
"${E2E_PYTHON:-python3}" -m venv "$W/venv"
case "$PKG" in *.whl) SPEC="$PKG[harbor]" ;; *) SPEC=$PKG ;; esac
"$W/venv/bin/pip" install -q "$SPEC"
OD="$W/venv/bin/open-daytona"
export OPEN_DAYTONA_STATE=$W/state
rc=0
fail() { echo "FAIL: $*" >&2; rc=1; }
trap '"$OD" down || true' EXIT
t0=$(date +%s)
"$OD" up --port "$PORT" > "$W/up.out" 2> "$W/up.err" || { cat "$W/up.err" "$W/state/logs/"*.stderr >&2 || true; exit 1; }
echo "up took $(( $(date +%s) - t0 )) s"; cat "$W/up.err" "$W/up.out"
if [ -d "$("$W/venv/bin/python" -c 'import open_daytona, os; print(os.path.dirname(open_daytona.__file__))')/_bin" ]; then
  grep -q "runsc bundled with the package" "$W/up.err" || fail "up did not use the bundled runsc"
  [ ! -e "$W/state/bin" ] || fail "up installed runsc into the state directory"
fi
eval "$("$OD" env)"
[ "$DAYTONA_API_URL" = "http://127.0.0.1:$PORT/api" ] || fail "DAYTONA_API_URL=$DAYTONA_API_URL"
[ "$DAYTONA_API_KEY" = "$(cat "$W/state/token")" ] || fail "DAYTONA_API_KEY is not the token"
[ "$(stat -c %a "$W/state/token")" = 600 ] || fail "token mode $(stat -c %a "$W/state/token")"
"$OD" status || fail "status"
SBX_TOKEN_FILE=$W/state/token python3 "$ROOT/tests/smoke.py" --url "http://127.0.0.1:$PORT" "$@" || fail "smoke.py"
"$W/venv/bin/python" "$ROOT/tests/daytona_sdk_test.py" || fail "daytona_sdk_test.py"
"$OD" up --port "$PORT" 2>&1 | grep "already running" > /dev/null || fail "a second up did not see the running pool"
"$OD" down
trap - EXIT
[ ! -e "$W/state/pool.json" ] || fail "pool.json left behind"
# [e]: grep's own command line does not match; `|| true`: no match is the pass (grep exits 1)
left=$({ grep -l -s -- "$W/stat[e]" /proc/[0-9]*/cmdline || true; } | wc -l)
[ "$left" -eq 0 ] || fail "$left process(es) of the pool still running"
"$OD" status > /dev/null && fail "status after down" || true
if [ $rc -eq 0 ]; then
  chmod -R u+rwX "$W"; rm -rf "$W"; echo "cli_e2e: passed"
else
  echo "cli_e2e: FAILED; venv, state and logs in $W" >&2
fi
exit $rc

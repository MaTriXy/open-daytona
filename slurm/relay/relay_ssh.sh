#!/bin/bash
# One reverse tunnel <gateway host>:127.0.0.1:<rport> -> <host>:<port> (a pilot's daemon, reachable from where this
# runs), held until it drops; relayd.py restarts it. See docs/relay.md for when you need this and how to restrict the key.
# Config (open-daytona.env): SBX_RELAY_TARGET (user@gateway-host), optional SBX_RELAY_JUMP (ssh -J hops), SBX_RELAY_KEY,
# SBX_RELAY_KNOWN_HOSTS (the target's host key must already be there: StrictHostKeyChecking=yes).
# BatchMode=yes: ssh never answers a password or keyboard-interactive prompt; a host that asks for one fails instead.
# usage: relay_ssh.sh <rport> <host> <port>
set -u
. "$(cd "$(dirname "$0")/.." && pwd)/common.sh"
RPORT=$1 HOST=$2 PORT=$3
: "${SBX_RELAY_TARGET:?set SBX_RELAY_TARGET=user@gateway-host in open-daytona.env}"
KEY=${SBX_RELAY_KEY:-$HOME/.ssh/id_ed25519_sbxrelay}
KH=${SBX_RELAY_KNOWN_HOSTS:-$HOME/.ssh/known_hosts.sbxrelay}
exec ssh -i "$KEY" -o IdentitiesOnly=yes -o IdentityAgent=none -F /dev/null -o BatchMode=yes \
  -o UserKnownHostsFile="$KH" -o StrictHostKeyChecking=yes -o ControlMaster=no -o ControlPath=none \
  -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
  ${SBX_RELAY_JUMP:+-J "$SBX_RELAY_JUMP"} \
  -N -R "127.0.0.1:$RPORT:$HOST:$PORT" "$SBX_RELAY_TARGET" </dev/null

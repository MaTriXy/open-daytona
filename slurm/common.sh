# Sourced by the scripts in slurm/: loads the site config (SBX_CONFIG, else $SBX_HOME/open-daytona.env) and sets every
# variable's default. See open-daytona.env.example for what each one means.
: "${SBX_HOME:=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SBX_CONFIG=${SBX_CONFIG:-$SBX_HOME/open-daytona.env}
# shellcheck disable=SC1090
[ -f "$SBX_CONFIG" ] && . "$SBX_CONFIG"
: "${SBX_TOKEN_FILE:=$HOME/.config/open-daytona/token}"
: "${SBX_SCRATCH:=/tmp/$USER-open-daytona}"
: "${SBX_MIN_SCRATCH_GB:=60}"
: "${SBX_SHARED_CACHE:=}"
: "${SBX_SHARED_CAP_GB:=150}"
: "${SBX_TRACE_DIR:=$SBX_HOME/traces}"
: "${SBX_TRACE_FALLBACK:=}"
: "${SBX_PARTITION:=}"
: "${SBX_TIME:=1-00:00:00}"
: "${SBX_EXCLUDE:=}"
: "${SBX_NODE_NET:=.}"
: "${SBX_PORT_RANGE:=40000-59999}"
: "${SBX_PYTHON:=}"
: "${SBX_DAEMON_ARGS:=}"
: "${SBX_SET_ID:=}"
: "${SBX_IMAGE_KEY_EXTRA:=}"
: "${SBX_MAX_SLOTS:=16}"
: "${SBX_JOB_NAME:=open-daytona}"
SBX_LOGS=$SBX_HOME/logs
SBX_REGISTRY=$SBX_HOME/registry
export SBX_HOME SBX_CONFIG SBX_TOKEN_FILE SBX_SCRATCH SBX_MIN_SCRATCH_GB SBX_SHARED_CACHE SBX_SHARED_CAP_GB \
  SBX_TRACE_DIR SBX_TRACE_FALLBACK SBX_PARTITION SBX_TIME SBX_EXCLUDE SBX_NODE_NET SBX_PORT_RANGE SBX_PYTHON \
  SBX_DAEMON_ARGS SBX_SET_ID SBX_IMAGE_KEY_EXTRA SBX_MAX_SLOTS SBX_JOB_NAME SBX_LOGS SBX_REGISTRY
# the autoscaler's settings (slurm/autoscale.py reads them from its environment)
for _v in $(compgen -v SBX_AS_); do export "${_v?}"; done; unset _v

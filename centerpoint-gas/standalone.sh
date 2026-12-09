#!/usr/bin/env bash
# Entrypoint for the standalone Docker image (Dockerfile.standalone).
# Equivalent of run.sh for setups without a Supervisor: all settings come
# from environment variables, and core.py points the collector at Home
# Assistant Core's own API using HA_URL/HA_TOKEN.

set -u

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

fail() {
    log "ERROR: $*"
    exit 1
}

# Fail fast on bad config so the problem shows up in `docker logs` right
# away instead of as a traceback on every interval.
missing=()
for var in HA_URL HA_TOKEN CENTERPOINT_USERNAME CENTERPOINT_PASSWORD; do
    [ -n "${!var:-}" ] || missing+=("$var")
done
if [ ${#missing[@]} -gt 0 ]; then
    fail "missing required environment variable(s): ${missing[*]}"
fi

# Same bounds as the add-on's config.yaml schema.
check_int() {
    local name=$1 value=$2 min=$3 max=$4
    [[ "$value" =~ ^[0-9]+$ ]] || fail "$name must be a whole number (got '$value')"
    value=$((10#$value))
    if (( value < min || value > max )); then
        fail "$name must be between $min and $max (got $value)"
    fi
}

RUN_INTERVAL_HOURS="${RUN_INTERVAL_HOURS:-24}"
check_int RUN_INTERVAL_HOURS "$RUN_INTERVAL_HOURS" 1 168
RUN_INTERVAL_HOURS=$((10#$RUN_INTERVAL_HOURS))

if [ -n "${CYCLES_BACK:-}" ]; then
    check_int CYCLES_BACK "$CYCLES_BACK" 1 24
    export CYCLES_BACK=$((10#$CYCLES_BACK))
fi

if ! touch /data/.write-test 2>/dev/null; then
    log "WARNING: /data is not writable; the login session can't be saved, so every run will log in from scratch (and may trigger 2FA)."
else
    rm -f /data/.write-test
fi

log "Starting CenterPoint Energy Gas Usage (standalone)..."
log "Home Assistant: ${HA_URL}"

INTERVAL_SECONDS=$((RUN_INTERVAL_HOURS * 3600))

while true; do
    log "Checking for new billing-history rows..."
    python3 -u /app/core.py || log "ERROR: Run failed, see traceback above. Will retry next interval."
    log "Sleeping for ${RUN_INTERVAL_HOURS}h"
    sleep "${INTERVAL_SECONDS}"
done

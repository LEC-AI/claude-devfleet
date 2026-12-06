#!/bin/bash
# DevFleet watchdog — restart uvicorn if API health check fails.
# Installed via crontab as: * * * * * /path/to/backend/watchdog.sh
# Logs to data/watchdog.log next to this script

set -u
HEALTH_URL="http://localhost:18802/api/config/engine"
DEVFLEET_DIR="${DEVFLEET_DIR:-$(cd "$(dirname "$0")" && pwd)}"
LOG_FILE="${DEVFLEET_DIR}/data/watchdog.log"

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
log() { echo "[$(ts)] $*" >> "$LOG_FILE"; }

# Health probe: 3 attempts, 15s each. A single 3s probe killed running missions
# whenever the shared host was loaded (19 Nov 2026: load 300+, two false restarts).
http_code=000
for _ in 1 2 3; do
    http_code=$(curl -sS -o /dev/null -w "%{http_code}" --max-time 15 "$HEALTH_URL" 2>/dev/null)
    [ "$http_code" = "200" ] && exit 0
    sleep 3
done

if [ "$http_code" = "200" ]; then
    exit 0
fi

# Unhealthy. Check if process exists at all.
running_pid=$(pgrep -f 'uvicorn app:app.*18802' | head -1 || true)

log "UNHEALTHY: http_code=$http_code, pid=${running_pid:-none}. Restarting…"

# Kill any stragglers
if [ -n "${running_pid:-}" ]; then
    pkill -9 -f 'uvicorn app:app.*18802' 2>/dev/null || true
    sleep 2
fi

# Restart with .env loaded
cd "$DEVFLEET_DIR" || { log "ERROR: cannot cd to $DEVFLEET_DIR"; exit 1; }
set -a
# shellcheck disable=SC1091
. ./.env
set +a
nohup .venv/bin/uvicorn app:app --host 0.0.0.0 --port 18802 \
    >> data/service.log 2>&1 &

new_pid=$!
sleep 5

# Verify it came up
http_code=$(curl -sS -o /dev/null -w "%{http_code}" --max-time 5 "$HEALTH_URL" 2>/dev/null || echo "000")
if [ "$http_code" = "200" ]; then
    log "Restarted successfully (pid=$new_pid)"
else
    log "Restart attempted (pid=$new_pid) but health still failing: http_code=$http_code"
fi

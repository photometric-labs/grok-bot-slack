#!/usr/bin/env bash
# Local watchdog: start the Slack Socket Mode relay if it is down, and restart
# it if sockets look stale. Socket Mode does not replay events missed while
# the connection is dead, so the goal is to recover quickly after a box
# freeze or a dropped WebSocket. No tokens are printed.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
LOG="$DIR/relay.log"
WATCH_LOG="$DIR/watch_relay.log"
STAMP="$DIR/watch_relay.restart"
PYTHON="$DIR/venv/bin/python"
RESTART_COOLDOWN=120

ts() { date '+%Y-%m-%d %H:%M:%S'; }

log() { echo "$(ts) $*" >> "$WATCH_LOG"; }

http_up() {
  curl -sS -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/health 2>/dev/null || echo "000"
}

health_ok() {
  local code
  code="$(http_up)"
  [[ "$code" == "200" ]]
}

health_sockets_ok() {
  # HTTP 200 means the process is serving. Body.ok means all sockets are up.
  local body
  body=$(curl -sS -m 3 http://127.0.0.1:8787/health 2>/dev/null || echo "")
  printf '%s' "$body" | grep -q '"ok": true'
}

UNHEALTHY="$DIR/watch_relay.unhealthy"
UNHEALTHY_SECONDS=180

clear_unhealthy() { rm -f "$UNHEALTHY"; }

sockets_unhealthy_too_long() {
  local now first
  now=$(date +%s)
  if [[ ! -f "$UNHEALTHY" ]]; then
    echo "$now" > "$UNHEALTHY"
    return 1
  fi
  first=$(cat "$UNHEALTHY")
  (( now - first >= UNHEALTHY_SECONDS ))
}

recently_restarted() {
  [[ -f "$STAMP" ]] || return 1
  local mtime now
  mtime=$(stat -c %Y "$STAMP")
  now=$(date +%s)
  (( now - mtime < RESTART_COOLDOWN ))
}

needs_stale_restart() {
  [[ -f "$LOG" ]] || return 1
  # If a stale/disconnect line is more recent than a full set of
  # "Starting to receive" recoveries, sockets may still be down.
  "$PYTHON" - "$LOG" << 'PY'
import sys, re, datetime
from pathlib import Path
log = Path(sys.argv[1])
lines = log.read_text(errors="replace").splitlines()
# only last 400 lines, and only the last 5 minutes by timestamp when present
cutoff = datetime.datetime.now() - datetime.timedelta(minutes=5)
pat_ts = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
recent = []
for line in lines[-400:]:
    m = pat_ts.match(line)
    if not m:
        continue
    try:
        dt = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        continue
    if dt >= cutoff:
        recent.append(line)
if not recent:
    sys.exit(1)
last_stale = -1
receives_after = 0
for i, line in enumerate(recent):
    if "seems to be stale" in line or "disconnected for" in line:
        last_stale = i
        receives_after = 0
    elif last_stale >= 0 and "Starting to receive messages from a new connection" in line:
        receives_after += 1
# Stale seen in the window and fewer than 5 recoveries after the last stale burst.
if last_stale >= 0 and receives_after < 5:
    sys.exit(0)
sys.exit(1)
PY
}

start_relay() {
  ./run_relay.sh start
}

restart_relay() {
  if recently_restarted; then
    log "skip restart (cooldown)"
    return 0
  fi
  date +%s > "$STAMP"
  log "restarting relay"
  ./run_relay.sh stop || true
  ./run_relay.sh start
}

if ! ./run_relay.sh status >/dev/null 2>&1; then
  log "not running; starting"
  start_relay
  exit 0
fi

# Give a fresh start time to connect all five sockets before judging health.
if [[ -f "$DIR/relay.pid" ]]; then
  pid=$(cat "$DIR/relay.pid")
  if [[ -r "/proc/$pid" ]]; then
    now=$(date +%s)
    start=$(stat -c %Y "/proc/$pid")
    if (( now - start < 90 )); then
      exit 0
    fi
  fi
fi

# HTTP unreachable (process wedged or not listening) -> restart.
# A 503/ok=false during Socket Mode reconnect is not a crash: wait up to
# UNHEALTHY_SECONDS before restarting, so a box freeze recovery can finish.
code="$(http_up)"
if [[ "$code" == "000" ]]; then
  log "http unreachable; restarting"
  restart_relay
  exit 0
fi

if health_sockets_ok; then
  clear_unhealthy
else
  if sockets_unhealthy_too_long; then
    log "sockets down for ${UNHEALTHY_SECONDS}s+ (http $code); restarting"
    clear_unhealthy
    restart_relay
    exit 0
  fi
  log "sockets not all connected (http $code); waiting to reconnect"
fi

# Stale-log restart is no longer used. The in-process monitor reconnects
# after a stall; a watchdog restart during that window dropped messages.
# healthy or reconnecting: stay quiet
exit 0

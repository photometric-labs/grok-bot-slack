#!/usr/bin/env bash
# Long-running local watchdog. Started by run_relay.sh start.
# Exits if watch_relay.stop is present (run_relay.sh stop).
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
STOP="$DIR/watch_relay.stop"
WATCH_LOG="$DIR/watch_relay.log"
ts() { date '+%Y-%m-%d %H:%M:%S'; }
echo "$(ts) watchdog loop started pid $$" >> "$WATCH_LOG"
while true; do
  sleep 60
  if [[ -f "$STOP" ]]; then
    echo "$(ts) watchdog loop stopping (stop file)" >> "$WATCH_LOG"
    exit 0
  fi
  "$DIR/watch_relay.sh" || true
done

#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
PIDFILE="$DIR/relay.pid"
LOG="$DIR/relay.log"
PYTHON="$DIR/venv/bin/python"
WATCHPID="$DIR/watch_relay.pid"
WATCHSTOP="$DIR/watch_relay.stop"

watch_running() {
  [[ -f "$WATCHPID" ]] && kill -0 "$(cat "$WATCHPID")" 2>/dev/null
}

start_watch() {
  rm -f "$WATCHSTOP"
  if watch_running; then
    return 0
  fi
  nohup "$DIR/watch_relay_loop.sh" >> "$DIR/watch_relay.log" 2>&1 &
  echo $! > "$WATCHPID"
}

stop_watch() {
  touch "$WATCHSTOP"
  if watch_running; then
    kill "$(cat "$WATCHPID")" 2>/dev/null || true
    sleep 0.2
    if watch_running; then
      kill -9 "$(cat "$WATCHPID")" 2>/dev/null || true
    fi
  fi
  rm -f "$WATCHPID"
}

usage() {
  echo "usage: $0 [start|stop|status]"
}

is_running() {
  [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null
}

cmd="${1:-start}"

case "$cmd" in
  stop)
    stop_watch
    if ! is_running; then
      echo "not running"
      rm -f "$PIDFILE"
      exit 0
    fi
    pid="$(cat "$PIDFILE")"
    kill "$pid"
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.2
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$PIDFILE"
    echo "stopped"
    ;;
  status)
    if is_running; then
      echo "running pid $(cat "$PIDFILE")"
    else
      echo "not running"
      if watch_running; then
        echo "watchdog running pid $(cat "$WATCHPID")"
      fi
      exit 1
    fi
    if watch_running; then
      echo "watchdog running pid $(cat "$WATCHPID")"
    else
      echo "watchdog not running"
    fi
    ;;
  start)
    if is_running; then
      echo "already running pid $(cat "$PIDFILE")"
      exit 1
    fi
    if [[ ! -x "$PYTHON" ]]; then
      python3 -m venv "$DIR/venv"
      "$DIR/venv/bin/pip" install -r "$DIR/requirements.txt"
    fi
    if [[ -f "$DIR/.env" ]]; then
      set -a
      # shellcheck disable=SC1091
      source "$DIR/.env"
      set +a
    fi
    nohup "$PYTHON" -u "$DIR/relay.py" >> "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
    echo "started pid $!"
    start_watch
    echo "watchdog pid $(cat "$WATCHPID")"
    ;;
  *)
    usage
    exit 1
    ;;
esac

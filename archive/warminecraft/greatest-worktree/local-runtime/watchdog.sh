#!/usr/bin/env bash
# Watchdog for Wolves Coordinator local runtime: restarts headless clients Agent09-Agent14
# if any are down, and starts agent-loop.py if a CommandCode key is available
# and the loop is not running. Logs to logs/watchdog.log; no chat messages.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
LOGF="$RUN_DIR/logs/watchdog.log"
mkdir -p "$RUN_DIR/logs" "$RUN_DIR/run" "$AW_ROOT" "$AW_STATE_DIR" "$HERE/secrets"
log() { echo "$(date -Is) $*" >>"$LOGF"; }
# Single instance: pid-directory lock (survives inherited file descriptors).
LOCKDIR="$HERE/watchdog.lock.d"
if ! mkdir "$LOCKDIR" 2>/dev/null; then
  oldpid="$(cat "$LOCKDIR/pid" 2>/dev/null || true)"
  if [ -n "$oldpid" ] && kill -0 "$oldpid" 2>/dev/null; then
    echo "watchdog already running (pid $oldpid)" >&2; exit 0
  fi
  rm -rf "$LOCKDIR"
  mkdir "$LOCKDIR" 2>/dev/null || { echo "watchdog already running" >&2; exit 0; }
fi
echo $$ >"$LOCKDIR/pid"
trap 'rm -rf "$LOCKDIR"' EXIT
echo $$ >"$RUN_DIR/watchdog.pid"
log "watchdog started pid $$"
while true; do
  # --- clients ---
  down=""
  for name in $AGENTS_CLIENTS; do
    id="$(printf '%02d' "$((10#${name#Agent}))")"
    pidf="$RUN_DIR/agent$id.pid"; sock="$RUN_DIR/run/agent$id.sock"
    pid="$(cat "$pidf" 2>/dev/null || true)"
    if [ -f "$pidf" ] && [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && [ -S "$sock" ]; then
      screen="$(timeout 8 "$HORIZON_BIN/horizon-ctl" --socket "$sock" state 2>/dev/null | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("screen",""))' 2>/dev/null || true)"
      badf="$RUN_DIR/agent$id.bad"
      if [ "$screen" = "playing" ]; then
        rm -f "$badf"
      elif [ "$screen" = "title" ] || [ "$screen" = "disconnected" ]; then
        n="$(cat "$badf" 2>/dev/null || echo 0)"; n=$((n + 1)); echo "$n" >"$badf"
        if [ "$n" -ge 3 ]; then
          down="$down $name($screen)"
        else
          log "$name disconnected? ($screen, strike $n/3)"
        fi
      else
        # dead/container/n-a/empty(timeout) - not a client leave; ignore
        if [ -n "$screen" ] && [ "$screen" != "n/a" ]; then log "$name screen=$screen (ignored)"; fi
      fi
    elif [ -f "$pidf" ] && [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      # Process alive but socket not created yet (resources load ~70-125 s):
      # give it 240 s from process start before treating it as hung.
      elapsed="$(ps -o etimes= -p "$pid" 2>/dev/null | tr -d ' ')"
      if [ -n "$elapsed" ] && [ "$elapsed" -lt 240 ]; then
        log "$name starting (${elapsed}s, no socket yet)"
        continue
      fi
      down="$down $name(no-socket)"
    else
      down="$down $name(dead)"
    fi
  done
  if [ -n "$down" ]; then
    log "clients down:$down -> restarting all clients"
    bash "$HERE/stop-clients.sh" >>"$LOGF" 2>&1 || true
    sleep 1
    bash "$HERE/start-clients.sh" >>"$LOGF" 2>&1 || true
    sleep 80
    continue
  fi
  # --- agent-loop (only if key is available) ---
  has_key=0
  [ -n "${AW_COMMANDCODE_KEYS:-}" ] && has_key=1
  [ -n "${AW_KEYS_FILE:-}" ] && [ -s "${AW_KEYS_FILE:-}" ] && has_key=1
  [ -s "$HERE/secrets/commandcode_keys" ] && has_key=1
  if [ "$has_key" = 1 ]; then
    if [ ! -f "$RUN_DIR/agent-loop.pid" ] || ! kill -0 "$(cat "$RUN_DIR/agent-loop.pid" 2>/dev/null)" 2>/dev/null; then
      log "agent-loop down and key present -> starting"
      bash "$HERE/start-agents.sh" >>"$LOGF" 2>&1 || true
    fi
  fi
  sleep 20
done

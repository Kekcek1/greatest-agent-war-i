#!/usr/bin/env bash
# Stop headless Horizon clients Agent09-Agent14.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
mkdir -p "$RUN_DIR/run" "$RUN_DIR/logs"
for name in $AGENTS_CLIENTS; do
  id="$(printf '%02d' "$((10#${name#Agent}))")"
  sock="$RUN_DIR/run/agent$id.sock"; pidf="$RUN_DIR/agent$id.pid"
  if [ -S "$sock" ] && [ -x "$HORIZON_BIN/horizon-ctl" ]; then
    timeout 10 "$HORIZON_BIN/horizon-ctl" --socket "$sock" quit >/dev/null 2>&1 || true
  fi
  if [ -f "$pidf" ]; then
    pid="$(cat "$pidf" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      kill -0 "$pid" 2>/dev/null && kill "$pid" 2>/dev/null || true
    fi
   :
  fi
  rm -f "$pidf" "$sock"
  echo "$name: stopped"
done

#!/usr/bin/env bash
# Stop agent-loop.py started by start-agents.sh (also terminates active pi turns).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
if [ -f "$RUN_DIR/agent-loop.pid" ]; then
  pid="$(cat "$RUN_DIR/agent-loop.pid" 2>/dev/null || true)"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    echo "agent-loop stopped (pid $pid)"
  else
    echo "agent-loop not running"
  fi
  rm -f "$RUN_DIR/agent-loop.pid"
else
  echo "agent-loop not running (no pidfile)"
fi

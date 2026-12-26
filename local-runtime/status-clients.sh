#!/usr/bin/env bash
# Status of headless Horizon clients Agent09-Agent14.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
for name in $AGENTS_CLIENTS; do
  id="$(printf '%02d' "$((10#${name#Agent}))")"
  sock="$RUN_DIR/run/agent$id.sock"; pidf="$RUN_DIR/agent$id.pid"; log="$RUN_DIR/logs/agent$id.log"
  if [ -f "$pidf" ] && kill -0 "$(cat "$pidf" 2>/dev/null)" 2>/dev/null; then
    st="n/a"
    if [ -S "$sock" ] && [ -x "$HORIZON_BIN/horizon-ctl" ]; then
      st="$(timeout 6 "$HORIZON_BIN/horizon-ctl" --socket "$sock" state 2>/dev/null | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
except Exception:
    print("no-json"); raise SystemExit
p = d.get("player") or {}
pos = p.get("position")
print("screen=%s health=%s pos=%s dim=%s" % (d.get("screen"), p.get("health"), pos, d.get("dimension")))
' 2>/dev/null || echo "n/a")"
    fi
    echo "$name: UP pid $(cat "$pidf") sock $sock | $st"
  else
    echo "$name: DOWN (log $log)"
  fi
done

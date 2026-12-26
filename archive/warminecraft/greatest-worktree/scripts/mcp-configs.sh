#!/usr/bin/env bash
# Генерирует per-agent MCP-конфиги: у каждого агента свой control socket.
# Использование: mcp-configs.sh [OUT_DIR]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HORIZON_BIN="${HORIZON_BIN:-$ROOT/tmp/horizon-bin/client}"
CTL="$HORIZON_BIN/horizon-ctl"
RUN_DIR="${RUN_DIR:-$ROOT/tmp/aw-run}"
AGENTS="${AGENTS:-Agent01 Agent02 Agent03 Agent04 Agent05 Agent06 Agent07 Agent08}"
OUT_DIR="${1:-$RUN_DIR/mcp}"

for name in $AGENTS; do
  id="$(printf '%02d' "$((10#${name#Agent}))")"
  sock="$RUN_DIR/run/agent$id.sock"
  mkdir -p "$OUT_DIR/$name"
  cfg="$OUT_DIR/$name/mcp.json"
  cat >"$cfg" <<EOF
{
  "mcpServers": {
    "horizon-$name": {
      "command": "$CTL",
      "args": ["--socket", "$sock", "mcp"]
    }
  }
}
EOF
  echo "$cfg"
done

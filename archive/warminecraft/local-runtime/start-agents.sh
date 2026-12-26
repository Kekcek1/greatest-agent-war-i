#!/usr/bin/env bash
# Start agent-loop.py for Wolves Coordinator agents Agent09-Agent14 (pi + per-agent MCP).
# Usage: start-agents.sh [extra agent-loop.py args]
# Env: AW_COMMANDCODE_KEYS or AW_KEYS_FILE or local-runtime/secrets/commandcode_keys
#      (never put key values in this file). FOREGROUND=1 to run attached.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Старый watchdog (до SPEED-профиля) экспортировал прежние дефолты и не знает AW_ENV_REV.
STALE_ENV=0
[ -z "${AW_ENV_REV:-}" ] && STALE_ENV=1
. "$HERE/env.sh"
mkdir -p "$AW_ROOT" "$AW_STATE_DIR" "$RUN_DIR/run" "$RUN_DIR/logs"
if [ -f "$RUN_DIR/agent-loop.pid" ] && kill -0 "$(cat "$RUN_DIR/agent-loop.pid" 2>/dev/null)" 2>/dev/null; then
  echo "agent-loop already running (pid $(cat "$RUN_DIR/agent-loop.pid"))"; exit 0
fi
LOGF="$RUN_DIR/logs/agent-loop.log"
if [ "${AW_SPEED_PROFILE:-1}" = "1" ] && [ -f "$HERE/agent-loop-fast.py" ]; then
  RUNTIME_KIND=fast
  SCRIPT="$HERE/agent-loop-fast.py"
  # Если запускает старый watchdog со старым env — возвращаем быстрые профильные дефолты.
  if [ "$STALE_ENV" = "1" ]; then
    if [ "$AW_PROMPTS6_DIR" = "$REPO_ROOT/prompts6" ]; then
      export AW_PROMPTS6_DIR="$REPO_ROOT/prompts6/speed"
      export AW_BRIEF="$REPO_ROOT/prompts6/speed/brief.md"
    fi
    if [ "${AW_INTERVAL:-}" = "3" ] || [ "${AW_INTERVAL:-}" = "0.5" ]; then export AW_INTERVAL=0.25; fi
    [ "${AW_TURN_TIMEOUT:-}" = "90" ] && export AW_TURN_TIMEOUT=25
    [ "${AW_ROUND_LIMIT:-}" = "0" ] && export AW_ROUND_LIMIT=3
    [ "${AW_THINKING:-}" = "max" ] && export AW_THINKING=off
  fi
else
  RUNTIME_KIND=legacy
  SCRIPT="$REPO_ROOT/scripts/agent-loop.py"
fi
ARGS=( "$SCRIPT"
  --root "$AW_ROOT" --state-dir "$AW_STATE_DIR" --socket-dir "$RUN_DIR/run"
  --ctl "$HORIZON_BIN/horizon-ctl"
  --prompts6-dir "$AW_PROMPTS6_DIR" --brief "$AW_BRIEF"
  --agents "$AGENT_LIST" --pi "$PI_BIN"
  --provider "$AW_PROVIDER" --model "$AW_MODEL"
  --thinking "$AW_THINKING" --interval "$AW_INTERVAL" --turn-timeout "$AW_TURN_TIMEOUT"
)
if [ "$RUNTIME_KIND" = "fast" ]; then
  ARGS+=( --session-reset-every "$AW_SESSION_RESET_EVERY"
    --round-limit "$AW_ROUND_LIMIT" --prefetch "$AW_PREFETCH"
    --macros "$AW_MACROS" --macro-radius "$AW_MACRO_RADIUS" --macro-budget "$AW_MACRO_BUDGET"
    --macro-timeout "$AW_MACRO_TIMEOUT" --mcp-timeout "$AW_MCP_TIMEOUT"
    --startup-timeout "$AW_STARTUP_TIMEOUT" --start-stagger "$AW_START_STAGGER"
    --skip-interval "$AW_SKIP_INTERVAL" --entities-radius "$AW_ENTITIES_RADIUS"
    --chat-limit "$AW_GAME_CHAT_LIMIT" --chat-width "$AW_GAME_CHAT_WIDTH"
    --prefetch-timeout "$AW_PREFETCH_TIMEOUT" \
    --watch-interval "$AW_WATCH_INTERVAL" --watch-entities "$AW_WATCH_ENTITIES" )
fi
ARGS+=( "$@" )
echo "agent-loop[$RUNTIME_KIND]: thinking=$AW_THINKING interval=$AW_INTERVAL timeout=$AW_TURN_TIMEOUT provider=$AW_PROVIDER model=$AW_MODEL prompts=$AW_PROMPTS6_DIR"
if [ "${FOREGROUND:-0}" = 1 ]; then
  exec python3 "${ARGS[@]}"
fi
setsid python3 "${ARGS[@]}" </dev/null >>"$LOGF" 2>&1 &
echo $! >"$RUN_DIR/agent-loop.pid"
echo "agent-loop started pid $(cat "$RUN_DIR/agent-loop.pid") log $LOGF"

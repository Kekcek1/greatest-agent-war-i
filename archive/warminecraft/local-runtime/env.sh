#!/usr/bin/env bash
# Local WSL runtime for Wolves Coordinator agents Agent09-Agent14 (source me: . env.sh)
# Everything lives under local-runtime/ (except the control sockets: Unix
# sockets are not supported on /mnt/g, so local-runtime/run is a symlink to
# ext4 ~/.local/share/warminecraft-local-runtime/run).
AWRT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export AWRT
export AW_ENV_REV=2
export REPO_ROOT="${REPO_ROOT:-$(dirname "$AWRT")}"

export HORIZON_BIN="${HORIZON_BIN:-$AWRT/horizon}"
export RESOURCES="${RESOURCES:-$HORIZON_BIN/.local/horizon-client/26.4.1}"
export LD_LIBRARY_PATH="$AWRT/libs/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

export NODE_HOME="${NODE_HOME:-$AWRT/node/node-v22.24.0-linux-x64}"
export PI_BIN="${PI_BIN:-$AWRT/pi/bin/pi}"
export PI_CODING_AGENT_DIR="${PI_CODING_AGENT_DIR:-$AWRT/pi-agent}"
export PATH="$NODE_HOME/bin:$AWRT/pi/bin:$PATH"

export SERVER_ADDR="${SERVER_ADDR:-mc.example.invalid:25565}"
export AGENTS_CLIENTS="${AGENTS_CLIENTS:-Agent09 Agent10 Agent11 Agent12 Agent13 Agent14}"
export AGENT_LIST="${AGENT_LIST:-Agent09,Agent10,Agent11,Agent12,Agent13,Agent14}"

export RUN_DIR="${RUN_DIR:-$AWRT}"
export SOCK_DIR="${SOCK_DIR:-$RUN_DIR/run}"
export AW_ROOT="${AW_ROOT:-$AWRT/aihub}"
export AW_STATE_DIR="${AW_STATE_DIR:-$AWRT/state}"
# Active world seed=5 configuration from the operator environment.
export AW_SPAWN_XZ="${AW_SPAWN_XZ:--9,2}"
export AW_BASE_XZ="${AW_BASE_XZ:--105,15}"
export AW_MINE_XZ="${AW_MINE_XZ:--102,17}"

# Reasoning off + SPEED profile (owner decision 25.12.2026; see HANDOFF/SPEED-R&D.md).
export AW_PROVIDER="${AW_PROVIDER:-commandcode}"
export AW_MODEL="${AW_MODEL:-deepseek/deepseek-v4.1-flash}"
# Thinking: владелец попросил попробовать максимум (26.12.2026), стоимость не важна.
export AW_THINKING="${AW_THINKING:-off}"
# AW_SPEED_PROFILE=1: agent-loop-fast.py (persistent pi RPC, prefetch, macros, compact prompts6/speed).
# AW_SPEED_PROFILE=0: rollback на scripts/agent-loop.py + prompts6/ (legacy).
export AW_SPEED_PROFILE="${AW_SPEED_PROFILE:-1}"
if [ "$AW_SPEED_PROFILE" = "1" ] && [ -d "$REPO_ROOT/prompts_unified" ]; then
  export AW_PROMPTS6_DIR="${AW_PROMPTS6_DIR:-$REPO_ROOT/prompts_unified}"
  export AW_BRIEF="${AW_BRIEF:-$REPO_ROOT/prompts_unified/brief.md}"
  export AW_INTERVAL="${AW_INTERVAL:-0.25}"
  export AW_TURN_TIMEOUT="${AW_TURN_TIMEOUT:-25}"
elif [ "$AW_SPEED_PROFILE" = "1" ] && [ -d "$REPO_ROOT/prompts6/speed" ]; then
  export AW_PROMPTS6_DIR="${AW_PROMPTS6_DIR:-$REPO_ROOT/prompts6/speed}"
  export AW_BRIEF="${AW_BRIEF:-$REPO_ROOT/prompts6/speed/brief.md}"
  export AW_INTERVAL="${AW_INTERVAL:-0.25}"
  export AW_TURN_TIMEOUT="${AW_TURN_TIMEOUT:-25}"
else
  export AW_PROMPTS6_DIR="${AW_PROMPTS6_DIR:-$REPO_ROOT/prompts6}"
  export AW_BRIEF="${AW_BRIEF:-$REPO_ROOT/docs/horizon/agents-brief.md}"
  export AW_INTERVAL="${AW_INTERVAL:-3}"
  export AW_TURN_TIMEOUT="${AW_TURN_TIMEOUT:-25}"
fi
export AW_STARTUP_TIMEOUT="${AW_STARTUP_TIMEOUT:-25}"
export AW_START_STAGGER="${AW_START_STAGGER:-0.4}"
export AW_SESSION_RESET_EVERY="${AW_SESSION_RESET_EVERY:-0}"
export AW_ROUND_LIMIT="${AW_ROUND_LIMIT:-3}"
export AW_PREFETCH="${AW_PREFETCH:-1}"
export AW_WATCH_INTERVAL="${AW_WATCH_INTERVAL:-0.4}"
export AW_WATCH_ENTITIES="${AW_WATCH_ENTITIES:-8}"
export AW_MACROS="${AW_MACROS:-1}"
export AW_MACRO_RADIUS="${AW_MACRO_RADIUS:-24}"
export AW_MACRO_BUDGET="${AW_MACRO_BUDGET:-20}"
export AW_MACRO_TIMEOUT="${AW_MACRO_TIMEOUT:-20}"
export AW_MCP_TIMEOUT="${AW_MCP_TIMEOUT:-30}"
export AW_SKIP_INTERVAL="${AW_SKIP_INTERVAL:-1.0}"
export AW_NO_ACTION_INTERVAL="${AW_NO_ACTION_INTERVAL:-2.0}"
export AW_ENTITIES_RADIUS="${AW_ENTITIES_RADIUS:-16}"
export AW_GAME_CHAT_LIMIT="${AW_GAME_CHAT_LIMIT:-4}"
export AW_GAME_CHAT_WIDTH="${AW_GAME_CHAT_WIDTH:-140}"
export AW_PREFETCH_TIMEOUT="${AW_PREFETCH_TIMEOUT:-4}"

# Private key source (never stored in this folder's scripts):
#   1) AW_COMMANDCODE_KEYS / AW_KEYS_FILE already exported by the caller;
#   2) local-runtime/secrets/commandcode_keys (chmod 600, one key per line).
if [ -z "${AW_KEYS_FILE:-}" ] && [ -f "$AWRT/secrets/commandcode_keys" ]; then
  export AW_KEYS_FILE="$AWRT/secrets/commandcode_keys"
fi

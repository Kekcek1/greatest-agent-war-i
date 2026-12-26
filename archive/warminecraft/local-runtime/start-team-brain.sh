#!/usr/bin/env bash
# Hybrid team: Agent09 (leader) is a thinking LLM worker; Agents10-14 are fast local executors.
# Run stop-old-agents.sh (or stop the previous loop/watchdog) first if the old loop is running.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
mkdir -p "$AW_ROOT" "$AW_STATE_DIR" "$RUN_DIR/run" "$RUN_DIR/logs"
if [ -f "$RUN_DIR/agent-loop.pid" ] && kill -0 "$(cat "$RUN_DIR/agent-loop.pid" 2>/dev/null)" 2>/dev/null; then
  echo "old agent-loop already running"; exit 1
fi
rm -f "$AW_STATE_DIR/team-worksites.json"
AW_NO_TEAM_CLAIM=1 setsid python3 "$HERE/agent-loop-fast.py" \
  --root "$AW_ROOT" --state-dir "$AW_STATE_DIR" --socket-dir "$RUN_DIR/run" \
  --ctl "$HORIZON_BIN/horizon-ctl" --prompts6-dir "$AW_PROMPTS6_DIR" --brief "$AW_BRIEF" \
  --agents Agent09 --pi "$PI_BIN" --provider "$AW_PROVIDER" --model "$AW_MODEL" \
  --thinking high --interval 0.25 --turn-timeout 60 --session-reset-every 0 \
  --round-limit 2 --prefetch 1 --macros 1 --macro-radius 24 --macro-budget 20 \
  --macro-timeout 20 --mcp-timeout 30 --startup-timeout 25 --start-stagger 0 \
  --skip-interval 1.0 --entities-radius 16 --chat-limit 4 --chat-width 140 \
  --prefetch-timeout 4 --watch-interval 0.4 --watch-entities 8 \
  </dev/null >>"$RUN_DIR/logs/leader.log" 2>&1 &
echo $! > "$RUN_DIR/leader.pid"
setsid python3 "$REPO_ROOT/scripts/team-brain.py" \
  --ctl "$HORIZON_BIN/horizon-ctl" --socket-dir "$RUN_DIR/run" --state-dir "$AW_STATE_DIR" \
  --agents Agent10,Agent11,Agent12,Agent13,Agent14 --log "$RUN_DIR/logs/team-brain.log" \
  </dev/null >/dev/null 2>&1 &
echo $! > "$RUN_DIR/brain.pid"
sleep 2
echo "leader_pid=$(cat "$RUN_DIR/leader.pid" 2>/dev/null) brain_pid=$(cat "$RUN_DIR/brain.pid" 2>/dev/null)"

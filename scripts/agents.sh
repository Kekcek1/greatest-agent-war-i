#!/usr/bin/env bash
# Запуск/остановка/статус 8 headless-клиентов Horizon (по одному сокету на агента).
# Использование: agents.sh start|stop|status|restart
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

HORIZON_BIN="${HORIZON_BIN:-$ROOT/tmp/horizon-bin/client}"
CTL="$HORIZON_BIN/horizon-ctl"
CLIENT="$HORIZON_BIN/horizon-client"
RESOURCES="${RESOURCES:-$HORIZON_BIN/.local/horizon-client/26.4.1}"
SERVER_ADDR="${SERVER_ADDR:-127.0.0.1:25565}"
RUN_DIR="${RUN_DIR:-$ROOT/tmp/aw-run}"
AGENTS="${AGENTS:-Agent01 Agent02 Agent03 Agent04 Agent05 Agent06 Agent07 Agent08}"

AGENT_DIR="$RUN_DIR/agents"
SOCK_DIR="$RUN_DIR/run"
LOG_DIR="$RUN_DIR/logs"
mkdir -p "$AGENT_DIR" "$SOCK_DIR" "$LOG_DIR"

die() { echo "agents.sh: $*" >&2; exit 1; }

agent_id() { # Agent01 -> 01
  local n="${1#Agent}"
  printf '%02d' "$((10#$n))"
}

sock_of() { echo "$SOCK_DIR/agent$(agent_id "$1").sock"; }
pid_of()  { echo "$RUN_DIR/agent$(agent_id "$1").pid"; }

is_running() {
  local pidfile="$1" pid
  [ -f "$pidfile" ] || return 1
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

start_one() {
  local name="$1" id sock pidfile game home player log
  id="$(agent_id "$name")"
  sock="$(sock_of "$name")"
  pidfile="$(pid_of "$name")"
  game="$AGENT_DIR/$id/game"; home="$AGENT_DIR/$id/home"; player="$AGENT_DIR/$id/player"
  log="$LOG_DIR/agent$id.log"
  mkdir -p "$game" "$home" "$player"

  if is_running "$pidfile"; then
    echo "$name: уже запущен (pid $(cat "$pidfile"))"
    return 0
  fi

  rm -f "$sock"
  "$CLIENT" \
    --resources "$RESOURCES" \
    --headless --control --control-socket "$sock" \
    --server "$SERVER_ADDR" --name "$name" \
    --game-dir "$game" --home "$home" --player-dir "$player" \
    >>"$log" 2>&1 &
  echo $! > "$pidfile"
  echo "$name: запущен (pid $!, socket $sock, log $log)"
}

stop_one() {
  local name="$1" id sock pidfile pid
  id="$(agent_id "$name")"
  sock="$(sock_of "$name")"
  pidfile="$(pid_of "$name")"

  if [ -S "$sock" ] && [ -x "$CTL" ]; then
    timeout 10 "$CTL" --socket "$sock" quit >/dev/null 2>&1 || true
  fi
  if is_running "$pidfile"; then
    pid="$(cat "$pidfile")"
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    kill -0 "$pid" 2>/dev/null && kill "$pid" 2>/dev/null || true
  fi
  rm -f "$pidfile" "$sock"
  echo "$name: остановлен"
}

status_one() {
  local name="$1" id sock pidfile state
  id="$(agent_id "$name")"
  sock="$(sock_of "$name")"
  pidfile="$(pid_of "$name")"
  if is_running "$pidfile"; then
    state="?"
    if [ -S "$sock" ] && [ -x "$CTL" ]; then
      state="$(timeout 5 "$CTL" --socket "$sock" --json state 2>/dev/null | head -c 200 || true)"
    fi
    echo "$name: UP pid $(cat "$pidfile") socket $sock state ${state:-n/a}"
  else
    echo "$name: DOWN"
  fi
}

cmd="${1:-status}"
case "$cmd" in
  start)
    [ -x "$CLIENT" ] || die "не найден $CLIENT (HORIZON_BIN=$HORIZON_BIN)"
    [ -d "$RESOURCES" ] || die "нет ресурсов $RESOURCES (horizon-prepare --check)"
    for name in $AGENTS; do start_one "$name"; done
    ;;
  stop)
    for name in $AGENTS; do stop_one "$name"; done
    ;;
  restart)
    for name in $AGENTS; do stop_one "$name"; done
    for name in $AGENTS; do start_one "$name"; done
    ;;
  status)
    for name in $AGENTS; do status_one "$name"; done
    ;;
  *)
    echo "Использование: $0 start|stop|restart|status" >&2
    exit 2
    ;;
esac

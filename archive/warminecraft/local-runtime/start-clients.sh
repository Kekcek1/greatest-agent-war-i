#!/usr/bin/env bash
# Start headless Horizon clients Agent09-Agent14 on WSL.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"

die() { echo "start-clients: $*" >&2; exit 1; }
[ -x "$HORIZON_BIN/horizon-client" ] || die "no horizon-client at $HORIZON_BIN"
[ -x "$HORIZON_BIN/horizon-ctl" ] || die "no horizon-ctl at $HORIZON_BIN"
[ -d "$RESOURCES" ] || die "no resources at $RESOURCES"
[ -d "$RUN_DIR/run" ] || die "no socket dir $RUN_DIR/run (is local-runtime/run symlinked to ext4?)"
case "$(readlink -f "$RUN_DIR/run")" in
  /mnt/g/*) die "RUN_DIR/run resolves inside /mnt/g; Unix sockets need ext4 (use the local-runtime/run symlink)" ;;
esac

mkdir -p "$RUN_DIR/agents" "$RUN_DIR/run" "$RUN_DIR/logs"
started=0
for name in $AGENTS_CLIENTS; do
  id="$(printf '%02d' "$((10#${name#Agent}))")"
  game="$RUN_DIR/agents/$id/game"; home="$RUN_DIR/agents/$id/home"; player="$RUN_DIR/agents/$id/player"
  sock="$RUN_DIR/run/agent$id.sock"; pidf="$RUN_DIR/agent$id.pid"; log="$RUN_DIR/logs/agent$id.log"
  mkdir -p "$game" "$home" "$player"
  if [ -f "$pidf" ] && kill -0 "$(cat "$pidf" 2>/dev/null)" 2>/dev/null; then
    echo "$name: already running (pid $(cat "$pidf"), socket $sock)"
    continue
  fi
  rm -f "$sock" "$pidf"
  setsid "$HORIZON_BIN/horizon-client" \
    --resources "$RESOURCES" \
    --headless --control --control-socket "$sock" \
    --server "$SERVER_ADDR" --name "$name" \
    --game-dir "$game" --home "$home" --player-dir "$player" \
    </dev/null >>"$log" 2>&1 &
  pid=$!
  echo "$pid" >"$pidf"
  echo "$name: started pid $pid socket $sock log $log server $SERVER_ADDR"
  started=$((started+1))
  sleep 1
done
echo "started=$started"

#!/usr/bin/env python3
"""Mirror Minecraft team chat lines from an agent control socket to owners via /msg.

Usage:
  team-chat-mirror.py --ctl <horizon-ctl> --socket <agentNN.sock> --team Ravens \
      --owners Hosaka,Pisya_KaKa
  team-chat-mirror.py --self-test

Polls `horizon-ctl messages`, finds new lines of the form
`[Ravens] <R_AgentNN> text` / `-> [Ravens] <...>` (and Wolves), and sends each
line privately to every listed owner using `chat "/msg <owner> ..."`.
Only player-safe, allowlisted control commands are used; no server files/secrets.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from typing import Optional

MAX_TEXT = 180
DEFAULT_INTERVAL = 1.0
DEFAULT_FLUSH_INTERVAL = 2.0


def call_ctl(ctl: str, sock: str, argv: list[str], timeout: float = 4.0) -> Optional[dict]:
    try:
        proc = subprocess.run(
            [ctl, "--socket", sock, "--timeout", str(max(1, int(timeout))), *argv],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip()
    if not text:
        return None
    import json
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict) and data.get("error"):
        return None
    return data if isinstance(data, dict) else None


def team_pattern(team: str) -> re.Pattern[str]:
    return re.compile(r"^(?:->\s*)?\[" + re.escape(team) + r"\]\s*<([^>]+)>\s*(.+)$")


def team_lines(data: Optional[dict], team: str) -> list[str]:
    if not isinstance(data, dict):
        return []
    chat = data.get("chat")
    if not isinstance(chat, list):
        return []
    # `messages` returns newest first; chronological order is easier to track.
    chronological = list(reversed([str(x) for x in chat if isinstance(x, str)]))
    pat = team_pattern(team)
    out: list[str] = []
    for line in chronological:
        m = pat.match(line.strip())
        if m:
            actor, body = m.group(1).strip(), m.group(2).strip()
            out.append(f"[{team}] {actor}: {body}")
    return out


def new_tail(previous: list[str], current: list[str]) -> list[str]:
    common = 0
    limit = min(len(previous), len(current))
    while common < limit and previous[-1 - common] == current[-1 - common]:
        common += 1
    if common == 0 and previous:
        # History rotated/truncated: avoid replaying everything if current overlaps.
        return [x for x in current if x not in set(previous)]
    return current[:len(current) - common]


def send_to_owners(ctl: str, sock: str, owners: list[str], text: str,
                   server_bin: Optional[str] = None, server_dir: Optional[str] = None) -> None:
    short = text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"
    for owner in owners:
        if server_bin and server_dir:
            subprocess.run([server_bin, "--dir", server_dir, "cmd", "msg", owner, short],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=4.0, check=False)
        else:
            call_ctl(ctl, sock, ["chat", f"/msg {owner} {short}"], timeout=4.0)


def take_batch(pending: list[str]) -> str:
    batch = ""
    while pending:
        piece = pending[0]
        if len(batch) + len(piece) + 3 > MAX_TEXT:
            if batch:
                break
            piece = piece[: MAX_TEXT - 1] + "…"
        batch = piece if not batch else batch + " | " + piece
        pending.pop(0)
    return batch


def run(ctl: str, sock: str, team: str, owners: list[str], interval: float,
        once: bool = False, flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        server_bin: Optional[str] = None, server_dir: Optional[str] = None) -> int:
    previous: Optional[list[str]] = None
    pending: list[str] = []
    last_flush = 0.0
    while True:
        msg = call_ctl(ctl, sock, ["messages"], timeout=4.0)
        current = team_lines(msg, team)
        if previous is not None:
            pending.extend(new_tail(previous, current))
        previous = current
        now = time.monotonic()
        if pending and (once or now - last_flush >= max(0.5, flush_interval)):
            batch = take_batch(pending)
            if batch:
                try:
                    send_to_owners(ctl, sock, owners, batch, server_bin, server_dir)
                    print(f"[mirror:{team}] {batch}", flush=True)
                except Exception as exc:  # noqa: BLE001 - watcher stays alive
                    print(f"[mirror:{team}] send failed: {exc}", file=sys.stderr, flush=True)
            last_flush = time.monotonic()
        if once:
            return 0
        time.sleep(max(0.2, interval))


def self_test() -> int:
    data = {"chat": ["-> [Ravens] <R_Agent02> reply", "[Ravens] <R_Agent01> hello",
                    "public", "[Wolves] <W_Agent09> hi"]}
    assert team_lines(data, "Ravens") == ["[Ravens] R_Agent01: hello", "[Ravens] R_Agent02: reply"]
    assert team_lines(data, "Wolves") == ["[Wolves] W_Agent09: hi"]
    assert new_tail(["[Ravens] R_Agent01: a"], ["[Ravens] R_Agent01: a", "[Ravens] R_Agent02: b"]) == ["[Ravens] R_Agent02: b"]
    assert new_tail(["[a]", "[b]"], ["[b]", "[c]"]) == ["[c]"]
    print("team-chat-mirror self-test OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ctl", default="/home/hosaka/agents-war/tmp/horizon-bin/client/horizon-ctl")
    parser.add_argument("--socket", default=None)
    parser.add_argument("--team", default=None, help="Ravens or Wolves")
    parser.add_argument("--owners", default="Hosaka,Pisya_KaKa")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument("--flush-interval", type=float, default=DEFAULT_FLUSH_INTERVAL,
                        help="send batched /msg at most once per this many seconds")
    parser.add_argument("--server-bin", default=None,
                        help="optional horizon-server binary; send via server console instead of agent chat")
    parser.add_argument("--server-dir", default=None, help="server dir for --server-bin")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.socket or not args.team:
        parser.error("--socket and --team are required")
    owners = [x.strip() for x in args.owners.split(",") if x.strip()]
    if not owners:
        parser.error("--owners is empty")
    return run(args.ctl, args.socket, args.team, owners, args.interval, once=args.once,
               flush_interval=args.flush_interval, server_bin=args.server_bin,
               server_dir=args.server_dir)


if __name__ == "__main__":
    raise SystemExit(main())

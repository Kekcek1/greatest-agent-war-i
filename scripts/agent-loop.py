#!/usr/bin/env python3
"""Лёгкий LLM-рантайм агентов Horizon: pi + per-agent MCP, без shell и админ-инструментов."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

AGENTS: dict[str, tuple[str, str, str, str]] = {
    "Agent01": ("wolves", "Волки", "вождь племени", "leader"),
    "Agent02": ("wolves", "Волки", "зодчий/строитель", "builder"),
    "Agent03": ("wolves", "Волки", "рудокоп-кузнец", "smith"),
    "Agent04": ("wolves", "Волки", "воин-разведчик", "warrior"),
    "Agent05": ("ravens", "Вороны", "вождь племени", "leader"),
    "Agent06": ("ravens", "Вороны", "зодчий/строитель", "builder"),
    "Agent07": ("ravens", "Вороны", "рудокоп-кузнец", "smith"),
    "Agent08": ("ravens", "Вороны", "воин-разведчик", "warrior"),
}

FORBIDDEN_TOOLS = [
    "launch", "quit", "disconnect", "connect", "servers", "lan", "friends",
    "open", "worlds", "world_rename", "world_backup", "world_delete", "save",
    "bench", "stats", "profile", "export", "repro_export",
    "record_start", "record_stop", "record_status", "record_list", "record_replay",
    "audio", "camera", "camera_path", "screenshot", "panorama",
    "logs", "memory", "options", "options_get", "options_set",
    "tp", "give", "time", "setblock", "summon", "effect", "xp",
    "enchant", "potion", "fill", "command", "input_log",
    "key", "mouse", "pad", "release", "emote", "narration", "container",
    "open_inventory", "click_slot", "ui", "click", "click_button", "type", "set",
]

DEFAULT_ROOT = Path(os.environ.get("AW_ROOT", Path.home() / "aw"))
TURN_PROMPT = """Сейчас твой ход #{turn}. Фаза: {phase}. Кровати: Волки {bed_wolves}, Вороны {bed_ravens}.
Осмотрись при необходимости (state/inventory/events/messages), сделай 1–3 полезных шага по своей цели и роли.
СТРОГО: не более 4 вызовов инструментов за этот ход; затем остановись и ответь 1–2 строками по-русски: что сделал и что дальше.
Если экран dead — сначала вызови respawn. Не выходи из игры, не используй читы."""


def build_system_prompt(prompts_dir: Path, name: str, team_label: str, role_key: str, brief_path: Path) -> str:
    parts: list[str] = []
    base = prompts_dir / "base.md"
    if base.is_file():
        parts.append(base.read_text(encoding="utf-8").replace("{Волки|Вороны}", team_label))
    role = prompts_dir / "roles" / f"{role_key}.md"
    if role.is_file():
        parts.append(role.read_text(encoding="utf-8"))
    agent = prompts_dir / "agents" / f"{name}.md"
    if agent.is_file():
        parts.append(agent.read_text(encoding="utf-8"))
    brief = brief_path
    if brief.is_file():
        parts.append(brief.read_text(encoding="utf-8"))
    if not parts:
        parts.append(f"Ты — {name}, игрок племени {team_label}. Цель: развиваться в «Заре», защищать свою кровать и сломать кровать врага в «Войне».")
    return "\n\n".join(parts)


def load_phase(state_dir: Path) -> dict:
    try:
        data = json.loads((state_dir / "agents-status.json").read_text())
    except Exception:
        return {"phase": "peace", "bed_pos": {}}
    beds = data.get("bed_pos") or {}
    return {"phase": data.get("phase", "peace"), "bed_pos": beds, "winner": data.get("winner")}


def fmt_bed(pos) -> str:
    if isinstance(pos, list) and len(pos) == 3:
        return f"[{pos[0]},{pos[1]},{pos[2]}]"
    return "не заданы"


def setup_agent_dir(root: Path, name: str, ctl: Path, sock: Path) -> Path:
    proj = root / "pi" / f"{name.lower()}-proj"
    (proj / ".pi").mkdir(parents=True, exist_ok=True)
    cfg = {
        "mcpServers": {
            f"horizon_{name.lower()}": {
                "command": str(ctl),
                "args": ["--socket", str(sock), "mcp"],
                "transport": "stdio",
                "lifecycle": "lazy",
                "exposure": "direct",
                "timeout": 30,
            }
        }
    }
    (proj / ".pi" / "mcp.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    return proj


def cleanup_agent(cfg: dict, *, timed_out: bool = False) -> None:
    sock = cfg.get("sock")
    if not sock:
        return
    subprocess.run(["pkill", "-f", f"horizon-ctl --socket {sock} mcp"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    ctl = cfg.get("ctl")
    if not ctl or not Path(ctl).is_file():
        return
    commands = ("stop", "close") if timed_out else ()
    for command in commands:
        try:
            subprocess.run([ctl, "--socket", sock, "--timeout", "3", command],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False, timeout=6)
        except Exception:
            pass


def run_turn(name: str, cfg: dict, args, system_prompt: str, prompt: str, log) -> None:
    proj = Path(cfg["proj"])
    server = f"horizon_{name.lower()}"
    tools = f"mcp__{server}__*"
    exclude = ",".join(f"mcp__{server}__{t}" for t in FORBIDDEN_TOOLS)
    session_dir = Path(cfg["session_dir"])
    session_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        cfg["pi"], "--approve", "--no-context-files", "--no-builtin-tools",
        "--no-skills", "--no-prompt-templates",
        "--tools", tools, "--exclude-tools", exclude,
        "--provider", cfg["provider"],
        "--model", cfg["model"],
        "--session-dir", str(session_dir),
        "--session-id", name,
        "--system-prompt", system_prompt,
        "-p", prompt,
    ]
    started = time.time()
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(proj), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=args.turn_timeout)
            out = (out or "").strip()
            err = (err or "").strip()
            log.write(f"[{time.strftime('%H:%M:%S')}] {name} rc={proc.returncode} {time.time()-started:.1f}s\n")
            if out:
                log.write(out[:2000] + "\n")
            if err:
                log.write("stderr: " + err[:800] + "\n")
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass
            proc.wait()
            cleanup_agent(cfg, timed_out=True)
            log.write(f"[{time.strftime('%H:%M:%S')}] {name} TIMEOUT {args.turn_timeout}s\n")
    except Exception as exc:  # noqa: BLE001 - рантайм-демон не должен падать
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, 9)
            except Exception:
                pass
        cleanup_agent(cfg)
        log.write(f"[{time.strftime('%H:%M:%S')}] {name} ERROR {exc}\n")
    finally:
        cleanup_agent(cfg)
    log.flush()


def worker(name: str, args, phase_state: dict, stop: threading.Event, print_lock: threading.Lock) -> None:
    root = Path(args.root)
    ctl = Path(args.ctl)
    socks = Path(args.socket_dir)
    state_dir = Path(args.state_dir)
    cfg = {
        "pi": args.pi,
        "ctl": str(ctl),
        "sock": str(socks / f"agent{name[-2:]}.sock"),
        "provider": args.provider,
        "model": args.model,
        "proj": str(setup_agent_dir(root, name, ctl, socks / f"agent{name[-2:]}.sock")),
        "session_dir": str(state_dir / "pi-sessions" / name),
    }
    log_path = state_dir / "agent-logs" / f"{name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "a", encoding="utf-8")
    team, team_label, role, role_key = AGENTS[name]
    system_prompt = build_system_prompt(
        Path(args.prompts_dir), name, team_label, role_key, Path(args.brief)
    )
    system_prompt += (
        "\n\nОГРАНИЧЕНИЕ РАНТАЙМА: UI-крафт в headless-клиенте недоступен — не вызывай open_inventory/click_slot/ui "
        "(возвращают «no renderer yet» и подвешивают клиент). Для крафта используй chat: !craft <item> [count] "
        "(2x2 где угодно, 3x3 рядом с верстаком); ответ приходит системным сообщением [craft]."
    )
    turns = 0
    try:
        initial_delay = (int(name[-2:]) - 1) * 4.0
        if initial_delay > 0 and not args.once:
            stop.wait(initial_delay)
        while not stop.is_set() and (args.turns <= 0 or turns < args.turns):
            st = load_phase(state_dir)
            beds = st.get("bed_pos") or {}
            prompt = TURN_PROMPT.format(
                turn=turns + 1,
                phase=st.get("phase", "peace"),
                bed_wolves=fmt_bed(beds.get("wolves")),
                bed_ravens=fmt_bed(beds.get("ravens")),
            )
            run_turn(name, cfg, args, system_prompt, prompt, log)
            turns += 1
            if args.once or turns >= args.turns > 0:
                break
            stop.wait(args.interval + (int(name[-2:]) % 4) * 1.5)
    finally:
        log.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--ctl", default=None)
    parser.add_argument("--socket-dir", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--pi", default=str(Path.home() / ".bun/bin/pi"))
    parser.add_argument("--provider", default=os.environ.get("AW_PROVIDER", "commandcode"))
    parser.add_argument("--model", default=os.environ.get("AW_MODEL", "deepseek/deepseek-v4.1-flash"))
    parser.add_argument("--agents", default=",".join(AGENTS))
    parser.add_argument("--turns", type=int, default=0, help="0 = бесконечно")
    parser.add_argument("--interval", type=float, default=float(os.environ.get("AW_INTERVAL", "20")))
    parser.add_argument("--turn-timeout", type=int, default=int(os.environ.get("AW_TURN_TIMEOUT", "120")))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--brief", default=None)
    parser.add_argument("--prompts-dir", default=None)
    args = parser.parse_args()
    root = Path(args.root)
    args.ctl = args.ctl or str(root / "tmp/horizon-bin/client/horizon-ctl")
    args.socket_dir = args.socket_dir or str(root / "tmp/aw-run/run")
    args.state_dir = args.state_dir or str(root / "state")
    args.brief = args.brief or str(root / "prompts/agents-brief.md")
    args.prompts_dir = args.prompts_dir or str(root / "prompts")
    names = [n.strip() for n in args.agents.split(",") if n.strip()]
    unknown = [n for n in names if n not in AGENTS]
    if unknown:
        print(f"unknown agents: {unknown}", file=sys.stderr)
        return 2
    Path(args.state_dir, "agent-logs").mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    lock = threading.Lock()
    phase_state: dict = {}
    threads = []
    for name in names:
        thread = threading.Thread(
            target=worker, args=(name, args, phase_state, stop, lock), daemon=False,
        )
        thread.start()
        threads.append(thread)
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

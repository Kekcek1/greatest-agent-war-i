#!/usr/bin/env python3
"""Лёгкий LLM-рантайм агентов Horizon: pi + per-agent MCP, строгий allowlist инструментов."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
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

ALLOWED_TOOLS = [
    "state", "inventory", "entities", "find_block", "block", "looking_at",
    "messages", "events", "goto", "look_at", "break", "place", "interact",
    "use_item", "select", "attack", "hunt", "collect", "drop", "respawn",
    "stop", "chat", "wait", "wait_for", "close",
]

TURN_PROMPT = """Сейчас твой ход #{turn}. Фаза: {phase}. Кровати: Волки {bed_wolves}, Вороны {bed_ravens}.
Осмотрись при необходимости (state/inventory/events/messages), сделай 1–3 полезных шага по своей цели и роли.
СТРОГО: не более 4 вызовов инструментов за этот ход; затем остановись и ответь 1–2 строками по-русски: что сделал и что дальше.
Если экран dead — сначала вызови respawn. Не выходи из игры, не используй читы."""

DEFAULT_ROOT = Path(os.environ.get("AW_ROOT") or Path(__file__).resolve().parent.parent)
STOP = threading.Event()
ACTIVE: dict[str, tuple[subprocess.Popen, dict, object]] = {}
ACTIVE_LOCK = threading.Lock()
SECRET_RE = re.compile(r"(?:user_[A-Za-z0-9_\-]{30,}|sk-[A-Za-z0-9_\-]{20,})")


def redact(text: str, secrets: list[str]) -> str:
    if not text:
        return text
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return SECRET_RE.sub("***", text)


def load_secret_keys(root: Path) -> list[str]:
    keys: list[str] = []
    env_value = os.environ.get("AW_COMMANDCODE_KEYS", "")
    for part in re.split(r"[\s,;]+", env_value):
        if part.strip():
            keys.append(part.strip())
    candidates = []
    if os.environ.get("AW_KEYS_FILE"):
        candidates.append(Path(os.environ["AW_KEYS_FILE"]))
    candidates.append(root / "secrets" / "commandcode_keys")
    for path in candidates:
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                for part in re.split(r"[\s,;]+", line):
                    if part.strip():
                        keys.append(part.strip())
            break
    if not keys:
        try:
            auth = json.loads((Path.home() / ".pi/agent/auth.json").read_text())
            value = auth.get("commandcode", {}).get("key")
            if isinstance(value, str) and value:
                keys.append(value)
        except Exception:
            pass
    deduped = list(dict.fromkeys(keys))
    if len(deduped) < 2:
        print("agent-loop: меньше двух ключей CommandCode (env AW_COMMANDCODE_KEYS / secrets/commandcode_keys / pi auth); "
              "работаем одним ключом", file=sys.stderr)
    return deduped


def load_all_secrets(root: Path, keys: list[str]) -> list[str]:
    secrets = list(keys)
    auth_path = Path.home() / ".pi/agent/auth.json"
    try:
        auth = json.loads(auth_path.read_text())
        for value in auth.values():
            if isinstance(value, dict) and isinstance(value.get("key"), str):
                secrets.append(value["key"])
    except Exception:
        pass
    file_path = root / "secrets" / "commandcode_keys"
    if file_path.is_file():
        for line in file_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                secrets.extend(p.strip() for p in re.split(r"[\s,;]+", line) if p.strip())
    return list(dict.fromkeys(s for s in secrets if s))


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
                "exposure": "direct",
                "timeout": 30,
            }
        }
    }
    (proj / ".pi" / "mcp.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    return proj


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
    parts.append(brief_path.read_text(encoding="utf-8"))
    return "\n\n".join(parts)


def resolve_brief(explicit: str | None, root: Path) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    else:
        candidates.extend([
            root / "prompts" / "agents-brief.md",
            root / "docs" / "horizon" / "agents-brief.md",
            Path(__file__).resolve().parent.parent / "docs" / "horizon" / "agents-brief.md",
        ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit("agent-loop: бриф агента не найден; укажи --brief PATH или положи docs/horizon/agents-brief.md")


def run_quiet(command: list[str], timeout: float = 6.0) -> None:
    try:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False, timeout=timeout)
    except Exception:
        pass


def cleanup_agent(cfg: dict, *, timed_out: bool = False) -> None:
    sock = cfg.get("sock")
    if not sock:
        return
    run_quiet(["pkill", "-f", f"horizon-ctl --socket {sock} mcp"], timeout=4)
    ctl = cfg.get("ctl")
    if not ctl or not Path(ctl).is_file():
        return
    commands = ("stop", "close") if timed_out else ()
    for command in commands:
        try:
            run_quiet([ctl, "--socket", sock, "--timeout", "3", command], timeout=6)
        except Exception:
            pass


def rotate_log(path: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            os.replace(path, path.with_name(path.name + ".1"))
    except Exception:
        pass


def run_turn(name: str, cfg: dict, args, system_prompt: str, prompt: str, api_key: str,
             log, secrets: list[str]) -> None:
    proj = Path(cfg["proj"])
    server = f"horizon_{name.lower()}"
    tools = ",".join(f"mcp__{server}__{t}" for t in ALLOWED_TOOLS)
    session_dir = Path(cfg["session_dir"])
    session_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        cfg["pi"], "--approve", "--no-context-files", "--no-builtin-tools",
        "--no-skills", "--no-prompt-templates",
        "--tools", tools,
        "--provider", cfg["provider"],
        "--model", cfg["model"],
        "--thinking", args.thinking,
        "--session-dir", str(session_dir),
        "--session-id", name,
        "--system-prompt", system_prompt,
    ]
    if api_key:
        cmd.extend(["--api-key", api_key])
    cmd.extend(["-p", prompt])
    started = time.time()
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(proj), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        with ACTIVE_LOCK:
            ACTIVE[name] = (proc, cfg, log)
        try:
            out, err = proc.communicate(timeout=args.turn_timeout)
            out = redact((out or "").strip(), secrets)
            err = redact((err or "").strip(), secrets)
            log.write(f"[{time.strftime('%H:%M:%S')}] {name} rc={proc.returncode} {time.time()-started:.1f}s\n")
            if out:
                log.write(out[:2000] + "\n")
            if err:
                log.write("stderr: " + err[:800] + "\n")
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            cleanup_agent(cfg, timed_out=True)
            log.write(f"[{time.strftime('%H:%M:%S')}] {name} TIMEOUT {args.turn_timeout}s\n")
    except Exception as exc:  # noqa: BLE001 - рантайм-демон не должен падать
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        cleanup_agent(cfg, timed_out=True)
        log.write(f"[{time.strftime('%H:%M:%S')}] {name} ERROR {redact(str(exc), secrets)}\n")
    finally:
        with ACTIVE_LOCK:
            ACTIVE.pop(name, None)
        cleanup_agent(cfg)
    log.flush()


def worker(name: str, args, stop: threading.Event, secrets: list[str]) -> None:
    root = Path(args.root)
    ctl = Path(args.ctl)
    socks = Path(args.socket_dir)
    state_dir = Path(args.state_dir)
    sock = socks / f"agent{name[-2:]}.sock"
    cfg = {
        "pi": args.pi,
        "ctl": str(ctl),
        "sock": str(sock),
        "provider": args.provider,
        "model": args.model,
        "proj": str(setup_agent_dir(root, name, ctl, sock)),
        "session_dir": str(state_dir / "pi-sessions" / name),
    }
    log_path = state_dir / "agent-logs" / f"{name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotate_log(log_path)
    log = open(log_path, "a", encoding="utf-8")
    team, team_label, role, role_key = AGENTS[name]
    system_prompt = build_system_prompt(Path(args.prompts_dir), name, team_label, role_key, Path(args.brief))
    system_prompt += (
        "\n\nОГРАНИЧЕНИЕ РАНТАЙМА: UI-крафт в headless-клиенте недоступен — не вызывай open_inventory/click_slot/ui "
        "(возвращают «no renderer yet» и подвешивают клиент). Для крафта используй chat: !craft <item> [count] "
        "(2x2 где угодно, 3x3 рядом с верстаком); ответ приходит системным сообщением [craft]. "
        "Если экран инвентаря/верстака открыт (screen != playing) — вызови close; не открывай верстак через interact."
    )
    turns = 0
    try:
        if args.agent_count > 1:
            delay = (int(name[-2:]) - 1) * 4.0
            if delay > 0:
                stop.wait(delay)
        while not stop.is_set() and (args.turns <= 0 or turns < args.turns):
            if turns > 0 and args.session_reset_every > 0 and turns % args.session_reset_every == 0:
                session_path = Path(cfg["session_dir"])
                try:
                    for item in session_path.iterdir():
                        if item.is_dir():
                            import shutil
                            shutil.rmtree(item, ignore_errors=True)
                        else:
                            item.unlink(missing_ok=True)
                except Exception:
                    pass
            st = load_phase(state_dir)
            beds = st.get("bed_pos") or {}
            prompt = TURN_PROMPT.format(
                turn=turns + 1,
                phase=st.get("phase", "peace"),
                bed_wolves=fmt_bed(beds.get("wolves")),
                bed_ravens=fmt_bed(beds.get("ravens")),
            )
            idx = int(name[-2:]) - 1 + turns
            api_key = secrets_key_for(args, idx)
            run_turn(name, cfg, args, system_prompt, prompt, api_key, log, secrets)
            turns += 1
            if args.once or turns >= args.turns > 0:
                break
            stop.wait(args.interval + (int(name[-2:]) % 4) * 1.5)
    finally:
        log.close()


def secrets_key_for(args, idx: int) -> str:
    keys = args.keys
    if not keys:
        return ""
    return keys[idx % len(keys)]


def handle_signal(signum, _frame) -> None:
    STOP.set()
    with ACTIVE_LOCK:
        procs = [proc for proc, _cfg, _log in ACTIVE.values()]
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--ctl", default=None)
    parser.add_argument("--socket-dir", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--pi", default=str(Path.home() / ".bun/bin/pi"))
    parser.add_argument("--provider", default=os.environ.get("AW_PROVIDER", "commandcode"))
    parser.add_argument("--model", default=os.environ.get("AW_MODEL", "deepseek/deepseek-v4.1-flash"))
    parser.add_argument("--thinking", default=os.environ.get("AW_THINKING", "low"))
    parser.add_argument("--agents", default=",".join(AGENTS))
    parser.add_argument("--turns", type=int, default=0, help="0 = бесконечно")
    parser.add_argument("--interval", type=float, default=float(os.environ.get("AW_INTERVAL", "20")))
    parser.add_argument("--turn-timeout", type=int, default=int(os.environ.get("AW_TURN_TIMEOUT", "120")))
    parser.add_argument("--session-reset-every", type=int, default=int(os.environ.get("AW_SESSION_RESET_EVERY", "50")))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--brief", default=None)
    parser.add_argument("--prompts-dir", default=None)
    args = parser.parse_args()
    root = Path(args.root)
    args.ctl = args.ctl or str(root / "tmp/horizon-bin/client/horizon-ctl")
    args.socket_dir = args.socket_dir or str(root / "tmp/aw-run/run")
    args.state_dir = args.state_dir or str(root / "state")
    args.brief = str(resolve_brief(args.brief, root))
    args.prompts_dir = args.prompts_dir or str(root / "prompts")
    names = [n.strip() for n in args.agents.split(",") if n.strip()]
    unknown = [n for n in names if n not in AGENTS]
    if unknown:
        print(f"unknown agents: {unknown}", file=sys.stderr)
        return 2
    args.agent_count = len(names)
    args.keys = load_secret_keys(root)
    secrets = load_all_secrets(root, args.keys)
    Path(args.state_dir, "agent-logs").mkdir(parents=True, exist_ok=True)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, handle_signal)
    threads = []
    for name in names:
        thread = threading.Thread(
            target=worker, args=(name, args, STOP, secrets), daemon=False,
        )
        thread.start()
        threads.append(thread)
    try:
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=1.0)
    except KeyboardInterrupt:
        STOP.set()
        handle_signal(signal.SIGINT, None)
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=3.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

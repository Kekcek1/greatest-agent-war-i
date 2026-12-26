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
    # 6+6: Agent01-Agent06 — Вороны (наша сторона), Agent09-Agent14 — Волки (сторона Wolves Coordinator).
    # Agent07/Agent08 вне состава 6+6.
    "Agent01": ("ravens", "Вороны", "вождь племени", "leader"),
    "Agent02": ("ravens", "Вороны", "зодчий/строитель", "builder"),
    "Agent03": ("ravens", "Вороны", "рудокоп-кузнец", "smith"),
    "Agent04": ("ravens", "Вороны", "воин-разведчик", "warrior"),
    "Agent05": ("ravens", "Вороны", "воин-разведчик", "warrior"),
    "Agent06": ("ravens", "Вороны", "воин-разведчик", "warrior"),
    "Agent07": ("ravens", "Вороны", "рудокоп-кузнец", "smith"),
    "Agent08": ("ravens", "Вороны", "воин-разведчик", "warrior"),
    # Agent09-Agent14: наша сторона A (Wolves Coordinator), 6 агентов Волки, промты prompts6/.
    "Agent09": ("wolves", "Волки", "вождь племени", "leader"),
    "Agent10": ("wolves", "Волки", "зодчий/строитель", "builder"),
    "Agent11": ("wolves", "Волки", "кузнец-оружейник", "smith"),
    "Agent12": ("wolves", "Волки", "воин-разведчик", "warrior"),
    "Agent13": ("wolves", "Волки", "воин-разведчик", "warrior"),
    "Agent14": ("wolves", "Волки", "воин-разведчик", "warrior"),
}

# Наборы промтов: unified (prompts_unified/) для 6+6, legacy (prompts/) для Agent01-08 и prompts6/ для Agent09-14.
SIX_AGENTS = frozenset(f"Agent{n:02d}" for n in range(9, 15))
ROSTER_6V6 = frozenset(f"Agent{n:02d}" for n in (1, 2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 14))
DEFAULT_AGENTS = ",".join(f"Agent{n:02d}" for n in range(1, 7))

ALLOWED_TOOLS = [
    "state", "inventory", "entities", "find_block", "block", "looking_at",
    "messages", "events", "goto", "look_at", "break", "place", "interact",
    "use_item", "select", "attack", "hunt", "collect", "drop", "respawn",
    "stop", "chat", "wait", "wait_for", "close",
]
MACRO_TOOL_NAMES = ["macro_chop_tree", "macro_craft", "macro_make_basic_tools", "macro_travel", "macro_dig_stairs"]
FOOD_PRIORITY = (
    "cooked_beef", "cooked_porkchop", "cooked_mutton", "cooked_chicken",
    "cooked_cod", "cooked_salmon", "bread", "baked_potato", "golden_carrot",
    "apple", "carrot", "beetroot", "melon_slice", "sweet_berries", "cookie",
    "pumpkin_pie", "dried_kelp", "beef", "porkchop", "mutton", "chicken",
    "cod", "salmon", "potato",
)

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


def load_secret_keys(root: Path, cli_keys: list[str] | None = None) -> list[str]:
    keys: list[str] = []
    for key in cli_keys or []:
        keys.extend(part.strip() for part in re.split(r"[\s,;]+", key) if part.strip())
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


def agent_socket_path(socket_dir: Path, name: str) -> Path:
    """Сокет headless-клиента: agentNN.sock (двузначный номер, нижний регистр)."""
    return socket_dir / f"agent{name[-2:]}.sock"


def agent_project_path(root: Path, name: str) -> Path:
    """Каталог pi-проекта агента: <root>/pi/agentNN-proj."""
    return root / "pi" / f"{name.lower()}-proj"


def proxy_script(root: Path) -> Path | None:
    for candidate in (
        root / "scripts" / "agent-macros.py",
        Path(__file__).resolve().parent / "agent-macros.py",
    ):
        if candidate.is_file():
            return candidate
    return None


def setup_agent_dir(root: Path, name: str, ctl: Path, sock: Path) -> Path:
    proj = agent_project_path(root, name)
    (proj / ".pi").mkdir(parents=True, exist_ok=True)
    proxy = proxy_script(root)
    if proxy is not None:
        entry = {
            "command": sys.executable,
            "args": [str(proxy), "--ctl", str(ctl), "--socket", str(sock),
                     "--allow-macros", "--agent", name],
            "exposure": "direct",
            "timeout": 30,
        }
    else:
        entry = {
            "command": str(ctl),
            "args": ["--socket", str(sock), "mcp"],
            "exposure": "direct",
            "timeout": 30,
        }
    cfg = {"mcpServers": {f"horizon_{name.lower()}": entry}}
    (proj / ".pi" / "mcp.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    return proj


def is_unified_prompt_dir(prompts_dir: Path) -> bool:
    return (
        (prompts_dir / "base.md").is_file()
        and (prompts_dir / "teams").is_dir()
        and (prompts_dir / "roles").is_dir()
        and (prompts_dir / "agents").is_dir()
    )


def unified_team_info(name: str) -> tuple[str, str, str, str, str]:
    """team_key, team_label, allies, enemies, defender для prompts_unified/."""
    if name in ROSTER_6V6 and name >= "Agent09":
        return "wolves", "Волки", "Agent09–Agent14", "Agent01–Agent06", "Agent14"
    return "ravens", "Вороны", "Agent01–Agent06", "Agent09–Agent14", "Agent05"


def fill_unified_placeholders(text: str, name: str) -> str:
    _team_key, base_team, allies, enemies, defender = unified_team_info(name)
    return (text
            .replace("{TEAM}", base_team)
            .replace("{ALLIES}", allies)
            .replace("{ENEMIES}", enemies)
            .replace("{DEFENDER}", defender))


def prompt_layout(prompts_dir: Path, name: str, six: bool = False) -> tuple[Path, Path, Path]:
    """Возвращает (base, roles, agents); unified — для всех Agent01-06/09-14, prompts6 — только Agent09-14."""
    if name in ROSTER_6V6 and is_unified_prompt_dir(prompts_dir):
        return prompts_dir / "base.md", prompts_dir / "roles", prompts_dir / "agents"
    if six:
        return (
            prompts_dir / "base6.md",
            prompts_dir / "roles6",
            prompts_dir / "agents6",
        )
    return (
        prompts_dir / "base.md",
        prompts_dir / "roles",
        prompts_dir / "agents",
    )


def build_system_prompt(prompts_dir: Path, name: str, team_label: str, role_key: str,
                        brief_path: Path, six: bool = False) -> str:
    parts: list[str] = []
    base_path, roles_dir, agents_dir = prompt_layout(prompts_dir, name, six=six)
    unified = name in ROSTER_6V6 and is_unified_prompt_dir(prompts_dir)
    if base_path.is_file():
        base_text = base_path.read_text(encoding="utf-8")
        if unified:
            base_text = fill_unified_placeholders(base_text, name)
        else:
            # В prompts/base.md есть плейсхолдер {Волки|Вороны}; в prompts6/base6.md
            # племя (Волки) и противник заданы фиксированным текстом — replace безопасен.
            base_text = base_text.replace("{Волки|Вороны}", team_label)
        parts.append(base_text)
    if unified:
        team_key = unified_team_info(name)[0]
        team_file = prompts_dir / "teams" / f"{team_key}.md"
        if team_file.is_file():
            parts.append(fill_unified_placeholders(team_file.read_text(encoding="utf-8"), name))
    role = roles_dir / f"{role_key}.md"
    if role.is_file():
        role_text = role.read_text(encoding="utf-8")
        parts.append(fill_unified_placeholders(role_text, name) if unified else role_text)
    agent = agents_dir / f"{name}.md"
    if agent.is_file():
        agent_text = agent.read_text(encoding="utf-8")
        parts.append(fill_unified_placeholders(agent_text, name) if unified else agent_text)
    if brief_path.is_file():
        brief_text = brief_path.read_text(encoding="utf-8")
        parts.append(fill_unified_placeholders(brief_text, name) if unified else brief_text)
    return "\n\n".join(parts)


def missing_prompt_files(prompts_dir: Path, name: str, role_key: str, brief_path: Path | None,
                         six: bool = False) -> list[Path]:
    base_path, roles_dir, agents_dir = prompt_layout(prompts_dir, name, six=six)
    required = [base_path, roles_dir / f"{role_key}.md", agents_dir / f"{name}.md"]
    if name in ROSTER_6V6 and is_unified_prompt_dir(prompts_dir):
        team_key = unified_team_info(name)[0]
        required.append(prompts_dir / "teams" / f"{team_key}.md")
    if brief_path is not None:
        required.append(brief_path)
    return [path for path in required if not path.is_file()]


def resolve_prompts6_dir(explicit: str | None, root: Path, legacy_explicit: str | None) -> Path:
    """Каталог prompts6/: --prompts6-dir / AW_PROMPTS6_DIR, либо --prompts-dir с base6.md,
    либо <root>/prompts6, либо <repo>/prompts6."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    elif legacy_explicit and (Path(legacy_explicit) / "base6.md").is_file():
        candidates.append(Path(legacy_explicit))
    else:
        candidates.extend([
            root / "prompts6" / "speed",
            root / "prompts6",
            Path(__file__).resolve().parent.parent / "prompts6" / "speed",
            Path(__file__).resolve().parent.parent / "prompts6",
        ])
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise SystemExit("agent-loop: каталог prompts6 не найден; укажи --prompts6-dir PATH "
                     "(или --prompts-dir PATH с base6.md)")


def resolve_unified_dir(explicit: str | None, root: Path, legacy_explicit: str | None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    elif legacy_explicit and is_unified_prompt_dir(Path(legacy_explicit)):
        candidates.append(Path(legacy_explicit))
    else:
        candidates.extend([
            root / "prompts_unified",
            Path(__file__).resolve().parent.parent / "prompts_unified",
        ])
    for candidate in candidates:
        if is_unified_prompt_dir(candidate):
            return candidate
    return None


def resolve_unified_brief(root: Path) -> Path:
    for candidate in (
        root / "prompts_unified" / "brief.md",
        Path(__file__).resolve().parent.parent / "prompts_unified" / "brief.md",
        root / "docs" / "horizon" / "agents-brief.md",
        Path(__file__).resolve().parent.parent / "docs" / "horizon" / "agents-brief.md",
    ):
        if candidate.is_file():
            return candidate
    raise SystemExit("agent-loop: не найден brief unified-промтов")


def resolve_brief(explicit: str | None, root: Path, *, six: bool = False) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    elif six:
        # Для Agent09-14 (prompts6) бриф — docs/horizon/agents-brief.md.
        candidates.extend([
            root / "docs" / "horizon" / "agents-brief.md",
            Path(__file__).resolve().parent.parent / "docs" / "horizon" / "agents-brief.md",
        ])
    else:
        candidates.extend([
            root / "prompts" / "agents-brief.md",
            root / "docs" / "horizon" / "agents-brief.md",
            Path(__file__).resolve().parent.parent / "docs" / "horizon" / "agents-brief.md",
        ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    if six:
        raise SystemExit("agent-loop: бриф агента не найден; укажи --brief PATH "
                         "или положи docs/horizon/agents-brief.md")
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


def auto_eat_if_needed(ctl: str, sock: str, log) -> None:
    def call(argv: list[str], timeout: float = 4.0) -> dict | None:
        try:
            proc = subprocess.run([ctl, "--socket", sock, *argv], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout, check=False)
            if proc.returncode != 0:
                return None
            data = json.loads((proc.stdout or "").strip() or "null")
            return data if isinstance(data, dict) and not data.get("error") else None
        except Exception:
            return None
    state = call(["state"])
    if not isinstance(state, dict) or state.get("screen") != "playing":
        return
    player = state.get("player") if isinstance(state.get("player"), dict) else {}
    food = player.get("food")
    if not isinstance(food, (int, float)) or isinstance(food, bool) or food > 6:
        return
    inv = call(["inventory"])
    counts = inv.get("counts") if isinstance(inv, dict) and isinstance(inv.get("counts"), dict) else {}
    available: dict[str, int] = {}
    for key, amount in counts.items():
        if isinstance(key, str) and isinstance(amount, int) and amount > 0:
            available[key.split(":")[-1]] = amount
    choice = next((item for item in FOOD_PRIORITY if available.get(item, 0) > 0), None)
    if choice is None:
        return
    selected = call(["select", choice])
    if selected is None:
        return
    used = call(["use-item", "--hold", "1.7"], timeout=6.0)
    if used is not None:
        log.write(f"[{time.strftime('%H:%M:%S')}] auto-eat: food={food:g} -> {choice}\n")
        log.flush()


def run_turn(name: str, cfg: dict, args, system_prompt: str, prompt: str, api_key: str,
             log, secrets: list[str]) -> None:
    proj = Path(cfg["proj"])
    server = f"horizon_{name.lower()}"
    tool_names = ALLOWED_TOOLS + (MACRO_TOOL_NAMES if cfg.get("macros") else [])
    tools = ",".join(f"mcp__{server}__{t}" for t in tool_names)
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
            turn_timeout = args.turn_timeout if args.turn_timeout and args.turn_timeout > 0 else None
            if turn_timeout is None:
                out, err = proc.communicate()
            else:
                out, err = proc.communicate(timeout=turn_timeout)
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
    sock = agent_socket_path(socks, name)
    proj = setup_agent_dir(root, name, ctl, sock)
    cfg = {
        "pi": args.pi,
        "ctl": str(ctl),
        "sock": str(sock),
        "provider": args.provider,
        "model": args.model,
        "proj": str(proj),
        "macros": proxy_script(root) is not None,
        "session_dir": str(state_dir / "pi-sessions" / name),
    }
    log_path = state_dir / "agent-logs" / f"{name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotate_log(log_path)
    log = open(log_path, "a", encoding="utf-8")
    team, team_label, role, role_key = AGENTS[name]
    six = name in SIX_AGENTS
    use_unified = bool(getattr(args, "unified_dir", None)) and name in ROSTER_6V6
    if use_unified:
        prompts_dir = Path(args.unified_dir)
        brief_path = Path(args.brief_unified)
    else:
        prompts_dir = Path(args.prompts6_dir if six else args.prompts_dir)
        brief_path = Path(args.brief_six if six else args.brief_legacy)
    system_prompt = build_system_prompt(prompts_dir, name, team_label, role_key, brief_path, six=six)
    order_index = args.name_index.get(name, int(name[-2:]) - 1)
    system_prompt += (
        "\n\nОГРАНИЧЕНИЕ РАНТАЙМА: UI-крафт в headless-клиенте недоступен — не вызывай open_inventory/click_slot/ui "
        "(возвращают «no renderer yet» и подвешивают клиент). Для крафта используй chat: !craft <item> [count] "
        "(2x2 где угодно, 3x3 рядом с верстаком); ответ приходит системным сообщением [craft]. "
        "Если экран инвентаря/верстака открыт (screen != playing) — вызови close; не открывай верстак через interact."
    )
    turns = 0
    try:
        if args.agent_count > 1:
            delay = order_index * 4.0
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
            auto_eat_if_needed(str(ctl), str(sock), log)
            st = load_phase(state_dir)
            beds = st.get("bed_pos") or {}
            prompt = TURN_PROMPT.format(
                turn=turns + 1,
                phase=st.get("phase", "peace"),
                bed_wolves=fmt_bed(beds.get("wolves")),
                bed_ravens=fmt_bed(beds.get("ravens")),
            )
            idx = order_index + turns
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--ctl", default=None)
    parser.add_argument("--socket-dir", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--pi", default=str(Path.home() / ".bun/bin/pi"))
    parser.add_argument("--provider", default=os.environ.get("AW_PROVIDER", "commandcode"))
    parser.add_argument("--model", default=os.environ.get("AW_MODEL", "deepseek/deepseek-v4.1-flash"))
    parser.add_argument("--thinking", default=os.environ.get("AW_THINKING", "off"))
    parser.add_argument("--agents", default=DEFAULT_AGENTS,
                        help="список AgentNN через запятую; по умолчанию Agent01..Agent08")
    parser.add_argument("--turns", type=int, default=0, help="0 = бесконечно")
    parser.add_argument("--interval", type=float, default=float(os.environ.get("AW_INTERVAL", "20")))
    parser.add_argument("--turn-timeout", type=int, default=int(os.environ.get("AW_TURN_TIMEOUT", "0")),
                        help="лимит одного хода в секундах; 0 (по умолчанию) = без таймаута")
    parser.add_argument("--session-reset-every", type=int, default=int(os.environ.get("AW_SESSION_RESET_EVERY", "0")))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--brief", default=None)
    parser.add_argument("--prompts-dir", default=None,
                        help="каталог промтов legacy (prompts/ с base.md) для Agent01-08")
    parser.add_argument("--prompts6-dir", default=None,
                        help="каталог промтов6 (prompts6/ с base6.md) для Agent09-14; env AW_PROMPTS6_DIR")
    parser.add_argument("--prompts-unified-dir", default=None,
                        help="каталог unified-промтов (prompts_unified/ с base.md+teams/) для 6+6; env AW_PROMPTS_UNIFIED_DIR")
    parser.add_argument("--api-key", action="append", default=[], metavar="KEY",
                        help="ключ CommandCode (можно несколько раз или через запятую); "
                             "добавляется к AW_COMMANDCODE_KEYS / AW_KEYS_FILE / <root>/secrets/commandcode_keys")
    parser.add_argument("--self-test", action="store_true", help="проверить маппинг/промты/пути и выйти")
    return parser


def run_self_test() -> int:
    repo = Path(__file__).resolve().parent.parent
    prompts_legacy = repo / "prompts"
    prompts6 = repo / "prompts6"
    brief = repo / "docs" / "horizon" / "agents-brief.md"
    errors: list[str] = []

    def check(cond: bool, message: str) -> None:
        if not cond:
            errors.append(message)

    expected_six = {
        "Agent09": "leader", "Agent10": "builder", "Agent11": "smith",
        "Agent12": "warrior", "Agent13": "warrior", "Agent14": "warrior",
    }
    expected_legacy = {
        "Agent01": "leader", "Agent02": "builder", "Agent03": "smith", "Agent04": "warrior",
        "Agent05": "warrior", "Agent06": "warrior", "Agent07": "smith", "Agent08": "warrior",
    }
    for name, role_key in expected_six.items():
        info = AGENTS.get(name)
        check(info is not None, f"AGENTS: нет {name}")
        if info is not None:
            check(info[0] == "wolves" and info[1] == "Волки", f"{name}: side/label != wolves/Волки")
            check(info[3] == role_key, f"{name}: role_key {info[3]} != {role_key}")
    for name, role_key in expected_legacy.items():
        info = AGENTS.get(name)
        check(info is not None, f"AGENTS: нет {name}")
        if info is not None:
            check(info[3] == role_key, f"{name}: role_key изменён")
    check(SIX_AGENTS == frozenset(expected_six), "SIX_AGENTS != Agent09..Agent14")
    check(DEFAULT_AGENTS == ",".join(f"Agent{n:02d}" for n in range(1, 7)), "default --agents изменён (ожидается Agent01..Agent06)")

    parser = build_parser()
    defaults = parser.parse_args([])
    check(defaults.agents == DEFAULT_AGENTS, "--agents по умолчанию не Agent01..Agent06")
    selected = parser.parse_args(["--agents", ",".join(expected_six)])
    names = [n.strip() for n in selected.agents.split(",") if n.strip()]
    check(names == list(expected_six), "--agents Agent09..Agent14 не парсится")
    check(ROSTER_6V6 == frozenset(list(expected_six) + [f"Agent{n:02d}" for n in range(1, 7)]), "ROSTER_6V6")
    parsed_keys = parser.parse_args(["--api-key", "k1", "--api-key", "k2,k3"])
    check(parsed_keys.api_key == ["k1", "k2,k3"], "--api-key должен принимать несколько значений")

    check(agent_socket_path(Path("run"), "Agent09") == Path("run") / "agent09.sock", "socket Agent09")
    check(agent_socket_path(Path("run"), "Agent14") == Path("run") / "agent14.sock", "socket Agent14")
    check(agent_project_path(Path("root"), "Agent09") == Path("root") / "pi" / "agent09-proj", "proj Agent09")
    check(agent_project_path(Path("root"), "Agent14") == Path("root") / "pi" / "agent14-proj", "proj Agent14")

    check(brief.is_file(), f"нет брифа {brief}")
    brief_text = brief.read_text(encoding="utf-8") if brief.is_file() else ""
    if prompts6.is_dir():
        for name, role_key in expected_six.items():
            missing = missing_prompt_files(prompts6, name, role_key, brief, six=True)
            check(not missing, f"{name}: нет файлов промтов: {[str(p) for p in missing]}")
            if not missing:
                prompt = build_system_prompt(prompts6, name, "Волки", role_key, brief, six=True)
                check("{Волки|Вороны}" not in prompt, f"{name}: не заменён плейсхолдер")
                check(f"**{name}**" in prompt, f"{name}: в промт не попал agents6/{name}.md")
                check("Волки" in prompt and "Agent09–Agent14" in prompt, f"{name}: в промт не попал base6.md")
                check(brief_text[:80].strip() in prompt, f"{name}: в промт не попал бриф")
                check("Agent01–04" not in prompt, f"{name}: в промт попал legacy base.md")
    unified = repo / "prompts_unified"
    unified_brief = unified / "brief.md"
    check(is_unified_prompt_dir(unified), "prompts_unified не распознан")
    check(resolve_unified_dir(None, repo, None) == unified, "resolve_unified_dir")
    for name in sorted(ROSTER_6V6):
        role_key = AGENTS[name][3]
        label = AGENTS[name][1]
        missing = missing_prompt_files(unified, name, role_key, unified_brief, six=name in SIX_AGENTS)
        check(not missing, f"{name}: нет unified файлов: {[str(p) for p in missing]}")
        if not missing:
            prompt = build_system_prompt(unified, name, label, role_key, unified_brief, six=name in SIX_AGENTS)
            check("{TEAM}" not in prompt and "{ENEMIES}" not in prompt, f"{name}: не заменены unified-плейсхолдеры")
            check(f"**{name}**" in prompt, f"{name}: в промт не попал agents/{name}.md")
            check(label in prompt and "Волки" in prompt, f"{name}: в промт не попал label/команда")
            check("Приоритеты" in prompt, f"{name}: в промт не попала доктрина")
    if prompts_legacy.is_dir():
        for name in ("Agent01", "Agent05"):
            role_key = AGENTS[name][3]
            label = AGENTS[name][1]
            missing = missing_prompt_files(prompts_legacy, name, role_key, brief, six=False)
            check(not missing, f"{name}: нет legacy файлов промтов: {[str(p) for p in missing]}")
            if not missing:
                prompt = build_system_prompt(prompts_legacy, name, label, role_key, brief, six=False)
                check("из племени **{Волки|Вороны}**" not in prompt, f"{name}: не заменён legacy плейсхолдер")
                check(f"из племени **{label}**" in prompt, f"{name}: племя {label} не подставлено в base.md")
                check(f"**{name}**" in prompt, f"{name}: в промт не попал agents/{name}.md")
                check("быстрый промт" not in prompt, f"{name}: в legacy промт попал base6.md")
                check("Agent01–Agent06" in prompt, f"{name}: в legacy промт не попал состав 6+6")

    if errors:
        for error in errors:
            print(f"self-test FAIL: {error}", file=sys.stderr)
        return 1
    print("agent-loop self-test OK: unified 6+6 (Agent01-06/09-14), prompts6/prompts fallback, sockets agent09..14.sock, pi/*-proj")
    return 0


def main() -> int:
    args = build_parser().parse_args()
    if args.self_test:
        return run_self_test()
    root = Path(args.root)
    args.ctl = args.ctl or str(root / "tmp/horizon-bin/client/horizon-ctl")
    args.socket_dir = args.socket_dir or os.environ.get("AW_SOCKET_DIR") or str(root / "tmp/aw-run/run")
    args.state_dir = args.state_dir or os.environ.get("AW_STATE_DIR") or str(root / "state")
    legacy_prompts_explicit = args.prompts_dir or os.environ.get("AW_PROMPTS_DIR")
    args.prompts_dir = legacy_prompts_explicit or str(root / "prompts")
    args.prompts6_explicit = args.prompts6_dir or os.environ.get("AW_PROMPTS6_DIR") or None
    unified_explicit = args.prompts_unified_dir or os.environ.get("AW_PROMPTS_UNIFIED_DIR") or None
    names = [n.strip() for n in args.agents.split(",") if n.strip()]
    unknown = [n for n in names if n not in AGENTS]
    if unknown:
        print(f"unknown agents: {unknown}", file=sys.stderr)
        return 2
    if not names:
        print("agent-loop: пустой список --agents", file=sys.stderr)
        return 2
    unified_dir = resolve_unified_dir(unified_explicit, root, legacy_prompts_explicit)
    args.unified_dir = str(unified_dir) if unified_dir else None
    args.brief_unified = str(resolve_unified_brief(root)) if unified_dir else None
    unified_names = [n for n in names if unified_dir and n in ROSTER_6V6]
    non_unified = [n for n in names if n not in unified_names]
    six_names = [n for n in non_unified if n in SIX_AGENTS]
    legacy_names = [n for n in non_unified if n not in SIX_AGENTS]
    args.brief_legacy = str(resolve_brief(args.brief, root, six=False)) if legacy_names else None
    args.brief_six = str(resolve_brief(args.brief, root, six=True)) if six_names else None
    for name in unified_names:
        role_key = AGENTS[name][3]
        missing = missing_prompt_files(Path(args.unified_dir), name, role_key,
                                       Path(args.brief_unified), six=name in SIX_AGENTS)
        if missing:
            print(f"agent-loop: {name}: не найдены unified-файлы промтов: {[str(p) for p in missing]}",
                  file=sys.stderr)
            return 2
    if six_names:
        args.prompts6_dir = str(resolve_prompts6_dir(args.prompts6_explicit, root, legacy_prompts_explicit))
        for name in six_names:
            role_key = AGENTS[name][3]
            missing = missing_prompt_files(Path(args.prompts6_dir), name, role_key, Path(args.brief_six), six=True)
            if missing:
                print(f"agent-loop: {name}: не найдены файлы промтов: {[str(p) for p in missing]}",
                      file=sys.stderr)
                return 2
    else:
        args.prompts6_dir = None
    for name in legacy_names:
        role_key = AGENTS[name][3]
        missing = missing_prompt_files(Path(args.prompts_dir), name, role_key, Path(args.brief_legacy), six=False)
        if missing:
            print(f"agent-loop: {name}: предупреждение: нет файлов legacy-промтов: {[str(p) for p in missing]}",
                  file=sys.stderr)
    args.agent_count = len(names)
    args.name_index = {name: index for index, name in enumerate(names)}
    args.keys = load_secret_keys(root, args.api_key)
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
